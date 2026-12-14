import json
import logging
import os
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from click.testing import CliRunner
from moto import mock_aws
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from tfworker.report import (
    BackendLocation,
    DefinitionResult,
    DefinitionStatus,
    ModuleSource,
    PhaseResult,
    PlanManifest,
    RunRecord,
    StatusChange,
)

from tfworker_console import db, queries
from tfworker_console.aws import AwsSessions
from tfworker_console.cli import main
from tfworker_console.migrate import upgrade
from tfworker_console.queries import Scope
from tfworker_console.reconcile import (
    LOGGED_ERRORS,
    Reconciler,
    StoreSummary,
    classify,
    report_kind,
)
from tfworker_console.scheduler import ReconcileScheduler
from tfworker_console.stores import Credentials, StoreConfig, load_stores

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
ROLE = "arn:aws:iam::123456789012:role/console-read"


@pytest.fixture
def aws(monkeypatch):
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        yield


@pytest.fixture
def engine(tmp_path):
    # CI also runs these against MySQL and Postgres
    url = os.environ.get("TFWORKER_CONSOLE_TEST_DATABASE_URL")
    engine = db.engine_for(url or f"sqlite:///{tmp_path}/console.db")
    if url:  # pragma: no cover
        with engine.begin() as connection:
            db.Base.metadata.drop_all(connection)
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
    upgrade(engine)
    return engine


@pytest.fixture
def sessions(engine):
    return db.session_factory(engine)


def bucket(name, region="us-east-1"):
    s3 = boto3.client("s3", region_name=region)
    if region == "us-east-1":
        s3.create_bucket(Bucket=name)
    else:
        s3.create_bucket(
            Bucket=name, CreateBucketConfiguration={"LocationConstraint": region}
        )
    return s3


def put(s3, bucket_name, key, body):
    if not isinstance(body, str):
        body = body.model_dump_json(by_alias=True)
    s3.put_object(Bucket=bucket_name, Key=key, Body=body.encode())


def location(prefix, definition):
    return BackendLocation(
        backend="s3", state_key=f"{prefix}/{definition}/terraform.tfstate"
    )


def record(deployment, prefix, record_id="R1", definitions=("net",)):
    return RunRecord(
        record_id=record_id,
        run_id=f"run-{record_id}",
        deployment=deployment,
        started_at=NOW,
        finished_at=NOW + timedelta(minutes=3),
        status="succeeded",
        actions=["plan"],
        definitions=[
            DefinitionResult(definition=name, state=location(prefix, name))
            for name in definitions
        ],
    )


def status(deployment, prefix, definition="net", run="run-R1"):
    return DefinitionStatus(
        deployment=deployment,
        definition=definition,
        state=location(prefix, definition),
        updated_at=NOW,
        updated_by_run=run,
    )


def manifest(deployment, prefix, plan_id="P1", definition="net"):
    return PlanManifest(
        plan_id=plan_id,
        run_id="run-R1",
        deployment=deployment,
        definition=definition,
        plan_key=f"{prefix}/{definition}/run-R1.tfplan",
        sha256="0" * 64,
        size=10,
        created_at=NOW,
    )


def seed(s3, bucket_name, prefix, deployment):
    put(s3, bucket_name, f"{prefix}/net/terraform.tfstate", '{"secret": "never read"}')
    put(s3, bucket_name, f"{prefix}/dns/terraform.tfstate", "{}")
    put(
        s3,
        bucket_name,
        f"{prefix}/_tfworker/history/2026/11/runs/R1.json",
        record(deployment, prefix),
    )
    put(
        s3,
        bucket_name,
        f"{prefix}/_tfworker/live/status/net.json",
        status(deployment, prefix),
    )
    put(
        s3,
        bucket_name,
        f"{prefix}/_tfworker/history/2026/11/plans/net/P1/manifest.json",
        manifest(deployment, prefix),
    )
    put(s3, bucket_name, f"{prefix}/_tfworker/live/pending/net/P1", "")


def count(sessions, model):
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(model))


def lock_body(who="runner@pod-1", lock_id="lock-1"):
    return json.dumps(
        {
            "ID": lock_id,
            "Operation": "OperationTypeApply",
            "Who": who,
            "Created": (NOW - timedelta(minutes=5)).isoformat(),
        }
    )


def lease_body():
    return json.dumps(
        {
            "definition": "net",
            "action": "apply",
            "who": "runner@pod-1",
            "host": "pod-1",
            "pid": 7,
            "started_at": NOW.isoformat(),
            "heartbeat_at": NOW.isoformat(),
            "heartbeat_seconds": 30,
        }
    )


@pytest.fixture
def two_stores(aws):
    prod = bucket("prod-state")
    dev = bucket("dev-state", region="us-west-2")
    seed(prod, "prod-state", "terraform/state/alpha", "alpha")
    seed(prod, "prod-state", "terraform/state/beta", "beta")
    seed(dev, "dev-state", "tf/sandbox", "sandbox")
    return [
        StoreConfig(
            name="prod",
            region="us-east-1",
            bucket="prod-state",
            prefix="terraform/state/{deployment}",
            credentials=Credentials(role_arn=ROLE, external_id="console"),
        ),
        StoreConfig(
            name="dev",
            region="us-west-2",
            bucket="dev-state",
            prefix="tf/{deployment}",
        ),
    ]


