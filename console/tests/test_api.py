import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from tfworker.report import (
    BackendLocation,
    ChangeSummary,
    DefinitionResult,
    ModuleSource,
    PhaseResult,
    PlanManifest,
    Provenance,
    RunRecord,
)
from tfworker.report.models import LOCAL_MODULE_TAG
from tfworker.report.status import merge_status

from tfworker_console import db, plans, queries, web
from tfworker_console.app import create_app
from tfworker_console.migrate import upgrade
from tfworker_console.queries import Scope
from tfworker_console.reconcile import Reconciler, StoreSummary
from tfworker_console.settings import ConsoleSettings

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def _json(model) -> dict:
    return model.model_dump(mode="json", by_alias=True)


def _state(prefix, definition):
    return BackendLocation(
        backend="s3", state_key=f"{prefix}/{definition}/terraform.tfstate"
    )


def phase(action, status, at, reason=None):
    return PhaseResult(
        action=action,
        status=status,
        started_at=at,
        finished_at=at + timedelta(minutes=1),
        reason=reason,
    )


def result(definition, phases, ref="v1", changes=None, tags=()):
    return DefinitionResult(
        definition=definition,
        state=_state("p", definition),
        phases={p.action: p for p in phases},
        changes=changes,
        module_sources=(
            [
                ModuleSource(
                    key="vpc",
                    source="git::https://example.com/modules.git",
                    kind="git",
                    ref=ref,
                    sha=ref * 8,
                )
            ]
            if ref
            else []
        ),
        tags=list(tags),
    )


def record(deployment, record_id, started, results):
    failed = any(p.status == "failed" for r in results for p in r.phases.values())
    return RunRecord(
        record_id=record_id,
        run_id=f"run-{record_id}",
        deployment=deployment,
        started_at=started,
        finished_at=started + timedelta(minutes=5),
        status="failed" if failed else "succeeded",
        actions=["plan", "apply"],
        provenance=Provenance(plan_storage="backend"),
        definitions=results,
    )


def runs_for_seed():
    """(store, record) pairs, oldest first, as a worker would write them."""
    t0, t_fail, t_drift = NOW - 30 * HOUR, NOW - HOUR, NOW - 90 * MINUTE
    t_beta, t_sandbox = NOW - 2 * HOUR, NOW - 3 * HOUR
    add2 = ChangeSummary(add=2, destroy=1)
    return [
        (
            "prod",
            record(
                "alpha",
                "R0",
                t0,
                [
                    result(
                        "net",
                        [
                            phase("plan", "succeeded", t0),
                            phase("apply", "succeeded", t0 + MINUTE),
                        ],
                        changes=add2,
                    ),
                ],
            ),
        ),
        (
            "prod",
            record(
                "beta-us",
                "R6",
                t0,
                [
                    result(
                        "dns",
                        [
                            phase("plan", "succeeded", t0),
                            phase("apply", "failed", t0 + MINUTE, "exit 1"),
                        ],
                        ref=None,
                        changes=add2,
                    ),
                ],
            ),
        ),
        (
            "dev",
            record(
                "sandbox",
                "R3",
                t_sandbox,
                [
                    result(
                        "net",
                        [
                            phase("plan", "succeeded", t_sandbox),
                            phase("apply", "skipped", t_sandbox),
                        ],
                        ref="v2",
                        changes=ChangeSummary(),
                    ),
                ],
            ),
        ),
        (
            "prod",
            record(
                "beta-us",
                "R2",
                t_beta,
                [
                    result(
                        "net",
                        [
                            phase("plan", "succeeded", t_beta),
                            phase("apply", "skipped", t_beta),
                        ],
                        ref="v2",
                        changes=add2,
                    ),
                    result(
                        "dns",
                        [
                            phase("plan", "succeeded", t_beta),
                            phase("apply", "succeeded", t_beta + MINUTE),
                        ],
                        ref=None,
                        changes=add2,
                    ),
                ],
            ),
        ),
        (
            "prod",
            record(
                "alpha",
                "R5",
                t_drift,
                [
                    result(
                        "dns",
                        [phase("plan", "succeeded", t_drift)],
                        ref=None,
                        changes=ChangeSummary(add=1),
                    ),
                ],
            ),
        ),
        (
            "prod",
            record(
                "alpha",
                "R1",
                t_fail,
                [
                    result(
                        "net",
                        [
                            phase("plan", "succeeded", t_fail),
                            phase("apply", "failed", t_fail + MINUTE, "exit 1"),
                        ],
                        changes=add2,
                        tags=[LOCAL_MODULE_TAG],
                    ),
                ],
            ),
        ),
    ]


def _plan(store, deployment, plan_id, status="pending", storage="backend", at=NOW):
    body = PlanManifest(
        plan_id=plan_id,
        run_id="run-R2",
        deployment=deployment,
        definition="net",
        storage=storage,
        plan_key=f"{deployment}/net/{plan_id}.tfplan",
        sha256="0" * 64,
        size=10,
        changes=ChangeSummary(add=2, destroy=1),
        created_at=at,
        expires_at=at + 24 * HOUR,
    )
    if status != "pending":
        body = body.moved(status, at=at + HOUR, run_id="run-R9", reason="done")
    return db.Plan(store=store, plan_id=plan_id, **plans.columns(body))


def _lock(store, deployment, definition, who, created, lease=None):
    return db.Lock(
        store=store,
        deployment=deployment,
        definition=definition,
        lock_id=f"lock-{definition}",
        who=who,
        operation="OperationTypeApply",
        created=created,
        lease=lease,
        observed_at=NOW,
    )


def _lease(host, heartbeat_at):
    return {
        "definition": "vpc",
        "action": "apply",
        "who": f"runner@{host}",
        "host": host,
        "pid": 7,
        "started_at": (heartbeat_at - timedelta(minutes=5)).isoformat(),
        "heartbeat_at": heartbeat_at.isoformat(),
        "heartbeat_seconds": 30,
    }


