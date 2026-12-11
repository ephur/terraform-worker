import gzip
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, undefer
from test_full_plans_config import groups, store
from test_reconcile import NOW, aws, bucket, engine, put, seed, sessions  # noqa: F401
from tfworker.report.plan_json import encode, plan_json_key

from tfworker_console import db
from tfworker_console import reconcile as module
from tfworker_console.reconcile import Reconciler, _PlanJsonObject, classify

PREFIX = "terraform/state/alpha"
PLAN = {"format_version": "1.2", "resource_changes": [], "output_changes": {}}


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
            for row in session.scalars(
                select(db.PlanJson).options(undefer(db.PlanJson.body))
            )
        }


def reconcile(sessions, config, now=NOW, groups=None):  # noqa: F811
    return Reconciler([config], sessions, now=lambda: now, groups=groups).reconcile(
        "prod"
    )


def test_classify_finds_plan_json():
    listing = classify(
        PREFIX,
        [
            (f"{PREFIX}/_tfworker/plan-json/net/P1.json.gz", "e", 5, NOW),
            (f"{PREFIX}/_tfworker/plan-json/net/P4.json.gz", "e"),
            (f"{PREFIX}/_tfworker/plan-json/net/P1.json", "e"),
            (f"{PREFIX}/_tfworker/plan-json/P2.json.gz", "e"),
            (f"{PREFIX}/_tfworker/plan-json/a/b/P3.json.gz", "e"),
            (f"{PREFIX}/_tfworker/plan-json/net/.json.gz", "e"),
        ],
    )
    assert listing.plan_json == {
        "P1": _PlanJsonObject(
            "net", f"{PREFIX}/_tfworker/plan-json/net/P1.json.gz", 5, NOW
        ),
        "P4": _PlanJsonObject("net", f"{PREFIX}/_tfworker/plan-json/net/P4.json.gz"),
    }
    assert listing.reports == {}


class TestReconcile:
    def test_keeps_plan_json_once(self, s3, sessions):  # noqa: F811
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

    def test_too_large_keeps_only_the_size(self, s3, sessions, mocker):  # noqa: F811
        body = gzip.compress(os.urandom(200))
        put_json(s3, body=body)
        read = mocker.spy(Reconciler, "_read_plan_json")
        reconcile(sessions, store(max_size=99))
        assert kept(sessions) == {"P1": ("alpha", "net", len(body), None)}
        assert reconcile(sessions, store(max_size=99)).fetched == 0
        assert read.call_count == 1
        reconcile(sessions, store())
        assert kept(sessions) == {"P1": ("alpha", "net", len(body), body)}

    def test_too_large_found_on_read(self, s3, sessions, mocker):  # noqa: F811
        body = gzip.compress(os.urandom(200))
        put_json(s3, body=body)
        real = module.list_keys
        mocker.patch.object(
            module,
            "list_keys",
            side_effect=lambda *a: [entry[:2] for entry in real(*a)],
        )
        reconcile(sessions, store(max_size=99))
        assert kept(sessions) == {"P1": ("alpha", "net", len(body), None)}

    def test_too_large_unpacked(self, s3, sessions):  # noqa: F811
        body = gzip.compress(b" " * 5 * 1024**2)
        put_json(s3, body=body)
        reconcile(sessions, store(max_size="1MiB", max_json_size="1MiB"))
        assert kept(sessions) == {"P1": ("alpha", "net", len(body), None)}
        with sessions() as session:
            assert session.get(db.PlanJson, ("prod", "P1")).unpacked > 1024**2
        assert (
            reconcile(sessions, store(max_size="1MiB", max_json_size="1MiB")).fetched
            == 0
        )
        reconcile(sessions, store())
        assert kept(sessions) == {"P1": ("alpha", "net", len(body), body)}
        with sessions() as session:
            assert session.get(db.PlanJson, ("prod", "P1")).unpacked == 5 * 1024**2

    def test_large_bodies_round_trip(self, s3, sessions):  # noqa: F811
        body = encode({**PLAN, "big": os.urandom(100 * 1024).hex()})
        assert len(body) > 64 * 1024
        put_json(s3, body=body)
        assert reconcile(sessions, store()).errors == []
        assert kept(sessions)["P1"][3] == body

    def test_fetch_limit_newest_first(self, s3, sessions, mocker):  # noqa: F811
        for plan_id in ("P1", "P2", "P3"):
            put_json(s3, plan_id)
        real = module.list_keys
        aged = {"P1": NOW - timedelta(days=3), "P2": NOW, "P3": NOW - timedelta(days=1)}

        def listed(*args):
            for key, etag, size, written in real(*args):
                plan_id = key.rsplit("/", 1)[1].split(".")[0]
                yield key, etag, size, aged.get(plan_id, written)

        mocker.patch.object(module, "list_keys", side_effect=listed)
        assert reconcile(sessions, store(fetch_limit=2)).errors == []
        assert set(kept(sessions)) == {"P2", "P3"}
        reconcile(sessions, store(fetch_limit=2))
        assert set(kept(sessions)) == {"P1", "P2", "P3"}

    def test_a_database_error_keeps_the_rest(self, s3, sessions, mocker):  # noqa: F811
        key = put_json(s3)
        real = Session.flush

        def flush(session, *args, **kwargs):
            if any(isinstance(row, db.PlanJson) for row in session.new):
                raise OperationalError("INSERT", {}, Exception("packet too large"))
            return real(session, *args, **kwargs)

        mocker.patch.object(Session, "flush", flush)
        summary = reconcile(sessions, store())
        assert summary.errors == [f"{key}: OperationalError"]
        assert summary.database_errors == 1
        mocker.stopall()
        assert kept(sessions) == {}
        with sessions() as session:
            assert session.get(db.Plan, ("prod", "P1")) is not None

    def test_unreadable_json_is_an_error_and_retried(self, s3, sessions):  # noqa: F811
        key = put_json(s3, body=b"not gzip")
        summary = reconcile(sessions, store())
        assert summary.errors == [f"{key}: error"]
        assert kept(sessions) == {}
        put_json(s3)
        assert reconcile(sessions, store()).errors == []
        assert set(kept(sessions)) == {"P1"}

    def test_truncated_json_is_an_error(self, s3, sessions):  # noqa: F811
        key = put_json(s3, body=encode(PLAN)[:-12])
        assert reconcile(sessions, store()).errors == [f"{key}: ValueError"]

    def test_deleted_after_listing(self, s3, sessions, mocker):  # noqa: F811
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

    def test_a_removed_store_keeps_its_plans(self, s3, sessions):  # noqa: F811
        put_json(s3)
        reconcile(sessions, store())
        Reconciler([], sessions, now=lambda: NOW).reconcile_all()
        assert set(kept(sessions)) == {"P1"}
        with sessions() as session:
            assert session.get(db.Store, "prod") is None