class TestReconcile:
    def test_two_stores_with_different_credentials(self, two_stores, sessions, mocker):
        spy = mocker.spy(AwsSessions, "assume_role")
        summaries = Reconciler(two_stores, sessions, now=lambda: NOW).reconcile_all()
        assert [(s.store, s.deployments, s.fetched, s.errors) for s in summaries] == [
            ("prod", 2, 6, []),
            ("dev", 1, 3, []),
        ]
        assert [call.kwargs for call in spy.call_args_list] == [
            {
                "RoleArn": ROLE,
                "RoleSessionName": "tfworker-console",
                "ExternalId": "console",
            }
        ]
        with sessions() as session:
            stores = {row.name: row for row in session.scalars(select(db.Store))}
            assert stores["prod"].credentials == "role"
            assert stores["dev"].credentials == "ambient"
            assert stores["dev"].reconciled_at is not None
            deployments = session.execute(
                select(db.Deployment.store, db.Deployment.name, db.Deployment.prefix)
            ).all()
            assert sorted(deployments) == [
                ("dev", "sandbox", "tf/sandbox"),
                ("prod", "alpha", "terraform/state/alpha"),
                ("prod", "beta", "terraform/state/beta"),
            ]
            definitions = session.execute(
                select(
                    db.Definition.store,
                    db.Definition.deployment,
                    db.Definition.name,
                    db.Definition.state_key,
                )
            ).all()
            assert (
                "prod",
                "alpha",
                "dns",
                "terraform/state/alpha/dns/terraform.tfstate",
            ) in definitions
            assert len(definitions) == 6
            run = session.get(db.Run, ("prod", "R1"))
            assert run is not None and run.status == "succeeded"
            assert session.get(db.Plan, ("dev", "P1")).status == "pending"
            assert (
                session.get(db.Status, ("prod", "beta", "net")).body["updated_by_run"]
                == "run-R1"
            )

    def test_state_bodies_are_never_read(self, two_stores, sessions, mocker):
        gets = []
        from botocore.client import BaseClient

        original = BaseClient._make_api_call

        def spy(self, operation, params):
            if operation == "GetObject":
                gets.append(params["Key"])
            return original(self, operation, params)

        mocker.patch.object(BaseClient, "_make_api_call", spy)
        Reconciler(two_stores, sessions).reconcile_all()
        assert gets
        assert not [key for key in gets if key.endswith("terraform.tfstate")]

    def test_rereconcile_is_idempotent_and_skips_unchanged(self, two_stores, sessions):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile_all()
        before = {
            model: count(sessions, model)
            for model in (db.Run, db.Status, db.Plan, db.Definition, db.Deployment)
        }
        again = reconciler.reconcile_all()
        assert [(s.fetched, s.skipped) for s in again] == [(0, 6), (0, 3)]
        assert {model: count(sessions, model) for model in before} == before

    def test_changed_object_is_refetched(self, two_stores, sessions):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile("dev")
        updated = manifest("sandbox", "tf/sandbox").model_copy(
            update={"status": "discarded"}
        )
        put(
            boto3.client("s3", region_name="us-west-2"),
            "dev-state",
            "tf/sandbox/_tfworker/history/2026/11/plans/net/P1/manifest.json",
            updated,
        )
        summary = reconciler.reconcile("dev")
        assert (summary.fetched, summary.skipped) == (1, 2)
        with sessions() as session:
            assert session.get(db.Plan, ("dev", "P1")).status == "discarded"

    def test_removed_objects_leave_the_projection(self, two_stores, sessions):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile("dev")
        s3 = boto3.client("s3", region_name="us-west-2")
        s3.delete_object(
            Bucket="dev-state",
            Key="tf/sandbox/_tfworker/history/2026/11/plans/net/P1/manifest.json",
        )
        s3.delete_object(
            Bucket="dev-state", Key="tf/sandbox/_tfworker/live/status/net.json"
        )
        summary = reconciler.reconcile("dev")
        assert summary.removed == 2
        with sessions() as session:
            assert session.get(db.Plan, ("dev", "P1")) is None
            assert session.get(db.Status, ("dev", "sandbox", "net")) is None
            assert session.get(db.Run, ("dev", "R1")) is not None

    def test_run_definitions_follow_their_record(self, two_stores, sessions):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile("dev")
        with sessions() as session:
            (row,) = session.scalars(select(db.RunDefinition))
            assert (row.store, row.record_id, row.definition, row.deployment) == (
                "dev",
                "R1",
                "net",
                "sandbox",
            )
            assert row.local_modules is False and row.module_sources == []
        boto3.client("s3", region_name="us-west-2").delete_object(
            Bucket="dev-state", Key="tf/sandbox/_tfworker/history/2026/11/runs/R1.json"
        )
        reconciler.reconcile("dev")
        assert count(sessions, db.RunDefinition) == 0

    def test_rebuild_from_empty(self, two_stores, sessions):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile_all()
        with sessions() as session:
            session.get(db.Plan, ("prod", "P1")).status = "tampered"
            session.commit()
        summaries = reconciler.rebuild()
        assert [s.fetched for s in summaries] == [6, 3]
        with sessions() as session:
            assert session.get(db.Plan, ("prod", "P1")).status == "pending"
        assert count(sessions, db.Run) == 2