def seed(session):
    for store, name, record_name in (
        ("prod", "alpha", None),
        ("prod", "beta-us", "beta"),
        ("dev", "sandbox", None),
    ):
        session.add(
            db.Deployment(
                store=store,
                name=name,
                prefix=f"tf/{name}",
                record_name=record_name,
                discovered_from="record" if record_name else "template",
                first_seen=NOW - 48 * HOUR,
                last_seen=NOW,
            )
        )
    session.flush()
    for store, deployment, definition in (
        ("prod", "alpha", "net"),
        ("prod", "alpha", "dns"),
        ("prod", "alpha", "vpc"),
        ("prod", "beta-us", "net"),
        ("prod", "beta-us", "dns"),
        ("dev", "sandbox", "net"),
    ):
        session.add(
            db.Definition(
                store=store,
                deployment=deployment,
                name=definition,
                state_key=f"tf/{deployment}/{definition}/terraform.tfstate",
                last_seen=NOW,
            )
        )
    reconciler = Reconciler([], None, now=lambda: NOW)
    statuses = {}
    for store, run in runs_for_seed():
        reconciler._project(
            session, store, run.deployment, "run", run.model_dump_json(by_alias=True)
        )
        for item in run.definitions:
            key = (store, run.deployment, item.definition)
            statuses[key] = merge_status(statuses.get(key), run, item, NOW)
    for (store, deployment, definition), status in statuses.items():
        session.add(
            db.Status(
                store=store,
                deployment=deployment,
                definition=definition,
                updated_at=status.updated_at,
                body=_json(status),
            )
        )
    session.add_all(
        [
            _plan("prod", "beta-us", "P1", at=NOW - 2 * HOUR),
            _plan("prod", "alpha", "P2", storage="preview", at=NOW - HOUR),
            _plan("dev", "sandbox", "P3", status="discarded", at=NOW - 3 * HOUR),
            # live: a fresh lease from the holder
            _lock(
                "prod",
                "alpha",
                "vpc",
                "runner@pod-1",
                NOW - 10 * timedelta(minutes=1),
                _lease("pod-1", NOW - timedelta(seconds=20)),
            ),
            # stale: no lease and older than lock_stale_after
            _lock("prod", "beta-us", "net", "person@laptop", NOW - 3 * HOUR),
            # stale: the holder's lease stopped beating
            _lock(
                "dev",
                "sandbox",
                "net",
                "runner@pod-2",
                NOW - 30 * timedelta(minutes=1),
                _lease("pod-2", NOW - 20 * timedelta(minutes=1)),
            ),
        ]
    )
    session.commit()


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
    sessions = db.session_factory(engine)
    with sessions() as session:
        seed(session)
    return sessions


@pytest.fixture
def client(engine, sessions):
    settings = ConsoleSettings(
        database_url=engine.url.render_as_string(hide_password=False),
        reconcile_interval=0,
    )
    app = create_app(settings)
    app.state.sessions = sessions
    app.state.clock = lambda: NOW
    return TestClient(app)


def health_of(rows):
    return [(r["deployment"], r["definition"], r["health"]) for r in rows]


class TestFleet:
    def test_exceptions_first_with_counts(self, client):
        body = client.get("/api/v1/fleet").json()
        assert body["counts"] == {
            "failing": 1,
            "changes": 2,
            "locked": 2,
            "unreported": 0,
            "ok": 1,
        }
        assert health_of(body["exceptions"]) == [
            ("alpha", "net", "failing"),
            ("alpha", "dns", "changes"),
            ("beta-us", "net", "changes"),
            ("sandbox", "net", "locked"),
            ("alpha", "vpc", "locked"),
        ]
        failing = body["exceptions"][0]
        assert failing["last_failure"]["reason"] == "exit 1"
        assert body["exceptions"][2]["locked"] is True

    def test_scoped_to_a_store_and_deployment(self, client):
        body = client.get("/api/v1/fleet?store=prod&deployment=beta-us").json()
        assert body["counts"]["ok"] == 1
        assert health_of(body["exceptions"]) == [("beta-us", "net", "changes")]

    def test_empty_picker_values_mean_all(self, client):
        body = client.get("/api/v1/fleet?store=&deployment=").json()
        assert sum(body["counts"].values()) == 6


def test_deployments(client):
    rows = client.get("/api/v1/deployments").json()
    assert [(r["store"], r["deployment"], r["record_name"]) for r in rows] == [
        ("dev", "sandbox", None),
        ("prod", "alpha", None),
        ("prod", "beta-us", "beta"),
    ]
    alpha = rows[1]
    assert alpha["definitions"] == 3
    assert alpha["counts"] == {
        "failing": 1,
        "changes": 1,
        "locked": 1,
        "unreported": 0,
        "ok": 0,
    }
    scoped = client.get("/api/v1/deployments?store=prod&deployment=alpha").json()
    assert [r["deployment"] for r in scoped] == ["alpha"]


def test_pending_rows_show_their_plan_without_one_in_status(client, sessions):
    def beta():
        rows = client.get("/api/v1/fleet").json()["exceptions"]
        (row,) = [r for r in rows if r["deployment"] == "beta-us"]
        return row

    assert beta()["health"] == "changes"
    with sessions() as session:
        status = session.get(db.Status, ("prod", "beta-us", "net"))
        body = dict(status.body)
        body.pop("pending_plan", None)
        status.body = body
        plan = session.get(db.Plan, ("prod", "P1"))
        session.commit()
        run_id, created = plan.body["run_id"], plan.created_at
    row = beta()
    assert row["health"] == "changes"
    # taken from the plan's own manifest
    assert row["pending_plan"]["run_id"] == run_id
    assert row["pending_plan"]["status"] == "pending"
    assert (row["pending_plan"]["add"], row["pending_plan"]["destroy"]) == (2, 1)
    assert row["pending_plan"]["at"].startswith(created.strftime("%Y-%m-%dT%H:%M"))
    # and with no status at all
    with sessions() as session:
        session.delete(session.get(db.Status, ("prod", "beta-us", "net")))
        session.commit()
    row = beta()
    assert row["health"] == "changes"
    assert row["pending_plan"]["run_id"] == run_id


