from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from test_reconcile import NOW, aws, bucket, engine, put, seed, sessions  # noqa: F401
from tfworker.report.plan_json import encode, plan_json_key

from tfworker_console import db
from tfworker_console.groups import Group, Groups, GroupsFile, Rule
from tfworker_console.reconcile import Reconciler, classify
from tfworker_console.stores import FullPlans, StoreConfig, StoresFile

PREFIX = "terraform/state/alpha"
PLAN = {"format_version": "1.2", "resource_changes": [], "output_changes": {}}


def store(full_plans=True, **options):
    stores = StoresFile.model_validate(
        {
            "stores": [
                {
                    "name": "prod",
                    "region": "us-east-1",
                    "bucket": "prod-state",
                    "full_plans": full_plans,
                }
            ],
            "full_plans": options,
        }
    )
    return stores.stores[0]


def groups(full_plans):
    return Groups(
        GroupsFile(
            groups=[Group(name="Prod", full_plans=full_plans)],
            rules=[Rule(match="alpha", group="Prod")],
        )
    )


@pytest.fixture
def s3(aws):  # noqa: F811
    client = bucket("prod-state")
    seed(client, "prod-state", PREFIX, "alpha")
    return client


def put_json(s3, plan_id="P1", body=None, definition="net"):
    key = plan_json_key(PREFIX, definition, plan_id)
    s3.put_object(Bucket="prod-state", Key=key, Body=body or encode(PLAN))
    return key


def kept(sessions):  # noqa: F811
    with sessions() as session:
        return {
            row.plan_id: (row.deployment, row.definition, row.size, row.body)
            for row in session.scalars(select(db.PlanJson))
        }


def reconcile(sessions, config, now=NOW, groups=None):  # noqa: F811
    return Reconciler([config], sessions, now=lambda: now, groups=groups).reconcile(
        "prod"
    )


class TestConfig:
    def test_defaults(self):
        config = store(full_plans=False)
        assert config.full_plans is False
        assert config.plan_json == FullPlans(max_size=5 * 1024**2, keep=None)

    @pytest.mark.parametrize(
        "value, size",
        [
            (100, 100),
            ("100", 100),
            ("2KiB", 2048),
            ("5 MiB", 5 * 1024**2),
            ("1GiB", 1024**3),
            ("7B", 7),
        ],
    )
    def test_sizes(self, value, size):
        assert FullPlans(max_size=value).max_size == size

    @pytest.mark.parametrize("value", ["0", "5MB", "-1", "big", 0])
    def test_bad_sizes(self, value):
        with pytest.raises(ValidationError):
            FullPlans(max_size=value)

    def test_keep(self):
        assert FullPlans(keep="2d").keep == 2 * 86400
        assert FullPlans(keep=None).keep is None
        with pytest.raises(ValidationError, match="keep must be longer than zero"):
            FullPlans(keep=0)

    def test_a_store_alone_has_the_defaults(self):
        config = StoreConfig(name="x", region="us-east-1", bucket="b")
        assert config.plan_json.max_size == 5 * 1024**2

    @pytest.mark.parametrize(
        "group, store_choice, shown",
        [
            (None, True, True),
            (None, False, False),
            (False, True, False),
            (True, False, True),
        ],
    )
    def test_the_group_wins_when_set(self, group, store_choice, shown):
        assert groups(group).full_plans(store(store_choice), "alpha") is shown

    def test_unassigned_uses_the_store(self):
        assert groups(False).full_plans(store(True), "other") is True


def test_classify_finds_plan_json():
    listing = classify(
        PREFIX,
        [
            (f"{PREFIX}/_tfworker/plan-json/net/P1.json.gz", "e"),
            (f"{PREFIX}/_tfworker/plan-json/net/P1.json", "e"),
            (f"{PREFIX}/_tfworker/plan-json/P2.json.gz", "e"),
            (f"{PREFIX}/_tfworker/plan-json/a/b/P3.json.gz", "e"),
            (f"{PREFIX}/_tfworker/plan-json/net/.json.gz", "e"),
        ],
    )
    assert listing.plan_json == {
        "P1": ("net", f"{PREFIX}/_tfworker/plan-json/net/P1.json.gz")
    }
    assert listing.reports == {}


class TestReconcile:
    def test_keeps_plan_json_once(self, s3, sessions, mocker):  # noqa: F811
        put_json(s3)
        summary = reconcile(sessions, store())
        assert summary.errors == []
        assert summary.fetched == 4
        size = len(encode(PLAN))
        assert kept(sessions) == {"P1": ("alpha", "net", size, encode(PLAN))}
        assert reconcile(sessions, store()).fetched == 0

    def test_not_opted_in(self, s3, sessions):  # noqa: F811
        put_json(s3)
        assert reconcile(sessions, store(full_plans=False)).errors == []
        assert kept(sessions) == {}
        reconcile(sessions, store(full_plans=True), groups=groups(False))
        assert kept(sessions) == {}

    def test_too_large_keeps_only_the_size(self, s3, sessions):  # noqa: F811
        put_json(s3, body=b"x" * 100)
        reconcile(sessions, store(max_size=99))
        assert kept(sessions) == {"P1": ("alpha", "net", 100, None)}

    def test_unreadable_json_is_an_error_and_retried(self, s3, sessions):  # noqa: F811
        key = put_json(s3, body=b"not gzip")
        summary = reconcile(sessions, store())
        assert summary.errors == [f"{key}: BadGzipFile"]
        assert kept(sessions) == {}
        put_json(s3)
        assert reconcile(sessions, store()).errors == []
        assert set(kept(sessions)) == {"P1"}

    def test_deleted_after_listing(self, s3, sessions, mocker):  # noqa: F811
        from tfworker_console import reconcile as module

        real = module.list_keys
        gone = (plan_json_key(PREFIX, "net", "GONE"), "etag")
        mocker.patch.object(
            module, "list_keys", side_effect=lambda *a: [*real(*a), gone]
        )
        assert reconcile(sessions, store()).errors == []
        assert kept(sessions) == {}

    def test_outlives_the_worker_copy_and_a_rebuild(self, s3, sessions):  # noqa: F811
        key = put_json(s3)
        reconcile(sessions, store())
        s3.delete_object(Bucket="prod-state", Key=key)
        s3.delete_object(
            Bucket="prod-state", Key=f"{PREFIX}/_tfworker/plans/net/P1.json"
        )
        reconcile(sessions, store())
        Reconciler([store()], sessions, now=lambda: NOW).rebuild()
        assert set(kept(sessions)) == {"P1"}

    def test_keep_prunes_by_when_the_worker_wrote_it(self, s3, sessions):  # noqa: F811
        put_json(s3, "P1")
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        reconcile(sessions, store(keep="2d"), now=now)
        assert set(kept(sessions)) == {"P1"}
        later = now + timedelta(days=2)
        reconcile(sessions, store(keep="2d"), now=later)
        assert kept(sessions) == {}
        assert reconcile(sessions, store(keep="2d"), now=later).fetched == 0
        assert kept(sessions) == {}
        reconcile(sessions, store(), now=later)
        assert set(kept(sessions)) == {"P1"}