class TestDiscovery:
    def test_from_template_without_records(self, aws, sessions):
        s3 = bucket("state")
        put(s3, "state", "env/gamma/vpc/terraform.tfstate", "{}")
        put(s3, "state", "env/empty/readme.txt", "x")
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        Reconciler([store], sessions).reconcile("s")
        with sessions() as session:
            (row,) = session.scalars(select(db.Deployment))
            assert (row.name, row.discovered_from) == ("gamma", "template")

    def test_name_from_run_records(self, aws, sessions):
        s3 = bucket("state")
        seed(s3, "state", "env/prod-us", "production")
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        reconciler = Reconciler([store], sessions)
        reconciler.reconcile("s")
        reconciler.reconcile("s")
        with sessions() as session:
            (row,) = session.scalars(select(db.Deployment))
            assert (row.name, row.prefix, row.record_name, row.discovered_from) == (
                "prod-us",
                "env/prod-us",
                "production",
                "record",
            )
            assert session.get(db.Status, ("s", "prod-us", "net")) is not None

    def test_a_renamed_deployment_keeps_one_identity(self, aws, sessions):
        s3 = bucket("state")
        seed(s3, "state", "env/prod-us", "production")
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        reconciler = Reconciler([store], sessions)
        reconciler.reconcile("s")
        newer = record("prod", "env/prod-us", record_id="R2").model_copy(
            update={"started_at": NOW + timedelta(hours=1)}
        )
        put(s3, "state", "env/prod-us/_tfworker/history/2026/11/runs/R2.json", newer)
        reconciler.reconcile("s")
        with sessions() as session:
            (row,) = session.scalars(select(db.Deployment))
            assert (row.name, row.record_name) == ("prod-us", "prod")
            assert set(session.scalars(select(db.Run.deployment))) == {"prod-us"}
            assert set(session.scalars(select(db.Definition.deployment))) == {"prod-us"}

    def test_two_prefixes_naming_one_deployment_stay_apart(self, aws, sessions):
        s3 = bucket("state")
        put(s3, "state", "env/east/net/terraform.tfstate", "{}")
        put(s3, "state", "env/west/net/terraform.tfstate", "{}")
        for segment, record_id in (("east", "R1"), ("west", "R2")):
            put(
                s3,
                "state",
                f"env/{segment}/_tfworker/history/2026/11/runs/{record_id}.json",
                record("shared", f"env/{segment}", record_id=record_id),
            )
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        assert Reconciler([store], sessions).reconcile("s").deployments == 2
        with sessions() as session:
            rows = session.execute(
                select(db.Deployment.name, db.Deployment.record_name)
            ).all()
            assert sorted(rows) == [("east", "shared"), ("west", "shared")]
            keys = session.scalars(select(db.Definition.state_key)).all()
            assert sorted(keys) == [
                "env/east/net/terraform.tfstate",
                "env/west/net/terraform.tfstate",
            ]

    def test_sibling_prefixes_with_like_wildcards(self, aws, sessions):
        s3 = bucket("state")
        put(
            s3,
            "state",
            "env/my-app/_tfworker/history/2026/11/runs/R1.json",
            record("my-app", "env/my-app"),
        )
        put(
            s3,
            "state",
            "env/my_app/_tfworker/history/2026/11/runs/R2.json",
            record("my_app", "env/my_app", record_id="R2"),
        )
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        reconciler = Reconciler([store], sessions)
        assert reconciler.reconcile("s").fetched == 2
        again = reconciler.reconcile("s")
        assert (again.fetched, again.skipped, again.removed) == (0, 2, 0)
        with sessions() as session:
            assert session.get(db.Run, ("s", "R1")).deployment == "my-app"
            assert session.get(db.Run, ("s", "R2")).deployment == "my_app"

    def test_unreadable_record_falls_back_to_segment(self, aws, sessions):
        s3 = bucket("state")
        put(s3, "state", "env/delta/_tfworker/history/2026/11/runs/R9.json", "not json")
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        summary = Reconciler([store], sessions).reconcile("s")
        assert summary.errors == [
            "env/delta/_tfworker/history/2026/11/runs/R9.json: ValidationError"
        ]
        with sessions() as session:
            assert session.get(db.Deployment, ("s", "delta")) is not None
            assert session.get(db.Store, "s").last_error.startswith("env/delta")

    def test_template_with_a_tail(self, aws, sessions):
        s3 = bucket("state")
        seed(s3, "state", "org/omega/terraform", "omega")
        store = StoreConfig(
            name="s",
            region="us-east-1",
            bucket="state",
            prefix="org/{deployment}/terraform",
        )
        assert Reconciler([store], sessions).reconcile("s").fetched == 3


class TestLocks:
    def test_held_lock_with_lease_then_released(self, aws, sessions):
        s3 = bucket("state")
        seed(s3, "state", "env/alpha", "alpha")
        put(s3, "state", "env/alpha/net/terraform.tfstate.tflock", lock_body())
        put(
            s3,
            "state",
            "env/alpha/net/terraform.tfstate.tfworker-lease.pod-1",
            lease_body(),
        )
        put(
            s3,
            "state",
            "env/alpha/dns/terraform.tfstate.tflock",
            lock_body(who="person@laptop", lock_id="lock-2"),
        )
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        reconciler = Reconciler([store], sessions, now=lambda: NOW)
        assert reconciler.reconcile("s").locks == 2
        with sessions() as session:
            net = session.get(db.Lock, ("s", "alpha", "net"))
            assert (net.lock_id, net.who, net.operation) == (
                "lock-1",
                "runner@pod-1",
                "OperationTypeApply",
            )
            assert net.lease["pid"] == 7
            assert session.get(db.Lock, ("s", "alpha", "dns")).lease is None
        s3.delete_object(Bucket="state", Key="env/alpha/net/terraform.tfstate.tflock")
        reconciler.reconcile("s")
        with sessions() as session:
            assert session.get(db.Lock, ("s", "alpha", "net")) is None
            assert session.get(db.Lock, ("s", "alpha", "dns")) is not None

    def test_unreadable_lock_and_lease(self, aws, sessions):
        s3 = bucket("state")
        put(s3, "state", "env/alpha/net/terraform.tfstate.tflock", "garbage")
        put(s3, "state", "env/alpha/vpc/terraform.tfstate.tflock", lock_body(who=""))
        put(s3, "state", "env/alpha/dns/terraform.tfstate.tflock", lock_body())
        put(
            s3,
            "state",
            "env/alpha/dns/terraform.tfstate.tfworker-lease.pod-1",
            "garbage",
        )
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        summary = Reconciler([store], sessions).reconcile("s")
        assert summary.locks == 2
        assert summary.errors == [
            "env/alpha/net/terraform.tfstate.tflock: ValidationError"
        ]
        with sessions() as session:
            assert session.get(db.Lock, ("s", "alpha", "dns")).lease is None