class TestDefinition:
    def test_across_deployments(self, client):
        body = client.get("/api/v1/definitions/net").json()
        assert body["definition"] == "net"
        by = {
            (d["health"]["store"], d["health"]["deployment"]): d
            for d in body["deployments"]
        }
        assert list(by) == [
            ("dev", "sandbox"),
            ("prod", "alpha"),
            ("prod", "beta-us"),
        ]
        assert by[("prod", "beta-us")]["pending_plan"]["plan_id"] == "P1"
        assert by[("prod", "beta-us")]["lock"]["state"] == "stale"
        # an older worker's preview plan is never pending
        assert "previews" not in by[("prod", "alpha")]
        assert by[("prod", "alpha")]["pending_plan"] is None
        assert [r["record_id"] for r in by[("prod", "alpha")]["recent_runs"]] == [
            "R1",
            "R0",
        ]
        assert "modules" not in body
        assert "modules" not in by[("prod", "alpha")]

    def test_a_busy_deployment_does_not_crowd_out_a_quiet_one(self, client, sessions):
        with sessions() as session:
            for n in range(12):
                at = NOW - MINUTE * (n + 1)
                session.add(
                    db.Run(
                        store="prod",
                        record_id=f"busy-{n:02}",
                        run_id=f"busy-{n:02}",
                        deployment="beta-us",
                        status="succeeded",
                        started_at=at,
                        finished_at=at,
                        body={"actions": ["plan"], "definitions": []},
                    )
                )
                session.add(
                    db.RunDefinition(
                        store="prod",
                        record_id=f"busy-{n:02}",
                        definition="net",
                        deployment="beta-us",
                        started_at=at,
                        phases={},
                        module_sources=[],
                        tags=[],
                        local_modules=False,
                    )
                )
            session.commit()
        with sessions() as session:
            view = queries.definition(session, Scope(), "net", NOW, 3600, recent=3)
            prod = queries.definition(
                session, Scope(stores=["prod"]), "net", NOW, 3600, recent=3
            )
        by = {(d.health.store, d.health.deployment): d for d in view.deployments}
        assert [r.record_id for r in by[("prod", "beta-us")].recent_runs] == [
            "busy-00",
            "busy-01",
            "busy-02",
        ]
        assert [r.record_id for r in by[("prod", "alpha")].recent_runs] == ["R1", "R0"]
        assert by[("dev", "sandbox")].recent_runs
        assert {d.health.store for d in prod.deployments} == {"prod"}

    def test_recent_runs_show_the_definitions_own_outcome(self, client, sessions):
        at = NOW - 10 * MINUTE
        mixed = record(
            "beta-us",
            "R7",
            at,
            [
                result("net", [phase("plan", "succeeded", at)], ref=None),
                result("dns", [phase("plan", "failed", at, "Error: boom")], ref=None),
            ],
        )
        mixed.definitions[0].changes = ChangeSummary()
        assert mixed.status == "failed"
        with sessions() as session:
            Reconciler([], None, now=lambda: NOW)._project(
                session, "prod", "beta-us", "run", mixed.model_dump_json(by_alias=True)
            )
            session.commit()
        body = client.get("/api/v1/definitions/net").json()
        by = {
            (d["health"]["store"], d["health"]["deployment"]): d["recent_runs"]
            for d in body["deployments"]
        }
        outcomes = {
            key: [(r["record_id"], r["outcome"], r["plan_id"]) for r in runs]
            for key, runs in by.items()
        }
        assert outcomes[("prod", "beta-us")] == [
            ("R7", "no_changes", None),
            ("R2", "changes", "P1"),
        ]
        assert outcomes[("prod", "alpha")] == [
            ("R1", "failed", None),
            ("R0", "applied", None),
        ]
        assert outcomes[("dev", "sandbox")] == [("R3", "no_changes", None)]
        (failed,) = [r for r in by[("prod", "alpha")] if r["record_id"] == "R1"]
        assert failed["reason"] == "exit 1"
        (changed,) = [r for r in by[("prod", "beta-us")] if r["record_id"] == "R2"]
        assert (changed["add"], changed["change"], changed["destroy"]) == (2, 0, 1)

    def test_recent_run_chips_link_to_the_plan_or_the_run(self, client):
        page = client.get("/definitions/net").text
        assert "/api/v1/runs/" not in page
        assert 'class="o-changes" href="/plans/prod/P1"' in page
        assert 'class="o-failed" href="/runs/run-R1"' in page
        assert "exit 1 · run run-R1" in page
        assert 'class="o-applied" href="/runs/run-R0"' in page
        assert "+2 ~0 -1" in page
        assert "opens its plan" in page and "opens the run" in page
        assert "– skipped" in page

    @pytest.mark.parametrize(
        "phases, changes, expected",
        [
            ({"init": "succeeded", "plan": "failed"}, None, "failed"),
            ({"plan": "succeeded", "apply": "failed"}, {"add": 1}, "failed"),
            ({"plan": "skipped", "apply": "succeeded"}, None, "applied"),
            ({"plan": "succeeded", "destroy": "succeeded"}, {}, "destroyed"),
            ({"plan": "succeeded"}, {"import": 1}, "changes"),
            ({"plan": "succeeded"}, {"output_changes": 2}, "changes"),
            ({"plan": "succeeded"}, {"move": 1}, "changes"),
            ({"plan": "succeeded"}, {"add": 0}, "no_changes"),
            ({"plan": "succeeded"}, None, "succeeded"),
            ({"init": "succeeded", "plan": "skipped"}, None, "skipped"),
            ({"init": "succeeded"}, None, "succeeded"),
        ],
    )
    def test_run_outcome(self, phases, changes, expected):
        item = {
            "phases": {a: {"action": a, "status": s} for a, s in phases.items()},
            "changes": changes,
        }
        assert queries._outcome(item) == expected

    def test_a_missing_definition_is_not_the_runs_status(self):
        assert queries._outcome(None) == "unknown"

    def test_a_plan_belongs_to_the_record_that_made_it(self, client, sessions):
        # a retry under the plan job's run id, which made no plan of its own
        retry = record(
            "beta-us",
            "R8",
            NOW - 30 * MINUTE,
            [result("net", [phase("plan", "failed", NOW - 30 * MINUTE)])],
        )
        retry.run_id = "run-R2"
        with sessions() as session:
            Reconciler([], None, now=lambda: NOW)._project(
                session, "prod", "beta-us", "run", retry.model_dump_json(by_alias=True)
            )
            orphan = _plan("prod", "beta-us", "P9", at=NOW - 30 * MINUTE)
            orphan.run_id = None
            session.add(orphan)
            session.commit()
        runs = {
            r["record_id"]: r
            for d in client.get("/api/v1/definitions/net").json()["deployments"]
            if d["health"]["deployment"] == "beta-us"
            for r in d["recent_runs"]
        }
        assert runs["R8"]["outcome"] == "failed"
        assert runs["R8"]["plan_id"] is None
        assert runs["R2"]["plan_id"] == "P1"

    def test_counts_are_null_without_a_change_summary(self, client, sessions):
        at = NOW - 5 * MINUTE
        apply = record(
            "beta-us",
            "R9",
            at,
            [
                result(
                    "net",
                    [
                        phase("plan", "skipped", at),
                        phase("apply", "failed", at, 'Error: "x" <y>'),
                    ],
                )
            ],
        )
        with sessions() as session:
            Reconciler([], None, now=lambda: NOW)._project(
                session, "prod", "beta-us", "run", apply.model_dump_json(by_alias=True)
            )
            session.commit()
        (run,) = [
            r
            for d in client.get("/api/v1/definitions/net").json()["deployments"]
            for r in d["recent_runs"]
            if r["record_id"] == "R9"
        ]
        assert (run["add"], run["outputs"], run["outcome"]) == (None, None, "failed")
        page = client.get("/definitions/net").text
        assert "Error: &#34;x&#34; &lt;y&gt;" in page
        assert "<y>" not in page

    def test_unknown_is_404(self, client):
        assert client.get("/api/v1/definitions/nope").status_code == 404
        assert client.get("/definitions/nope").status_code == 404

    def test_timeline_newest_first(self, client):
        rows = client.get("/api/v1/definitions/net/timeline").json()
        ats = [r["at"] for r in rows]
        assert ats == sorted(ats, reverse=True)
        kinds = {(r["deployment"], r["kind"], r["action"], r["status"]) for r in rows}
        assert ("alpha", "phase", "apply", "failed") in kinds
        assert ("sandbox", "plan", "plan P3", "discarded") in kinds
        assert len(client.get("/api/v1/definitions/net/timeline?limit=2").json()) == 2

    def test_definition_names_with_slashes(self, client, sessions):
        with sessions() as session:
            session.add(
                db.Definition(
                    store="dev",
                    deployment="sandbox",
                    name="team/net",
                    state_key=None,
                    last_seen=NOW,
                )
            )
            session.commit()
        body = client.get("/api/v1/definitions/team/net").json()
        assert body["definition"] == "team/net"
        assert client.get("/api/v1/definitions/team/net/timeline").json() == []
        assert client.get("/definitions/team/net").status_code == 200


