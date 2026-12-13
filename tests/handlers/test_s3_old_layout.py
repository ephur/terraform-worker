"""The S3 handler reading plans saved in the layout before live/history."""

from datetime import datetime, timezone
from pathlib import Path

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
from tfworker.report import new_ulid
from tfworker.util.plan_manifest import new_manifest

env = base.env

OLD_POINTER = f"{OLD_KEY}.manifest.json"
OLD_LOG = "prefix/run-a/net/terraform.log"


def save_old_plan(s3, tmp_path, content="old", plan_id=None, status="pending") -> str:
    """Save a plan as a 2.x worker did; returns its record key."""
    path = make_plan(tmp_path / "old.tfplan", content=content)
    manifest = new_manifest(
        run_id="run-a",
        deployment="dep",
        definition="net",
        planfile=path,
        plan_key=OLD_KEY,
        storage="backend",
        now=datetime.now(timezone.utc),
        ttl_seconds=3600,
        plan_id=plan_id,
    )
    if status != "pending":
        manifest = manifest.moved(status, at=datetime.now(timezone.utc))
    key = f"prefix/_tfworker/plans/net/{manifest.plan_id}.json"
    put = dict(Bucket=BUCKET)
    s3.put_object(Key=key, Body=manifest.model_dump_json(by_alias=True), **put)
    s3.put_object(Key=OLD_POINTER, Body=key.encode(), **put)
    s3.upload_file(str(path), BUCKET, OLD_KEY)
    s3.put_object(Key=OLD_LOG, Body=b"log", **put)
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
        assert keys(s3, OLD_POINTER) == [OLD_POINTER]
        assert keys(s3, OLD_KEY) == [OLD_POINTER]