class TestRemoval:
    def test_a_deleted_deployment_leaves_the_projection(self, two_stores, sessions):
        s3 = boto3.client("s3", region_name="us-east-1")
        put(
            s3,
            "prod-state",
            "terraform/state/alpha/net/terraform.tfstate.tflock",
            lock_body(),
        )
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile("prod")
        listed = s3.list_objects_v2(
            Bucket="prod-state", Prefix="terraform/state/alpha/"
        )
        for item in listed["Contents"]:
            s3.delete_object(Bucket="prod-state", Key=item["Key"])
        assert reconciler.reconcile("prod").deployments == 1
        with sessions() as session:
            assert session.get(db.Deployment, ("prod", "alpha")) is None
            for model in (db.Definition, db.Lock, db.Status, db.SeenObject):
                assert not session.scalars(
                    select(model).where(model.deployment == "alpha")
                ).all()
            assert session.get(db.Deployment, ("prod", "beta")) is not None
            assert session.get(db.Status, ("prod", "beta", "net")) is not None

    def test_a_prefix_left_with_unknown_objects_is_forgotten(self, aws, sessions):
        s3 = bucket("state")
        put(s3, "state", "env/gamma/vpc/terraform.tfstate", "{}")
        store = StoreConfig(
            name="s", region="us-east-1", bucket="state", prefix="env/{deployment}"
        )
        reconciler = Reconciler([store], sessions)
        reconciler.reconcile("s")
        s3.delete_object(Bucket="state", Key="env/gamma/vpc/terraform.tfstate")
        put(s3, "state", "env/gamma/readme.txt", "x")
        reconciler.reconcile("s")
        assert count(sessions, db.Deployment) == 0
        assert count(sessions, db.Definition) == 0

    def test_a_deleted_state_clears_its_key(self, two_stores, sessions):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile("dev")
        boto3.client("s3", region_name="us-west-2").delete_object(
            Bucket="dev-state", Key="tf/sandbox/dns/terraform.tfstate"
        )
        reconciler.reconcile("dev")
        with sessions() as session:
            assert (
                session.get(db.Definition, ("dev", "sandbox", "dns")).state_key is None
            )
            assert session.get(db.Definition, ("dev", "sandbox", "net")).state_key

    def test_an_unconfigured_store_is_forgotten(self, two_stores, sessions):
        Reconciler(two_stores, sessions).reconcile_all()
        Reconciler(two_stores[:1], sessions).reconcile_all()
        with sessions() as session:
            assert session.get(db.Store, "dev") is None
            for model in (
                db.Deployment,
                db.Definition,
                db.Run,
                db.Plan,
                db.Status,
                db.SeenObject,
            ):
                assert not session.scalars(
                    select(model).where(model.store == "dev")
                ).all()
            assert session.get(db.Store, "prod") is not None
            assert session.get(db.Run, ("prod", "R1")) is not None


def _poison(session, store):
    """Add a row the database refuses, so the next flush fails."""
    session.add(
        db.Run(
            store=store,
            record_id="bad",
            run_id="bad",
            deployment="bad",
            status=None,
            started_at=NOW,
            body={},
        )
    )
    session.flush()