class TestLists:
    def test_plans(self, client):
        rows = client.get("/api/v1/plans").json()
        assert [r["plan_id"] for r in rows] == ["P2", "P1", "P3"]
        assert rows[1]["add"] == 2 and rows[1]["destroy_count"] == 1
        pending = client.get("/api/v1/plans?status=pending&definition=net").json()
        assert [r["plan_id"] for r in pending] == ["P2", "P1"]

    def test_locks(self, client):
        rows = client.get("/api/v1/locks").json()
        assert [(r["deployment"], r["state"]) for r in rows] == [
            ("beta-us", "stale"),
            ("sandbox", "stale"),
            ("alpha", "live"),
        ]
        assert rows[2]["age_seconds"] == 600.0
        live = client.get("/api/v1/locks?state=live").json()
        assert [r["definition"] for r in live] == ["vpc"]
        assert client.get("/api/v1/locks?state=other").status_code == 422

    def test_runs(self, client):
        rows = client.get("/api/v1/runs").json()
        assert [r["record_id"] for r in rows] == ["R1", "R5", "R2", "R3", "R6", "R0"]
        assert rows[0]["definitions"] == ["net"] and "intent" not in rows[0]
        failed = client.get("/api/v1/runs?status=failed").json()
        assert [r["record_id"] for r in failed] == ["R1", "R6"]
        dns = client.get("/api/v1/runs?definition=dns&store=prod").json()
        assert [r["record_id"] for r in dns] == ["R5", "R2", "R6"]
        assert client.get("/api/v1/runs?definition=nope").json() == []
        assert len(client.get("/api/v1/runs?limit=1").json()) == 1

    def test_run_record(self, client):
        body = client.get("/api/v1/runs/prod/R1").json()
        assert body["schema"] == "tfworker.run/v1"
        assert client.get("/api/v1/runs/prod/nope").status_code == 404


def test_times_are_stored_and_returned_in_utc(sessions):
    pacific = timezone(timedelta(hours=-8))
    run = record(
        "sandbox",
        "R9",
        (NOW - 30 * MINUTE).astimezone(pacific),
        [result("net", [phase("apply", "succeeded", NOW)])],
    )
    with sessions() as session:
        Reconciler([], None)._project(
            session, "dev", "sandbox", "run", run.model_dump_json(by_alias=True)
        )
        session.commit()
    with sessions() as session:
        row = session.get(db.Run, ("dev", "R9"))
        assert row.started_at == NOW - 30 * MINUTE
        assert row.started_at.utcoffset() == timedelta(0)
        newest = queries.runs(session, Scope(["dev"]), limit=1)
        assert [r.record_id for r in newest] == ["R9"]


