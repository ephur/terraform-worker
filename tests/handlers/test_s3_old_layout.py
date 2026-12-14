"""The S3 handler reading plans saved in the layout before live/history."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.handlers import test_s3_plan_manifest as base
from tests.handlers.test_s3_plan_manifest import (
    BUCKET,
    LIVE,
    OLD_KEY,
    definition,
    handler,
    keys,
    make_plan,
    save_plan,
    store,
)
from tfworker.exceptions import BackendError, PlanRefusedError
from tfworker.report import new_ulid
from tfworker.util.plan_manifest import move, new_manifest

env = base.env

OLD_POINTER = f"{OLD_KEY}.manifest.json"
OLD_LOG = "prefix/run-a/net/terraform.log"


def save_old_plan(
    s3,
    tmp_path,
    content="old",
    plan_id=None,
    status="pending",
    run="run-a/",
    ttl=3600,
    now=None,
) -> str:
    """Save a plan as a 2.x worker did; returns its record key."""
    path = make_plan(tmp_path / "old.tfplan", content=content)
    plan_key = f"prefix/{run}net/terraform.tfplan"
    manifest = new_manifest(
        run_id="run-a",
        deployment="dep",
        definition="net",
        planfile=path,
        plan_key=plan_key,
        storage="backend",
        now=now or datetime.now(timezone.utc),
        ttl_seconds=ttl,
        plan_id=plan_id,
    )
    if status != "pending":
        manifest = manifest.moved(status, at=datetime.now(timezone.utc))
    key = f"prefix/_tfworker/plans/net/{manifest.plan_id}.json"
    put = dict(Bucket=BUCKET)
    s3.put_object(Key=key, Body=manifest.model_dump_json(by_alias=True), **put)
    s3.put_object(Key=f"{plan_key}.manifest.json", Body=key.encode(), **put)
    s3.upload_file(str(path), BUCKET, plan_key)
    s3.put_object(Key=f"prefix/{run}net/terraform.log", Body=b"log", **put)
    if status == "pending":
        index = f"prefix/_tfworker/pending/net/{manifest.plan_id}"
        s3.put_object(Key=index, Body=key.encode(), **put)
    return key


def status(s3, key) -> str:
    return store(s3).read(key)[0].status


def old_objects(s3):
    return keys(s3, "prefix/run-a/") + keys(s3, "prefix/_tfworker/pending/")


def apply(app_state, tmp_path) -> Path:
    h = handler(app_state)
    d = definition(tmp_path / "applier")
    assert h.has_plan(d) is True
    assert h.get_plan(d) is True
    h._pre_apply(definition=d)
    h._post_apply(definition=d)
    return Path(d.plan_file)


class TestOldLayoutPlans:
    def test_an_old_pending_plan_is_applied_in_place(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        apply(app_state, tmp_path)
        assert status(s3, key) == "applied"
        assert old_objects(s3) == []
        assert keys(s3, LIVE) == []

    def test_a_new_plan_supersedes_an_old_pending_plan(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        save_plan(app_state, tmp_path)
        assert status(s3, key) == "superseded"
        assert old_objects(s3) == []

    def test_a_forced_plan_supersedes_an_old_pending_plan(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        app_state.terraform_options.force_plan = True
        handler(app_state)._check_plan("dep", definition(tmp_path / "forced"))
        assert status(s3, key) == "superseded"
        assert old_objects(s3) == []

    def test_the_newer_of_two_pending_plans_is_applied(self, env, tmp_path):
        app_state, s3 = env
        save_plan(app_state, tmp_path, content="live")
        live_key = max(k for k, _ in store(s3).records("net") if "/history/" in k)
        old_key = save_old_plan(s3, tmp_path, content="newer")
        plan = apply(app_state, tmp_path)
        assert status(s3, old_key) == "applied"
        assert status(s3, live_key) == "superseded"
        assert "newer plan" in store(s3).read(live_key)[0].history[-1].reason
        assert plan.exists()

    def test_an_older_old_plan_is_superseded_by_a_live_one(self, env, tmp_path):
        app_state, s3 = env
        save_plan(app_state, tmp_path, content="live")
        old_key = save_old_plan(s3, tmp_path, plan_id=new_ulid(timestamp_ms=1))
        live_key = max(k for k, _ in store(s3).records("net") if "/history/" in k)
        apply(app_state, tmp_path)
        assert status(s3, live_key) == "applied"
        assert status(s3, old_key) == "superseded"
        assert old_objects(s3) == []

    def test_applying_a_live_plan_marks_old_pending_plans_stale(self, env, tmp_path):
        app_state, s3 = env
        app_state.root_options.run_id = "run-b"
        save_plan(app_state, tmp_path)
        old_key = save_old_plan(s3, tmp_path)
        apply(app_state, tmp_path)
        assert status(s3, old_key) == "stale"
        assert keys(s3, "prefix/_tfworker/pending/") == []
        assert keys(s3, OLD_KEY) == []

    def test_a_finished_old_plan_is_not_offered(self, env, tmp_path):
        app_state, s3 = env
        save_old_plan(s3, tmp_path, status="discarded")
        assert handler(app_state).has_plan(definition(tmp_path)) is False

    def test_an_old_slot_naming_a_missing_record_is_empty(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        s3.delete_object(Bucket=BUCKET, Key=key)
        assert handler(app_state).has_plan(definition(tmp_path)) is False

    def test_an_old_slot_naming_another_plan_is_kept_on_retire(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        s3.put_object(Bucket=BUCKET, Key=OLD_POINTER, Body=b"another")
        found = store(s3).read(key)[0]
        store(s3).retire(key, found)
        assert keys(s3, "prefix/run-a/net/") == [
            OLD_LOG,
            OLD_KEY,
            OLD_POINTER,
        ]

    def test_a_plan_without_a_run_id_is_read_from_the_old_slot(self, env, tmp_path):
        app_state, s3 = env
        app_state.root_options.run_id = None
        key = save_old_plan(s3, tmp_path, run="")
        apply(app_state, tmp_path)
        assert status(s3, key) == "applied"
        assert keys(s3, "prefix/net/") == ["prefix/net/terraform.tfstate"]

    def test_a_finished_old_slot_is_cleared(self, env, tmp_path):
        app_state, s3 = env
        save_old_plan(s3, tmp_path, status="discarded")
        handler(app_state).has_plan(definition(tmp_path))
        assert keys(s3, "prefix/run-a/") == []

    def test_an_old_slot_naming_a_missing_record_is_cleared(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        s3.delete_object(Bucket=BUCKET, Key=key)
        handler(app_state).has_plan(definition(tmp_path))
        assert keys(s3, "prefix/run-a/") == []

    def test_an_old_slot_read_error_leaves_the_live_plan(
        self, env, tmp_path, monkeypatch
    ):
        app_state, s3 = env
        save_plan(app_state, tmp_path)
        h = handler(app_state)
        current = h.store.current

        def denied(pointer):
            if pointer == OLD_POINTER:
                raise BackendError("denied")
            return current(pointer)

        monkeypatch.setattr(h.store, "current", denied)
        assert h.has_plan(definition(tmp_path)) is True

    def test_a_live_plan_being_applied_hides_an_old_one(self, env, tmp_path):
        app_state, s3 = env
        save_plan(app_state, tmp_path, content="live")
        live_key = max(k for k, _ in store(s3).records("net") if "/history/" in k)
        move(store(s3), live_key, "applying", datetime.now(timezone.utc))
        old_key = save_old_plan(s3, tmp_path)
        assert handler(app_state).has_plan(definition(tmp_path)) is False
        assert status(s3, old_key) == "pending"

    def test_a_released_old_plan_is_pending_again(self, env, tmp_path):
        app_state, s3 = env
        key = save_old_plan(s3, tmp_path)
        h = handler(app_state)
        d = definition(tmp_path / "applier")
        assert h.get_plan(d) is True
        h._pre_apply(definition=d)
        assert keys(s3, "prefix/_tfworker/pending/") == []
        released = MagicMock(outside_terraform=True)
        h._apply_failed(definition=d, result=released)
        assert status(s3, key) == "pending"
        assert store(s3).keys_for("net") == [key]

    def test_an_expired_old_plan_is_retired(self, env, tmp_path):
        app_state, s3 = env
        then = datetime.now(timezone.utc) - timedelta(hours=2)
        key = save_old_plan(s3, tmp_path, now=then)
        assert handler(app_state).has_plan(definition(tmp_path)) is False
        assert status(s3, key) == "expired"
        assert keys(s3, "prefix/run-a/") == []

    def test_only_one_run_takes_an_old_plan(self, env, tmp_path):
        app_state, s3 = env
        save_old_plan(s3, tmp_path)
        first, second = handler(app_state), handler(app_state)
        d1, d2 = definition(tmp_path / "one"), definition(tmp_path / "two")
        assert first.get_plan(d1) and second.get_plan(d2)
        first._pre_apply(definition=d1)
        with pytest.raises(PlanRefusedError, match="no longer pending"):
            second._pre_apply(definition=d2)


class TestOldLayoutListing:
    def test_records_and_pending_keys_include_the_old_layout(self, env, tmp_path):
        app_state, s3 = env
        save_plan(app_state, tmp_path)
        old_key = save_old_plan(s3, tmp_path)
        s3.put_object(
            Bucket=BUCKET, Key="prefix/_tfworker/plans/net/x/y.json", Body=b""
        )
        records = [k for k, _ in store(s3).records()]
        assert old_key in records
        assert len(records) == 2
        assert [k for k, _ in store(s3).records("net")] == records
        assert old_key in store(s3).keys_for(None)
        assert len(store(s3).keys_for("net")) == 2