class TestFailures:
    def test_a_failing_object_read_does_not_stop_the_rest(
        self, two_stores, sessions, mocker
    ):
        from botocore.exceptions import ClientError

        from tfworker_console import reconcile

        real_get = reconcile._get

        def get(client, bucket_name, key):
            if key.endswith("status/net.json"):
                raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
            return real_get(client, bucket_name, key)

        mocker.patch.object(reconcile, "_get", side_effect=get)
        summary = Reconciler(two_stores, sessions).reconcile("dev")
        assert summary.fetched == 2
        assert summary.errors == [
            "tf/sandbox/_tfworker/live/status/net.json: ClientError"
        ]
        with sessions() as session:
            assert session.get(db.Plan, ("dev", "P1")) is not None
            assert session.get(db.Status, ("dev", "sandbox", "net")) is None

    def test_objects_deleted_after_listing_are_skipped(
        self, two_stores, sessions, mocker
    ):
        from tfworker_console import reconcile

        s3 = boto3.client("s3", region_name="us-west-2")
        lock_key = "tf/sandbox/net/terraform.tfstate.tflock"
        put(s3, "dev-state", lock_key, lock_body())
        reconciler = Reconciler(two_stores, sessions)
        assert reconciler.reconcile("dev").locks == 1
        put(s3, "dev-state", lock_key, lock_body(lock_id="lock-2"))
        status_key = "tf/sandbox/_tfworker/live/status/net.json"
        body = json.loads(
            s3.get_object(Bucket="dev-state", Key=status_key)["Body"].read()
        )
        put(s3, "dev-state", status_key, json.dumps(body, indent=1))
        real_get = reconcile._get

        def get(client, bucket_name, key):
            if key in (lock_key, status_key):
                client.delete_object(Bucket=bucket_name, Key=key)
            return real_get(client, bucket_name, key)

        mocker.patch.object(reconcile, "_get", side_effect=get)
        summary = reconciler.reconcile("dev")
        assert summary.errors == []
        assert (summary.locks, summary.fetched) == (0, 0)
        with sessions() as session:
            assert session.get(db.Lock, ("dev", "sandbox", "net")) is None
            assert session.get(db.Store, "dev").last_error is None
        mocker.stopall()
        assert reconciler.reconcile("dev").removed == 1
        with sessions() as session:
            assert session.get(db.Status, ("dev", "sandbox", "net")) is None

    def test_a_database_error_in_one_deployment_keeps_the_others(
        self, two_stores, sessions, mocker
    ):
        reconciler = Reconciler(two_stores, sessions)
        reconciler.reconcile("prod")
        real_locks = Reconciler._locks

        def locks(self, session, client, store, deployment, listing, summary):
            if deployment == "alpha":
                _poison(session, store.name)
            return real_locks(
                self, session, client, store, deployment, listing, summary
            )

        mocker.patch.object(Reconciler, "_locks", locks)
        summary = reconciler.reconcile("prod")
        assert summary.errors == ["terraform/state/alpha: IntegrityError"]
        assert summary.database_errors == 1
        # skipping rolls nothing back, so a failed deployment's skips count
        assert (summary.deployments, summary.skipped) == (1, 6)
        with sessions() as session:
            assert session.get(db.Deployment, ("prod", "alpha")) is not None
            assert session.get(db.Deployment, ("prod", "beta")) is not None
            assert session.get(db.Run, ("prod", "bad")) is None

    def test_a_failed_deployment_counts_nothing_it_rolled_back(
        self, two_stores, sessions, mocker
    ):
        from botocore.exceptions import ClientError

        from tfworker_console import reconcile

        real_get = reconcile._get

        def get(client, bucket_name, key):
            if key == "terraform/state/alpha/_tfworker/live/status/net.json":
                raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
            return real_get(client, bucket_name, key)

        mocker.patch.object(reconcile, "_get", side_effect=get)
        real_locks = Reconciler._locks

        def locks(self, session, client, store, deployment, listing, summary):
            if deployment == "alpha":
                _poison(session, store.name)
            return real_locks(
                self, session, client, store, deployment, listing, summary
            )

        mocker.patch.object(Reconciler, "_locks", locks)
        summary = Reconciler(two_stores, sessions).reconcile("prod")
        assert summary.errors == [
            "terraform/state/alpha/_tfworker/live/status/net.json: ClientError",
            "terraform/state/alpha: IntegrityError",
        ]
        assert summary.deployments == 1
        assert (summary.fetched, summary.discarded, summary.skipped) == (3, 2, 0)
        assert (summary.removed, summary.locks) == (0, 0)

    def test_a_database_error_rolls_back_and_is_recorded(
        self, two_stores, sessions, mocker
    ):
        mocker.patch.object(
            Reconciler,
            "_forget_deployment",
            side_effect=lambda session, store, name: _poison(session, store),
        )
        reconciler = Reconciler(two_stores, sessions, now=lambda: NOW)
        reconciler.reconcile("dev")
        s3 = boto3.client("s3", region_name="us-west-2")
        for item in s3.list_objects_v2(Bucket="dev-state")["Contents"]:
            s3.delete_object(Bucket="dev-state", Key=item["Key"])
        summary = reconciler.reconcile("dev")
        assert summary.errors and "IntegrityError" in summary.errors[-1]
        with sessions() as session:
            row = session.get(db.Store, "dev")
            assert "IntegrityError" in row.last_error
            assert row.reconciled_at is not None
            assert session.get(db.Deployment, ("dev", "sandbox")) is not None
            assert session.get(db.Run, ("dev", "bad")) is None

    def test_reconcile_all_survives_a_store_that_cannot_be_recorded(
        self, two_stores, sessions, mocker
    ):
        real = Reconciler.reconcile

        def reconcile(self, name):
            if name == "prod":
                raise RuntimeError("database went away")
            return real(self, name)

        mocker.patch.object(Reconciler, "reconcile", reconcile)
        summaries = Reconciler(two_stores, sessions).reconcile_all()
        assert summaries[0].errors == ["database went away"]
        assert summaries[0].database_errors == 1
        assert summaries[1].fetched == 3

    def test_a_failing_store_does_not_stop_the_others(self, two_stores, sessions):
        broken = StoreConfig(
            name="broken", region="us-east-1", bucket="missing", prefix="x/{deployment}"
        )
        summaries = Reconciler([broken] + two_stores, sessions).reconcile_all()
        assert summaries[0].errors and "NoSuchBucket" in summaries[0].errors[0]
        assert summaries[0].database_errors == 0
        assert summaries[1].fetched == 6
        with sessions() as session:
            assert "NoSuchBucket" in session.get(db.Store, "broken").last_error


@pytest.mark.parametrize(
    "path,kind",
    [
        ("live/status/net.json", "status"),
        ("history/2026/11/runs/R.json", "run"),
        ("history/2026/11/plans/net/P/manifest.json", "plan"),
        ("history/2026/11/plans/net/P/plan.log", None),
        ("plans/net/P.json", None),
        ("live/pending/net/P", None),
        ("status/net.json", None),
    ],
)
def test_report_kind(path, kind):
    assert report_kind(path) == kind