class TestHealth:
    def status(self, *runs):
        status = None
        for run in runs:
            status = merge_status(status, run, run.definitions[0], NOW)
        return _json(status)

    def test_a_first_apply_that_fails_is_failing(self):
        run = record("d", "A", NOW, [result("net", [phase("apply", "failed", NOW)])])
        assert queries._health(self.status(run), False, False) == "failing"

    def test_a_clean_plan_after_a_failed_plan_recovers(self):
        failed = record(
            "d", "A", NOW - HOUR, [result("net", [phase("plan", "failed", NOW - HOUR)])]
        )
        clean = record(
            "d",
            "B",
            NOW,
            [result("net", [phase("plan", "succeeded", NOW)], changes=ChangeSummary())],
        )
        assert queries._health(self.status(failed), False, False) == "failing"
        assert queries._health(self.status(failed, clean), False, False) == "ok"

    def test_times_are_compared_as_times(self):
        body = {
            "last_apply": {
                "run_id": "a",
                "at": "2026-11-27T10:00:00Z",
                "status": "succeeded",
            },
            "last_failure": {
                "run_id": "b",
                "at": "2026-11-27T10:00:00.500000Z",
                "status": "failed",
            },
        }
        assert queries._health(body, False, False) == "failing"
        body["last_failure"]["at"] = "2026-11-27T07:00:00-05:00"
        assert queries._health(body, False, False) == "failing"
        body["last_apply"]["at"] = "2026-11-27T07:30:00-05:00"
        assert queries._health(body, False, False) == "ok"

    def test_changes_last_until_an_apply_makes_them(self):
        def plan(at, changes, status="succeeded"):
            return record(
                "d",
                f"P{at:%H%M}",
                at,
                [result("net", [phase("plan", status, at)], changes=changes)],
            )

        def apply(at):
            return record(
                "d",
                f"A{at:%H%M}",
                at,
                [result("net", [phase("apply", "succeeded", at)])],
            )

        found = plan(NOW - 2 * HOUR, ChangeSummary(import_=1))
        assert queries._health(self.status(found), False, False) == "changes"
        assert queries._health(self.status(found), True, False) == "changes"
        applied = self.status(found, apply(NOW - HOUR))
        assert queries._health(applied, False, False) == "ok"
        # a saved plan still pending has changes whatever the snapshot says
        assert queries._health(applied, False, True) == "changes"
        clean = plan(NOW - HOUR, ChangeSummary())
        assert queries._health(self.status(found, clean), False, False) == "ok"
        # changes no plan could count leave the health alone
        unknown = plan(NOW - HOUR, None)
        assert queries._health(self.status(unknown), False, False) == "ok"
        # an older worker's drift check, with nothing newer to say otherwise
        old = {"drift": {"run_id": "r", "at": "2026-11-27T10:00:00Z"}}
        assert queries._health(old, False, False) == "ok"

    def test_locked_is_the_last_exception(self):
        assert queries._health({}, True, False) == "locked"
        # no status snapshot at all: the worker has never reported on it
        assert queries._health({}, False, False) == "unreported"
        assert queries._health({"definition": "net"}, False, False) == "ok"

    def test_a_discarded_plan_is_no_longer_pending(self, client, sessions):
        with sessions() as session:
            row = session.get(db.Plan, ("prod", "P1"))
            row.status = "discarded"
            session.commit()
        net = client.get("/api/v1/definitions/net").json()
        beta = [d for d in net["deployments"] if d["health"]["deployment"] == "beta-us"]
        # its changes are still unapplied
        assert beta[0]["health"]["health"] == "changes"
        assert beta[0]["health"]["pending_plan"] is None

    def test_an_expired_plan_is_no_longer_pending(self, client):
        client.app.state.clock = lambda: NOW + 30 * HOUR
        plans = {p["plan_id"]: p for p in client.get("/api/v1/plans").json()}
        assert plans["P1"]["expired"] is True and plans["P3"]["expired"] is False
        fleet = client.get("/api/v1/fleet").json()
        (beta,) = [r for r in fleet["exceptions"] if r["deployment"] == "beta-us"]
        # the plan's changes are still unapplied
        assert beta["health"] == "changes" and beta["pending_plan"] is None
        net = client.get("/api/v1/definitions/net").json()
        assert all(d["pending_plan"] is None for d in net["deployments"])


def test_a_live_lock_stays_live_between_reconciles(client):
    client.app.state.clock = lambda: NOW + 5 * MINUTE
    (lock,) = client.get("/api/v1/locks?state=live").json()
    assert lock["definition"] == "vpc"
    assert lock["observed_seconds_ago"] == 300.0
    assert lock["age_seconds"] == 900.0


def test_timeline_skips_other_definitions_and_untimed_phases(sessions):
    untimed = PhaseResult(action="plan", status="skipped")
    run = record(
        "sandbox",
        "R4",
        NOW,
        [
            result("dns", [phase("apply", "succeeded", NOW)]),
            result("net", [untimed, phase("apply", "succeeded", NOW)]),
        ],
    )
    with sessions() as session:
        Reconciler([], None)._project(
            session, "dev", "sandbox", "run", run.model_dump_json(by_alias=True)
        )
        session.commit()
        entries = queries.timeline(session, Scope(["dev"]), "net")
    mine = [(e.run_id, e.action) for e in entries if e.run_id == "run-R4"]
    assert mine == [("run-R4", "apply")]


def _definition_rows(page: str) -> dict:
    """A definition page's rows by store/deployment, in page order."""
    rows = {}
    for row in page.split('<section class="def-row"')[1:]:
        name = row.split('class="dep-title"', 1)[1].split(">", 1)[1].split(" <", 1)[0]
        store = row.split('<span class="sr-only">in store ', 1)[1].split("<", 1)[0]
        rows[f"{store}/{name}"] = row
    return rows