def test_classify_ignores_unknown_keys():
    listing = classify(
        "p",
        [
            ("p/_tfworker/live/pending/net/P1", "e"),
            ("p/_tfworker/previews/R/net.tfplan", "e"),
            ("p/_tfworker/history/2026/11/runs/R.json", "e"),
            ("p/_tfworker/runs/2026/11/27/R.json", "e"),
            ("p/_tfworker/status/net.json", "e"),
            ("p/_tfworker/history/2026/runs/R.json", "e"),
            ("p/_tfworker/live/status/net/x.json", "e"),
            ("p/net/sub/terraform.tfstate", "e"),
            ("p/net/other.txt", "e"),
        ],
    )
    assert list(listing.reports) == ["p/_tfworker/history/2026/11/runs/R.json"]
    assert listing.states == {} and listing.locks == {} and listing.leases == {}


class TestStoresConfig:
    def test_load(self, tmp_path):
        path = tmp_path / "stores.yaml"
        path.write_text(
            "stores:\n"
            "  - {name: a, region: us-east-1, bucket: b, prefix: '/t/{deployment}/'}\n"
            "  - {name: c, region: us-east-1, bucket: d, prefix: '{deployment}', credentials: {profile: dev}}\n"
        )
        a, c = load_stores(str(path))
        assert a.prefix == "t/{deployment}" and a.listing_prefix == "t/"
        assert c.listing_prefix == "" and c.credentials.kind == "profile"
        assert load_stores(None) == []
        empty = tmp_path / "empty.yaml"
        empty.write_text("")
        assert load_stores(str(empty)) == []

    def test_prefix_defaults_to_the_workers(self, tmp_path):
        from tfworker.constants import DEFAULT_BACKEND_PREFIX

        path = tmp_path / "stores.yaml"
        path.write_text("stores:\n  - {name: a, region: us-east-1, bucket: b}\n")
        (store,) = load_stores(str(path))
        assert store.prefix == DEFAULT_BACKEND_PREFIX == "terraform/state/{deployment}"
        assert store.listing_prefix == "terraform/state/"
        assert store.credentials.kind == "ambient"

    @pytest.mark.parametrize(
        "prefix",
        ["state", "{deployment}/{deployment}", "pre{deployment}", "{deployment}x/y"],
    )
    def test_bad_template(self, prefix):
        with pytest.raises(ValueError):
            StoreConfig(name="a", region="r", bucket="b", prefix=prefix)

    def test_bad_credentials_and_duplicates(self, tmp_path):
        with pytest.raises(ValueError):
            Credentials(role_arn=ROLE, profile="dev")
        with pytest.raises(ValueError):
            Credentials(external_id="x")
        path = tmp_path / "stores.yaml"
        path.write_text(
            "stores:\n"
            "  - {name: a, region: r, bucket: b, prefix: '{deployment}'}\n"
            "  - {name: a, region: r, bucket: c, prefix: '{deployment}'}\n"
        )
        with pytest.raises(ValueError, match="duplicate store names: a"):
            load_stores(str(path))

    def test_profile_session(self, tmp_path, monkeypatch):
        config = tmp_path / "config"
        config.write_text(
            "[profile dev]\naws_access_key_id = a\naws_secret_access_key = b\n"
        )
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        store = StoreConfig(
            name="a",
            region="eu-west-1",
            bucket="b",
            prefix="{deployment}",
            credentials=Credentials(profile="dev"),
        )
        session = store.session()
        assert session.profile_name == "dev"
        assert session.region_name == "eu-west-1"


def _summaries(result):
    """The store summaries a reconcile logged; every line it wrote is a record."""
    assert result.stdout == ""
    records = [json.loads(line) for line in result.stderr.splitlines()]
    return [r for r in records if r["message"].startswith("reconciled ")]


class TestCli:
    @pytest.fixture
    def env(self, two_stores, tmp_path, monkeypatch, engine):
        path = tmp_path / "stores.yaml"
        path.write_text(json.dumps({"stores": [s.model_dump() for s in two_stores]}))
        monkeypatch.setenv("TFWORKER_CONSOLE_STORES_FILE", str(path))
        monkeypatch.setenv(
            "TFWORKER_CONSOLE_DATABASE_URL",
            engine.url.render_as_string(hide_password=False),
        )

    def test_upgrade(self, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "TFWORKER_CONSOLE_DATABASE_URL", f"sqlite:///{tmp_path}/new.db"
        )
        result = CliRunner().invoke(main, ["db", "upgrade"])
        assert result.exit_code == 0, result.output
        assert "up to date" in result.output

    def test_reconcile_needs_the_schema_at_head(
        self, two_stores, tmp_path, monkeypatch
    ):
        path = tmp_path / "stores.yaml"
        path.write_text(json.dumps({"stores": [s.model_dump() for s in two_stores]}))
        monkeypatch.setenv("TFWORKER_CONSOLE_STORES_FILE", str(path))
        monkeypatch.setenv(
            "TFWORKER_CONSOLE_DATABASE_URL", f"sqlite:///{tmp_path}/new.db"
        )
        result = CliRunner().invoke(main, ["reconcile"])
        assert result.exit_code == 1
        assert "database: the database schema is not migrated" in result.output

    def test_needs_a_database(self, monkeypatch):
        monkeypatch.delenv("TFWORKER_CONSOLE_DATABASE_URL", raising=False)
        result = CliRunner().invoke(main, ["db", "upgrade"])
        assert result.exit_code == 1
        assert "TFWORKER_CONSOLE_DATABASE_URL" in result.output

    def test_reconcile_one_store(self, env):
        result = CliRunner().invoke(main, ["reconcile", "--store", "dev"])
        assert result.exit_code == 0, result.output
        (summary,) = _summaries(result)
        assert (summary["store"], summary["fetched"]) == ("dev", 3)

    def test_reconcile_from_a_base_role(self, env, monkeypatch, mocker):
        monkeypatch.setenv("TFWORKER_CONSOLE_AWS_ROLE_ARN", ROLE)
        spy = mocker.spy(AwsSessions, "session")
        result = CliRunner().invoke(main, ["reconcile", "--store", "dev"])
        assert result.exit_code == 0, result.output
        (summary,) = _summaries(result)
        assert (summary["store"], summary["fetched"]) == ("dev", 3)
        assert spy.call_args.args[0].role_arn == ROLE

    def test_rebuild(self, env):
        result = CliRunner().invoke(main, ["reconcile", "--rebuild"])
        assert result.exit_code == 0, result.output
        assert [s["store"] for s in _summaries(result)] == ["prod", "dev"]

    def test_reconcile_every_store_forgets_removed_ones(self, env, sessions):
        with sessions() as session:
            session.add(
                db.Store(
                    name="gone",
                    bucket="old",
                    prefix="p",
                    region="us-east-1",
                    credentials="default",
                )
            )
            session.commit()
        result = CliRunner().invoke(main, ["reconcile"])
        assert result.exit_code == 0, result.output
        assert [s["store"] for s in _summaries(result)] == ["prod", "dev"]
        with sessions() as session:
            assert session.get(db.Store, "gone") is None

    def test_bad_arguments(self, env):
        assert CliRunner().invoke(main, ["reconcile", "--store", "nope"]).exit_code == 2
        assert (
            CliRunner()
            .invoke(main, ["reconcile", "--rebuild", "--store", "dev"])
            .exit_code
            == 2
        )

    def test_a_lock_released_mid_reconcile_exits_zero(self, env, mocker):
        from tfworker_console import reconcile

        s3 = boto3.client("s3", region_name="us-west-2")
        lock_key = "tf/sandbox/net/terraform.tfstate.tflock"
        put(s3, "dev-state", lock_key, lock_body())
        real_get = reconcile._get

        def get(client, bucket_name, key):
            if key == lock_key:
                client.delete_object(Bucket=bucket_name, Key=key)
            return real_get(client, bucket_name, key)

        mocker.patch.object(reconcile, "_get", side_effect=get)
        result = CliRunner().invoke(main, ["reconcile", "--store", "dev"])
        assert result.exit_code == 0, result.output

    def test_errors_exit_nonzero(self, env, two_stores):
        boto3.client("s3", region_name="us-west-2").put_object(
            Bucket="dev-state",
            Key="tf/sandbox/_tfworker/live/status/bad.json",
            Body=b"{}",
        )
        result = CliRunner().invoke(main, ["reconcile", "--store", "dev"])
        assert result.exit_code == 1

    def test_store_errors_without_failing(self, env, two_stores):
        boto3.client("s3", region_name="us-west-2").put_object(
            Bucket="dev-state",
            Key="tf/sandbox/_tfworker/live/status/bad.json",
            Body=b"{}",
        )
        result = CliRunner().invoke(main, ["reconcile", "--no-fail-on-store-errors"])
        assert result.exit_code == 0, result.output
        summaries = {s["store"]: s for s in _summaries(result)}
        assert summaries["dev"]["errors"]
        assert summaries["dev"]["level"] == "WARN"
        assert not summaries["prod"]["errors"]
        assert summaries["prod"]["level"] == "INFO"
        assert summaries["prod"]["message"] == (
            "reconciled prod: 2 deployments, 6 fetched, 0 discarded, "
            "0 skipped, 0 removed, 0 locks held, 0 errors"
        )
        assert "stores with errors, exiting 0: dev" in result.stderr

    def test_one_store_with_errors_without_failing(self, env):
        boto3.client("s3", region_name="us-west-2").put_object(
            Bucket="dev-state",
            Key="tf/sandbox/_tfworker/live/status/bad.json",
            Body=b"{}",
        )
        result = CliRunner().invoke(
            main, ["reconcile", "--store", "dev", "--no-fail-on-store-errors"]
        )
        assert result.exit_code == 0, result.output

    def test_database_errors_fail_without_failing_on_store_errors(self, env, mocker):
        mocker.patch.object(
            Reconciler,
            "_forget_deployment",
            side_effect=lambda session, store, name: _poison(session, store),
        )
        CliRunner().invoke(main, ["reconcile", "--store", "dev"])
        s3 = boto3.client("s3", region_name="us-west-2")
        for item in s3.list_objects_v2(Bucket="dev-state")["Contents"]:
            s3.delete_object(Bucket="dev-state", Key=item["Key"])
        result = CliRunner().invoke(
            main, ["reconcile", "--store", "dev", "--no-fail-on-store-errors"]
        )
        assert result.exit_code == 1
        (summary,) = _summaries(result)
        assert summary["database_errors"] == 1
        assert summary["error_count"] == 1
        assert summary["message"].endswith(", 1 errors")

    def test_configuration_errors_fail_without_failing_on_store_errors(
        self, env, tmp_path, monkeypatch
    ):
        path = tmp_path / "broken.yaml"
        path.write_text("stores: [")
        monkeypatch.setenv("TFWORKER_CONSOLE_STORES_FILE", str(path))
        result = CliRunner().invoke(main, ["reconcile", "--no-fail-on-store-errors"])
        assert result.exit_code == 1