class TestScreens:
    @pytest.mark.parametrize(
        "path, expected",
        [
            ("/", "failing"),
            ("/", "(beta)"),
            ("/definitions/net", "run-R1"),
            ("/plans", "P1"),
            ("/plans?status=pending", "P2"),
            ("/locks", "person@laptop"),
            ("/locks?state=", "runner@pod-2"),
            ("/runs", "run-R1"),
        ],
    )
    def test_every_page_renders(self, client, path, expected):
        response = client.get(path)
        assert response.status_code == 200
        assert expected in response.text
        assert response.text.startswith("<!doctype html>")
        assert "option selected>prod" not in response.text

    def test_the_scope_follows_navigation(self, client):
        page = client.get("/runs?store=prod&deployment=alpha").text
        assert 'hx-get="/runs"' in page
        assert 'href="/plans?store=prod&amp;deployment=alpha"' in page
        assert "/definitions/net?store=prod" not in page  # runs link records
        fleet = client.get("/?store=prod").text
        assert 'href="/definitions/net?store=prod"' in fleet
        assert 'href="/locks"' in client.get("/").text

    def test_partials_vary_and_history_restores_get_the_page(self, client):
        partial = client.get("/", headers={"HX-Request": "true"})
        # the screen reads the session for notices, so it varies on the cookie too
        vary = [v.strip() for v in partial.headers["Vary"].split(",")]
        assert "HX-Request" in vary and "Cookie" in vary
        restore = client.get(
            "/",
            headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
        )
        assert restore.text.startswith("<!doctype html>")

    def test_htmx_is_pinned_with_integrity(self, client):
        assert 'integrity="sha384-' in client.get("/").text

    def test_htmx_swaps_the_page_without_the_document(self, client):
        response = client.get("/?store=prod", headers={"HX-Request": "true"})
        assert response.status_code == 200
        assert "<html" not in response.text and "<body" not in response.text
        content = response.text.split("<main>")[1]
        assert "sandbox" not in content
        # the header comes too, so its links and pickers follow the new scope
        assert '<a href="/plans?store=prod">Plans</a>' in response.text
        assert "<option selected>prod</option>" in response.text

    def test_picker_shows_the_scope(self, client):
        response = client.get("/?store=prod&deployment=alpha")
        assert "<option selected>prod</option>" in response.text
        assert "<option selected>alpha</option>" in response.text
        # the browser never restores the pickers; they show the URL's scope
        assert '<form class="picker" autocomplete="off"' in response.text
        assert 'hx-target="#page"' in response.text
        assert '<div id="page">' in response.text

    def test_picker_shows_a_scope_it_does_not_list(self, client):
        page = client.get("/?store=gone&deployment=gone-too").text
        assert "<option selected>gone</option>" in page
        assert "<option selected>gone-too</option>" in page

    def test_fleet_health_tiles_filter_the_list(self, client):
        page = client.get("/?health=locked").text
        assert 'href="/" aria-current="true"' in page
        assert "/definitions/vpc" in page and "/definitions/dns" not in page
        assert "Clear filter" in page
        everything = client.get("/?health=nope").text
        assert "/definitions/dns" in everything and "Clear filter" not in everything

    def test_changes_cards_say_where_the_changes_were_found(self, client):
        page = client.get("/?health=changes").text
        dns = page[page.index("/definitions/dns") :]
        dns = dns[: dns.index("</article>")]
        assert "<dt>Last plan</dt>" in dns and "Pending plan" not in dns
        net = page[page.index("/definitions/net") :]
        assert "<dt>Pending plan</dt>" in net[: net.index("</article>")]

    def test_fleet_lists_ok_definitions_only_when_asked(self, client):
        default = client.get("/").text
        assert 'href="/?health=ok"' in default
        assert "1 ok definition</strong>" in default
        assert "Show ok definitions" not in client.get("/?health=ok").text

    def test_fleet_search_keeps_the_scope_and_filter(self, client):
        page = client.get("/?store=prod&health=failing&q=NE").text
        assert '<input type="hidden" name="store" value="prod">' in page
        assert '<input type="hidden" name="health" value="failing">' in page
        assert "matching “NE”" in page and "/definitions/net" in page
        assert "Nothing matches this filter." in client.get("/?q=zzz").text

    def test_a_scope_change_keeps_the_screen_filters(self, client):
        page = client.get("/?health=failing&q=net&page=2").text
        assert '<input type="hidden" name="health" value="failing">' in page
        assert '<input type="hidden" name="q" value="net">' in page
        assert '<input type="hidden" name="page"' not in page

    def test_search_is_escaped(self, client):
        page = client.get('/?q="><script>x</script>').text
        assert "<script>x</script>" not in page
        assert "&#34;&gt;&lt;script&gt;" in page

    def test_definition_page_shows_the_pending_plan_and_runs(self, client):
        page = client.get("/definitions/net").text
        assert "1 pending plan<" in page
        assert 'href="/plans/prod/P1"' in page
        assert "P2" not in page
        assert 'aria-label="Run ' in page
        # one row per deployment, in group then store order, each with its
        # own activity
        rows = _definition_rows(page)
        assert list(rows) == ["dev/sandbox", "prod/alpha", "prod/beta-us"]
        for row in rows.values():
            assert '<h3 class="card-sub">Activity</h3>' in row
            assert ">Modules<" not in row
        assert "run-R1" in rows["prod/alpha"] and "run-R1" not in rows["dev/sandbox"]

    def test_same_named_deployments_get_their_own_rows(self, client, sessions):
        with sessions() as session:
            session.add(
                db.Deployment(
                    store="dev",
                    name="alpha",
                    prefix="tf/alpha",
                    discovered_from="template",
                    first_seen=NOW,
                    last_seen=NOW,
                )
            )
            session.flush()
            session.add(
                db.Definition(
                    store="dev", deployment="alpha", name="net", last_seen=NOW
                )
            )
            session.commit()
        rows = _definition_rows(client.get("/definitions/net").text)
        assert "dev/alpha" in rows and "prod/alpha" in rows
        assert "run-R1" in rows["prod/alpha"] and "run-R1" not in rows["dev/alpha"]
        order = [
            d["health"]["store"]
            for d in client.get("/api/v1/definitions/net").json()["deployments"]
            if d["health"]["deployment"] == "alpha"
        ]
        assert order == ["dev", "prod"]

    def test_fleet_pages_long_lists(self, client, monkeypatch):
        monkeypatch.setattr(web, "FLEET_PAGE_SIZE", 2)
        first = client.get("/").text
        assert "Showing 1–2 of 5" in first
        assert 'href="/?page=2"' in first
        assert "page=0" not in first
        assert '<span class="btn" aria-disabled="true">Previous</span>' in first
        last = client.get("/?page=99").text
        assert "Showing 5–5 of 5" in last and 'href="/?page=2"' in last
        assert '<span class="btn" aria-disabled="true">Next</span>' in last

    def test_fleet_lists_deployments_that_scope_it(self, client):
        page = client.get("/").text
        assert 'id="deployments"' in page
        assert 'href="/?store=prod&amp;deployment=alpha"' in page
        # one group, so no group header
        assert '<details class="group"' not in page
        assert 'deployment=beta-us"' in page
        failing = client.get("/?health=failing").text
        assert 'deployment=alpha"' in failing and 'deployment=beta-us"' not in failing
        assert 'deployment=alpha"' not in client.get("/?q=beta").text
        # a definition name finds the deployment that holds it
        by_definition = client.get("/?q=vpc").text
        assert 'deployment=alpha"' in by_definition
        assert 'deployment=beta-us"' not in by_definition
        assert 'aria-label=""' not in page
        nothing = client.get("/?q=zzz").text
        assert "No deployments match this filter." in nothing
        # a selected deployment keeps its siblings listed
        scoped = client.get("/?store=prod&deployment=alpha").text
        assert 'deployment=alpha" aria-current="true"' in scoped
        assert 'deployment=beta-us"' in scoped

    def test_retired_screens_are_gone(self, client):
        for path in ("/deployments", "/tracking/local-modules"):
            assert client.get(path).status_code == 404, path
        assert client.get("/api/v1/tracking/local-modules").status_code == 404
        nav = client.get("/").text
        assert 'href="/deployments' not in nav and "Local modules" not in nav

    def test_empty_projection(self, engine):
        settings = ConsoleSettings(reconcile_interval=0)
        app = create_app(settings)
        app.state.sessions = db.session_factory(engine)
        with app.state.sessions() as session:
            for table in reversed(db.Base.metadata.sorted_tables):
                session.execute(table.delete())
            session.commit()
        client = TestClient(app)
        page = client.get("/").text
        assert "Every definition is ok." not in page
        assert "No definitions yet.</p>" in page
        # nothing to read, so every screen says why, and nothing suggests a
        # reconcile that has no stores to read
        assert "No stores are configured" in page
        assert "tfworker-console reconcile" not in page
        for path in ("/plans", "/locks", "/runs"):
            assert "No stores are configured" in client.get(path).text, path
        assert 'id="deployments"' not in page
        assert "No definitions match this filter." in client.get("/?store=nope").text
        # an htmx swap replaces the page, banner included
        partial = client.get("/", headers={"HX-Request": "true"}).text
        assert "No stores are configured" in partial

    def test_empty_with_stores(self, engine, tmp_path):
        stores = tmp_path / "stores.yaml"
        stores.write_text(
            "stores:\n  - {name: s, region: r, bucket: b, prefix: '{deployment}'}\n"
        )
        app = create_app(
            ConsoleSettings(
                database_url=engine.url.render_as_string(hide_password=False),
                stores_file=str(stores),
                reconcile_interval=0,
            )
        )
        app.state.sessions = db.session_factory(engine)
        with app.state.sessions() as session:
            for table in reversed(db.Base.metadata.sorted_tables):
                session.execute(table.delete())
            session.commit()
        page = TestClient(app).get("/").text
        assert "No stores are configured" not in page
        assert "run <code>tfworker-console reconcile</code>" in page

    def test_a_stores_file_listing_none(self, tmp_path, caplog):
        stores = tmp_path / "stores.yaml"
        stores.write_text("stores: []\n")
        app = create_app(ConsoleSettings(stores_file=str(stores), reconcile_interval=0))
        assert app.state.no_stores == (
            f"TFWORKER_CONSOLE_STORES_FILE ({stores}) lists no stores, so the "
            "console has nothing to read"
        )
        assert "lists no stores" in caplog.text

    def test_no_banner_with_stores(self, engine, sessions, tmp_path, caplog):
        stores = tmp_path / "stores.yaml"
        stores.write_text(
            "stores:\n  - {name: s, region: r, bucket: b, prefix: '{deployment}'}\n"
        )
        app = create_app(
            ConsoleSettings(
                database_url=engine.url.render_as_string(hide_password=False),
                stores_file=str(stores),
                reconcile_interval=0,
            )
        )
        app.state.sessions = sessions
        page = TestClient(app).get("/").text
        assert "No stores are configured" not in page
        assert "nothing to read" not in caplog.text

    def test_no_stores_warning(self, caplog):
        create_app(ConsoleSettings(reconcile_interval=0))
        assert "No stores are configured" in caplog.text
        assert "TFWORKER_CONSOLE_DATABASE_URL is not set" in caplog.text

    def test_stores_without_a_database_are_not_missing(self, tmp_path, caplog):
        stores = tmp_path / "stores.yaml"
        stores.write_text("stores:\n  - {name: s, region: r, bucket: b}\n")
        app = create_app(ConsoleSettings(stores_file=str(stores), reconcile_interval=0))
        assert app.state.no_stores is None
        assert "nothing to read" not in caplog.text
        assert "TFWORKER_CONSOLE_DATABASE_URL is not set" in caplog.text


class TestWithoutADatabase:
    def test_reads_are_unavailable(self):
        client = TestClient(create_app(ConsoleSettings()))
        assert client.get("/api/v1/fleet").status_code == 503
        assert client.get("/").status_code == 503
        assert client.post("/api/v1/reconcile").status_code == 503


class TestReconcileEndpoint:
    def test_all_and_one(self, client, mocker):
        reconciler = client.app.state.reconciler
        mocker.patch.object(
            reconciler,
            "reconcile_all",
            return_value=[StoreSummary(store="prod", fetched=2)],
        )
        reconciler.stores = {"prod": object()}
        mocker.patch.object(
            reconciler, "reconcile", return_value=StoreSummary(store="prod", locks=1)
        )
        everything = client.post("/api/v1/reconcile").json()
        assert everything[0]["store"] == "prod" and everything[0]["fetched"] == 2
        one = client.post("/api/v1/reconcile?store=prod").json()
        assert one == [
            {
                "store": "prod",
                "deployments": 0,
                "fetched": 0,
                "discarded": 0,
                "skipped": 0,
                "removed": 0,
                "locks": 1,
                "errors": [],
                "database_errors": 0,
            }
        ]
        reconciler.reconcile.assert_called_once_with("prod")
        assert client.post("/api/v1/reconcile?store=nope").status_code == 404

    def test_reads_are_not_writes(self, client):
        assert client.get("/api/v1/reconcile").status_code == 405