class TestScheduler:
    def test_runs_until_stopped(self, two_stores, sessions):
        scheduler = ReconcileScheduler(Reconciler(two_stores, sessions), interval=3600)
        scheduler.start()
        scheduler.stop()
        assert count(sessions, db.Run) == 2

    def test_a_failing_run_is_logged(self, mocker, caplog):
        reconciler = mocker.Mock()
        reconciler.reconcile_all.side_effect = RuntimeError("down")
        ReconcileScheduler(reconciler, 1).run_once()
        (record,) = caplog.records
        assert record.levelname == "ERROR" and "down" in record.getMessage()
        # not a failure of something outside the console, so it keeps its traceback
        assert record.exc_info

    def test_each_store_is_one_record(self, mocker, caplog):
        reconciler = mocker.Mock()
        reconciler.reconcile_all.return_value = [
            StoreSummary("prod", deployments=2, fetched=6),
            StoreSummary("dev", errors=[f"key{i}: ValidationError" for i in range(20)]),
        ]
        caplog.set_level(logging.INFO, "tfworker_console")
        ReconcileScheduler(reconciler, 1).run_once()
        prod, dev = caplog.records
        assert prod.levelname == "INFO" and prod.store == "prod"
        assert (prod.deployments, prod.fetched, prod.error_count) == (2, 6, 0)
        assert dev.levelname == "WARNING" and dev.getMessage().endswith(", 20 errors")
        assert dev.error_count == 20 and len(dev.errors) == LOGGED_ERRORS

    def test_an_unreachable_database_is_one_line(self, mocker, caplog):
        reconciler = mocker.Mock()
        reconciler.reconcile_all.side_effect = OperationalError(
            "SELECT 1", {}, Exception("password authentication failed")
        )
        ReconcileScheduler(reconciler, 1).run_once()
        (record,) = caplog.records
        assert record.getMessage() == (
            "scheduled reconcile failed: password authentication failed"
        )
        assert not record.exc_info and record.error_type == "OperationalError"

    def test_app_schedules_when_configured(self, two_stores, tmp_path, engine):
        from fastapi.testclient import TestClient

        from tfworker_console.app import create_app
        from tfworker_console.settings import ConsoleSettings

        path = tmp_path / "stores.yaml"
        path.write_text(json.dumps({"stores": [s.model_dump() for s in two_stores]}))
        settings = ConsoleSettings(
            database_url=engine.url.render_as_string(hide_password=False),
            stores_file=str(path),
            reconcile_interval=3600,
        )
        with TestClient(create_app(settings)) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 200
            assert ready.json()["checks"]["schema"] == "ok"
        assert count(db.session_factory(engine), db.Run) == 2


class TestLargeRows:
    """
    MySQL's filesort holds whole rows, JSON included, and fails on any row
    larger than its sort buffer (256 KiB by default).
    """

    @staticmethod
    def big_record(deployment, prefix):
        run = record(
            deployment,
            prefix,
            definitions=["net"] + [f"definition-{n:04d}" for n in range(400)],
        )
        modules = [
            ModuleSource(
                key=f"module.m{n}",
                source=f"git::https://example.com/modules/{'x' * 60}-{n}.git",
                kind="git",
                ref="0" * 40,
            )
            for n in range(20)
        ]
        for result in run.definitions:
            result.module_sources = modules
            if result.definition == "net":
                result.module_sources = modules * 150
            result.phases = {
                "plan": PhaseResult(
                    action="plan", status="succeeded", finished_at=run.started_at
                )
            }
        return run

    def test_records_larger_than_the_sort_buffer(self, aws, sessions):
        s3 = bucket("large-state")
        for n in range(30):
            prefix = f"tf/d{n:02d}"
            put(s3, "large-state", f"{prefix}/net/terraform.tfstate", "{}")
            for i in range(3):
                run = record(f"named-d{n:02d}", prefix, record_id=f"R{n}-{i}")
                run.started_at = NOW + timedelta(minutes=i)
                put(
                    s3,
                    "large-state",
                    f"{prefix}/_tfworker/history/2026/11/runs/R{n}-{i}.json",
                    run,
                )
        prefix = "tf/d07"
        run = self.big_record("named-big", prefix)
        run.started_at = NOW + timedelta(hours=1)
        assert len(run.model_dump_json()) > 2 * 256 * 1024
        put(s3, "large-state", f"{prefix}/_tfworker/history/2026/11/runs/R1.json", run)
        plan = manifest("named-big", prefix)
        plan.module_sources = run.definitions[1].module_sources * 200
        plan.history = [StatusChange(status="pending", at=NOW)]
        put(
            s3,
            "large-state",
            f"{prefix}/_tfworker/history/2026/11/plans/net/P1/manifest.json",
            plan,
        )
        stores = [
            StoreConfig(
                name="large",
                region="us-east-1",
                bucket="large-state",
                prefix="tf/{deployment}",
            )
        ]

        summary = Reconciler(stores, sessions, now=lambda: NOW).reconcile("large")

        assert summary.errors == []
        assert summary.deployments == 30
        with sessions() as session:
            assert session.get(db.Deployment, ("large", "d07")).record_name == (
                "named-big"
            )
            if session.bind.dialect.name == "mysql":  # pragma: no cover
                session.execute(text("ANALYZE TABLE runs, run_definitions, plans"))
            scope = Scope()
            assert queries.runs(session, scope)[0].record_id == "R1"
            assert queries.plan(session, scope, "large", "P1", NOW).run.record_id == (
                "R1"
            )
            view = queries.definition(session, scope, "definition-0001", NOW, 600)
            assert [r.record_id for r in view.deployments[0].recent_runs] == ["R1"]
            timeline = queries.timeline(session, scope, "net")
            assert {e.run_id for e in timeline if e.kind == "phase"} >= {"run-R1"}
            assert [e for e in timeline if e.kind == "plan"]


def test_by_key_checks_each_key_has_every_part(sessions):
    with sessions() as session:
        with pytest.raises(ValueError, match="2 parts"):
            db.by_key(session, db.Run, [("R1",)])
        assert db.by_key(session, db.Run, []) == []