def test_utc_datetime_type():
    from sqlalchemy.dialects import postgresql, sqlite

    from tfworker_console.sqltypes import Timestamp

    column = Timestamp()
    pg, lite = postgresql.dialect(), sqlite.dialect()
    eastern = datetime(2026, 11, 27, 7, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert column.process_bind_param(None, pg) is None
    assert column.process_result_value(None, pg) is None
    assert column.process_bind_param(eastern, pg) == NOW
    assert column.process_bind_param(eastern, lite) == NOW.replace(tzinfo=None)
    assert column.process_bind_param(NOW.replace(tzinfo=None), pg) == NOW
    assert column.process_result_value(eastern, pg).tzinfo == timezone.utc
    assert column.process_result_value(NOW.replace(tzinfo=None), lite) == NOW


class TestUnreported:
    def test_counted_but_not_listed(self, client, sessions):
        # a state file the worker never reported on, such as an orphan
        with sessions() as session:
            session.add(
                db.Definition(
                    store="prod",
                    deployment="alpha",
                    name="legacy_queue",
                    state_key="alpha/legacy_queue/terraform.tfstate",
                    last_seen=NOW,
                )
            )
            session.commit()
        body = client.get("/api/v1/fleet").json()
        assert body["counts"]["unreported"] == 1
        assert "legacy_queue" not in {r["definition"] for r in body["exceptions"]}
        page = client.get("/").text
        assert "1 definition has a state file but no status from the worker" in page
        assert "<td>legacy_queue</td>" not in page
        assert "/definitions/legacy_queue" not in page
        assert 'href="/?unreported=true"' in page
        assert "/definitions/legacy_queue" in client.get("/?health=unreported").text
        listed = client.get("/?unreported=true").text
        assert "/definitions/legacy_queue" in listed
        deployments = client.get("/api/v1/deployments").json()
        alpha = next(d for d in deployments if d["deployment"] == "alpha")
        assert alpha["counts"]["unreported"] == 1

    def test_listed_when_asked_for(self, client, sessions):
        with sessions() as session:
            session.add(
                db.Definition(
                    store="prod",
                    deployment="alpha",
                    name="legacy_queue",
                    state_key="alpha/legacy_queue/terraform.tfstate",
                    last_seen=NOW,
                )
            )
            session.commit()
        body = client.get("/api/v1/fleet?unreported=true").json()
        (row,) = [r for r in body["exceptions"] if r["definition"] == "legacy_queue"]
        assert row["health"] == "unreported"
        # after the definitions that need attention
        assert body["exceptions"][-1] == row
        assert 'href="/?unreported=true">List them</a>' in client.get("/").text
        page = client.get("/?store=prod&unreported=true").text
        assert "legacy_queue" in page
        assert '<a class="btn" href="/?store=prod">Hide them</a>' in page
        # dropping the store filter keeps the listing
        assert 'href="/?unreported=true" aria-label="Remove the store filter' in page

    def test_without_a_state_file_it_is_not_unreported(self, client, sessions):
        # known only from a run record, or its state file is gone
        with sessions() as session:
            session.add(
                db.Definition(
                    store="prod",
                    deployment="alpha",
                    name="gone",
                    state_key=None,
                    last_seen=NOW,
                )
            )
            session.commit()
        assert client.get("/api/v1/fleet").json()["counts"]["unreported"] == 0


class TestFilters:
    def test_active_filters_are_shown_with_links_to_drop_them(self, client):
        page = client.get("/plans?store=prod&deployment=alpha").text
        assert 'aria-label="Active filters"' in page
        assert "store: prod" in page and "deployment: alpha" in page
        # each × keeps the other filters
        assert (
            'href="/plans?deployment=alpha" aria-label="Remove the store filter prod"'
            in page
        )
        assert (
            'href="/plans?store=prod" aria-label="Remove the deployment filter alpha"'
            in page
        )
        assert '<a class="btn btn-scope" href="/plans">Clear filters</a>' in page

    def test_the_links_keep_the_screens_other_parameters(self, client):
        page = client.get("/plans?status=pending&store=prod&store=dev").text
        assert (
            'href="/plans?store=dev&amp;status=pending" '
            'aria-label="Remove the store filter prod"' in page
        )
        assert (
            '<a class="btn btn-scope" href="/plans?status=pending">Clear filters</a>'
            in page
        )

    def test_no_bar_without_filters(self, client):
        assert 'aria-label="Active filters"' not in client.get("/").text
        # the pickers' empty values mean every one, so no filter is shown
        page = client.get("/?group=&store=&deployment=").text
        assert 'aria-label="Active filters"' not in page

    def test_the_bar_comes_with_a_picker_change(self, client):
        partial = client.get("/?store=prod", headers={"HX-Request": "true"}).text
        assert "store: prod" in partial


class TestDefinitionPattern:
    def test_fleet_narrows_to_matching_definitions(self, client):
        body = client.get("/api/v1/fleet?definitions=^(dns|vpc)$").json()
        assert health_of(body["exceptions"]) == [
            ("alpha", "dns", "changes"),
            ("alpha", "vpc", "locked"),
        ]
        assert body["counts"]["ok"] == 1 and sum(body["counts"].values()) == 3
        # a search, not a full match
        body = client.get("/api/v1/fleet?definitions=ne").json()
        assert {r["definition"] for r in body["exceptions"]} == {"net"}

    def test_every_list_narrows(self, client):
        plans = client.get("/api/v1/plans?definitions=^net$").json()
        assert {p["definition"] for p in plans} == {"net"}
        locks = client.get("/api/v1/locks?definitions=vpc").json()
        assert [lock["definition"] for lock in locks] == ["vpc"]
        runs = client.get("/api/v1/runs?definitions=^dns$&store=prod").json()
        assert [r["record_id"] for r in runs] == ["R5", "R2", "R6"]
        deployments = client.get("/api/v1/deployments?definitions=vpc").json()
        assert [d["deployment"] for d in deployments] == ["alpha"]
        assert client.get("/api/v1/plans?definitions=nomatch").json() == []

    def test_a_bad_pattern_matches_nothing_and_says_why(self, client):
        response = client.get("/api/v1/fleet?definitions=(")
        assert response.status_code == 422
        assert "missing )" in response.json()["detail"]
        page = client.get("/?definitions=(").text
        assert 'class="chip chip-bad"' in page
        assert '<span id="definitions-error" role="alert">invalid: missing ): (' in page
        assert 'aria-invalid="true"' in page
        assert "Every reported definition is ok." not in page

    def test_backtracking_patterns_stay_fast(self, client):
        started = time.monotonic()
        body = client.get("/api/v1/fleet?definitions=(\\w+)+!").json()
        assert time.monotonic() - started < 2
        assert sum(body["counts"].values()) == 0

    def test_runs_take_both_definition_filters(self, client):
        runs = client.get("/api/v1/runs?definitions=^dns$&definition=dns&store=prod")
        assert [r["record_id"] for r in runs.json()] == ["R5", "R2", "R6"]
        assert client.get("/api/v1/runs?definitions=vpc&definition=dns").json() == []

    def test_groups_narrow(self, client):
        (unassigned,) = client.get("/api/v1/groups?definitions=^vpc$").json()
        assert sum(unassigned["counts"].values()) == 1
        long = "a" * 201
        assert client.get(f"/api/v1/fleet?definitions={long}").status_code == 422

    def test_screens_show_and_carry_the_pattern(self, client):
        page = client.get("/?definitions=^n").text
        assert "definitions: <code>/^n/</code>" in page
        assert 'href="/plans?definitions=%5En"' in page
        assert 'value="^n"' in page
        assert '<a class="btn btn-scope" href="/">Clear filters</a>' in page
        assert 'href="/?definitions=%5En&amp;health=failing"' in page
