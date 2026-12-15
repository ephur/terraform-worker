"""scripts/migrate_bucket_layout.py against moto."""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import boto3
import botocore.exceptions
import pytest
from moto import mock_aws

from tfworker.report.plans import PlanManifest
from tfworker.report.ulid import new_ulid
from tfworker.util.plan_manifest import S3ManifestStore

SCRIPT = Path(__file__).parents[2] / "scripts" / "migrate_bucket_layout.py"
spec = importlib.util.spec_from_file_location("migrate_bucket_layout", SCRIPT)
migrate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate)

BUCKET = "test-bucket"
P = "tf/east"
ROOT = f"{P}/_tfworker"
NOV = int(datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp() * 1000)
RUN = new_ulid(NOV, bytes(10))
NET, DNS, OLD, STALE = (new_ulid(NOV, n.to_bytes(10, "big")) for n in (1, 2, 3, 4))
STATE = f"{P}/net/terraform.tfstate"


def manifest(plan_id, definition, plan_key, status="pending"):
    return PlanManifest(
        plan_id=plan_id,
        run_id="run-7",
        deployment="east",
        definition=definition,
        plan_key=plan_key,
        sha256="0" * 64,
        size=1,
        created_at=datetime(2026, 11, 5, tzinfo=timezone.utc),
        status=status,
    ).model_dump_json(by_alias=True)


@pytest.fixture
def s3(aws_credentials):
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def put(s3, key, body="x"):
    s3.put_object(Bucket=BUCKET, Key=key, Body=body.encode())


def keys(s3):
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET)
    return {o["Key"] for page in pages for o in page.get("Contents", [])}


def read(s3, key):
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode()


def tag(s3, key):
    tags = s3.get_object_tagging(Bucket=BUCKET, Key=key)["TagSet"]
    return tags[0]["Value"] if tags else None


def old_plan(s3, plan_id, definition, folder, status="pending"):
    """A plan saved by the old layout: file, log, slot and record."""
    record = f"{ROOT}/plans/{definition}/{plan_id}.json"
    put(s3, record, manifest(plan_id, definition, f"{folder}/terraform.tfplan", status))
    put(s3, f"{folder}/terraform.tfplan", "plan bytes")
    put(s3, f"{folder}/terraform.log", "plan output")
    put(s3, f"{folder}/terraform.tfplan.manifest.json", record)
    if status == "pending":
        put(s3, f"{ROOT}/pending/{definition}/{plan_id}", record)


def event(action, day, status="succeeded"):
    return {
        "run_id": f"r{day}",
        "action": action,
        "status": status,
        "at": f"2026-11-{day:02d}T00:00:00Z",
    }


def status(day, **events):
    return json.dumps(
        {
            "deployment": "east",
            "definition": "net",
            "state": {"backend": "s3", "bucket": BUCKET, "state_key": STATE},
            "updated_at": f"2026-11-{day:02d}T00:00:00Z",
            "updated_by_run": f"r{day}",
            **events,
        }
    )


def snapshot(s3, key):
    return json.loads(read(s3, key))


@pytest.fixture
def old(s3):
    put(s3, f"{ROOT}/runs/2026/11/05/{RUN}.json", "{}")
    put(s3, f"{ROOT}/status/net.json", status(5, last_apply=event("apply", 5)))
    put(s3, f"{ROOT}/status/dns.json", status(4, last_apply=event("apply", 4)))
    put(s3, f"{ROOT}/live/status/dns.json", status(6, last_plan=event("plan", 6)))
    old_plan(s3, NET, "net", f"{P}/net")
    old_plan(s3, DNS, "dns", f"{P}/run-7/dns", status="applying")
    old_plan(s3, STALE, "net", f"{P}/run-6/net", status="stale")
    put(
        s3,
        f"{ROOT}/plans/net/{OLD}.json",
        manifest(OLD, "net", f"{P}/net/terraform.tfplan", "applied"),
    )
    put(s3, f"{ROOT}/pending/net/{OLD}", f"{ROOT}/plans/net/{OLD}.json")
    put(s3, f"{P}/web/terraform.tfplan", "pre-2.0 plan")
    put(s3, f"{P}/web/terraform.log", "pre-2.0 log")
    put(s3, STATE, "{}")
    put(s3, f"{ROOT}/previews/x", "?")
    return s3


def run(s3, prefix=P, **options):
    lines = []
    migrate.Migration(s3, BUCKET, prefix, out=lines.append, **options).run()
    return lines


def migrated(s3):
    """The keys the old fixture's finished objects move to."""
    store = S3ManifestStore(s3, BUCKET, P)
    return {
        f"{ROOT}/history/2026/11/runs/{RUN}.json",
        f"{ROOT}/live/status/net.json",
        f"{ROOT}/live/status/dns.json",
        store.record_key("net", OLD),
        store.record_key("net", STALE),
    }


MOVED = {
    f"{ROOT}/runs/2026/11/05/{RUN}.json",
    f"{ROOT}/status/net.json",
    f"{ROOT}/status/dns.json",
    f"{ROOT}/plans/net/{OLD}.json",
    f"{ROOT}/plans/net/{STALE}.json",
    f"{ROOT}/pending/net/{OLD}",
}


def test_moves_finished_history_and_leaves_live_plans(old):
    s3 = old
    before = keys(s3)
    lines = run(s3)
    store = S3ManifestStore(s3, BUCKET, P)
    assert keys(s3) == (before - MOVED) | migrated(s3)
    assert store.read(store.record_key("net", OLD))[0].status == "applied"
    assert tag(s3, store.record_key("net", OLD)) == "history"
    assert tag(s3, f"{ROOT}/live/status/net.json") is None
    dns = snapshot(s3, f"{ROOT}/live/status/dns.json")
    assert dns["last_apply"]["run_id"] == "r4"
    assert dns["last_plan"]["run_id"] == "r6"
    assert dns["updated_at"].startswith("2026-11-06")
    assert snapshot(s3, f"{ROOT}/live/status/net.json")["last_apply"]["run_id"] == "r5"
    for plan, state in ((NET, "pending"), (DNS, "applying")):
        record = f"{ROOT}/plans/{'net' if plan == NET else 'dns'}/{plan}.json"
        assert f"left {record}: plan is {state}; workers read it in place" in lines


def test_status_keeps_the_newer_of_each_event(old):
    live = f"{ROOT}/live/status/dns.json"
    put(
        old,
        live,
        status(6, last_apply=event("apply", 3), pending_plan=event("plan", 2)),
    )
    put(
        old,
        f"{ROOT}/status/dns.json",
        status(7, last_plan=event("plan", 1), last_apply=event("apply", 4)),
    )
    lines = run(old)
    dns = snapshot(old, live)
    assert dns["last_apply"]["run_id"] == "r4"
    assert dns["last_plan"]["run_id"] == "r1"
    assert dns["pending_plan"] is None
    assert (dns["updated_at"][:10], dns["updated_by_run"]) == ("2026-11-07", "r7")
    assert f"merge {ROOT}/status/dns.json -> {live}" in lines


def test_a_live_status_holding_everything_is_kept(old):
    live = f"{ROOT}/live/status/dns.json"
    put(old, live, status(6, last_apply=event("apply", 5)))
    before = read(old, live)
    lines = run(old)
    assert read(old, live) == before
    assert f"kept {live}: holds everything {ROOT}/status/dns.json does" in lines
    assert f"{ROOT}/status/dns.json" not in keys(old)


@pytest.mark.parametrize("call", ["put_object", "delete_object"])
def test_a_status_written_meanwhile_is_kept(old, monkeypatch, call):
    real = getattr(old, call)

    def conditional(**kwargs):
        if "IfMatch" in kwargs or "IfNoneMatch" in kwargs:
            raise botocore.exceptions.ClientError(
                {"Error": {"Code": "PreconditionFailed"}}, call
            )
        return real(**kwargs)

    monkeypatch.setattr(old, call, conditional)
    lines = run(old)
    assert f"left {ROOT}/status/dns.json: changed meanwhile; run the script again" in (
        lines
    )
    assert f"{ROOT}/status/dns.json" in keys(old)


def test_dry_run_merges_no_status(old):
    before = read(old, f"{ROOT}/live/status/dns.json")
    run(old, dry_run=True)
    assert read(old, f"{ROOT}/live/status/dns.json") == before


def test_plan_records_with_unknown_status_are_left(s3):
    record = f"{ROOT}/plans/net/{NET}.json"
    put(s3, record, json.dumps({"plan_id": NET}))
    put(s3, f"{ROOT}/plans/net/{DNS}.json", json.dumps({"status": "weird"}))
    lines = run(s3)
    assert f"left {record}: plan is None; workers read it in place" in lines
    assert keys(s3) == {record, f"{ROOT}/plans/net/{DNS}.json"}


def test_an_unreadable_status_is_left(old):
    put(old, f"{ROOT}/status/dns.json", "not json")
    lines = run(old)
    assert any(line.startswith(f"left {ROOT}/status/dns.json") for line in lines)
    assert f"{ROOT}/status/dns.json" in keys(old)


def test_lists_orphans_and_unknown_keys(old):
    lines = run(old)
    assert f"orphan, kept {P}/web/terraform.tfplan: saved plan without a slot" in lines
    assert f"left {ROOT}/previews/x: not a key this script moves" in lines
    assert not [line for line in lines if f"{P}/net/" in line]


def test_lists_orphan_logs_as_kept(old):
    put(old, f"{P}/run-5/api/terraform.log", "left by an earlier run")
    lines = run(old)
    assert (
        f"orphan, kept {P}/web/terraform.log: log of a saved plan without a slot"
        in lines
    )
    assert (
        f"orphan, kept {P}/run-5/api/terraform.log: plan log without a plan or a slot"
        in lines
    )
    assert {f"{P}/web/terraform.log", f"{P}/run-5/api/terraform.log"} <= keys(old)


def test_deletes_orphans_when_asked(old):
    put(old, f"{P}/run-5/api/terraform.log", "left by an earlier run")
    lines = run(old, delete_orphans=True)
    orphans = {
        f"{P}/web/terraform.tfplan",
        f"{P}/web/terraform.log",
        f"{P}/run-5/api/terraform.log",
    }
    assert keys(old) & orphans == set()
    assert {f"delete {key}" for key in orphans} <= {
        line.partition(":")[0] for line in lines
    }
    assert {f"{P}/net/terraform.tfplan", f"{P}/net/terraform.log"} <= keys(old)


def test_dry_run_lists_orphan_logs_without_deleting(old):
    lines = run(old, delete_orphans=True, dry_run=True)
    assert f"delete {P}/web/terraform.log: log of a saved plan without a slot" in lines
    assert {f"{P}/web/terraform.tfplan", f"{P}/web/terraform.log"} <= keys(old)


def test_logs_outside_orphan_plan_folders_are_left(old):
    kept = {
        f"{P}/terraform.log",
        f"{P}/net/debug/2026/terraform.log",
        f"{P}/run-8/dns/terraform.log",
        f"{P}/run-8/dns/terraform.tfplan.manifest.json",
    }
    for key in kept:
        put(old, key)
    lines = run(old, delete_orphans=True)
    assert kept <= keys(old)
    assert not [line for line in lines if any(key in line for key in kept)]


def test_orphans_are_gone_after_one_run(old):
    put(old, f"{P}/run-5/api/terraform.log", "left by an earlier run")
    run(old, delete_orphans=True)
    lines = run(old, delete_orphans=True)
    assert not [line for line in lines if "without a" in line]


def test_dry_run_lists_lone_logs(old):
    put(old, f"{P}/run-5/api/terraform.log", "left by an earlier run")
    lines = run(old, delete_orphans=True, dry_run=True)
    assert (
        f"delete {P}/run-5/api/terraform.log: plan log without a plan or a slot"
        in lines
    )
    assert f"{P}/run-5/api/terraform.log" in keys(old)


def test_orphans_given_a_slot_meanwhile_are_left(old):
    lines = []
    m = migrate.Migration(old, BUCKET, P, delete_orphans=True, out=lines.append)
    verify = m._verify

    def worker_saves_a_plan():
        verify()
        put(old, f"{P}/web/terraform.tfplan.manifest.json", "pointer")

    m._verify = worker_saves_a_plan
    m.run()
    assert {f"{P}/web/terraform.tfplan", f"{P}/web/terraform.log"} <= keys(old)
    assert (
        f"left {P}/web/terraform.tfplan: changed meanwhile; run the script again"
        in lines
    )
    assert not [line for line in lines if line.startswith(f"delete {P}/web/")]


def test_failed_deletes_fail_the_run(old, monkeypatch):
    status_key = f"{ROOT}/status/net.json"
    monkeypatch.setattr(
        old,
        "delete_objects",
        lambda **kw: {"Errors": [{"Key": status_key, "Message": "denied"}]},
    )
    lines = []
    m = migrate.Migration(old, BUCKET, P, out=lines.append)
    with pytest.raises(migrate.Refused, match="1 old keys could not be deleted"):
        m.run()
    assert f"error deleting {status_key}: denied" in lines


def test_read_errors_are_raised(old, monkeypatch):
    def fail(**kwargs):
        raise botocore.exceptions.ClientError({"Error": {"Code": "403"}}, "op")

    monkeypatch.setattr(old, "head_object", fail)
    with pytest.raises(botocore.exceptions.ClientError):
        run(old)


def test_dry_run_changes_nothing(old):
    before = keys(old)
    lines = run(old, dry_run=True)
    assert keys(old) == before
    assert f"delete {ROOT}/plans/net/{OLD}.json" in lines


def test_keep_old(old):
    before = keys(old)
    run(old, keep_old=True)
    assert keys(old) == before | migrated(old)


def test_running_again_moves_only_what_finished_since(old):
    run(old)
    assert not [
        line for line in run(old) if line.startswith(("copy", "write", "delete"))
    ]
    put(
        old,
        f"{ROOT}/plans/net/{NET}.json",
        manifest(NET, "net", f"{P}/net/terraform.tfplan", "applied"),
    )
    run(old)
    store = S3ManifestStore(old, BUCKET, P)
    assert store.read(store.record_key("net", NET))[0].status == "applied"
    assert f"{ROOT}/plans/net/{NET}.json" not in keys(old)
    assert f"{ROOT}/pending/net/{NET}" not in keys(old)


def test_runs_while_locks_are_held(old):
    put(old, f"{STATE}.tflock")
    run(old)
    assert f"{STATE}.tflock" in keys(old)
    assert migrated(old) <= keys(old)


def test_bad_copies_delete_nothing(old, monkeypatch):
    before = keys(old)
    real = old.head_object

    def head(**kwargs):
        found = real(**kwargs)
        if "/history/" in kwargs["Key"]:
            found["ContentLength"] += 1
        return found

    monkeypatch.setattr(old, "head_object", head)
    with pytest.raises(migrate.Refused, match="no old keys were deleted"):
        run(old)
    assert before < keys(old)


def test_untagged_when_tagging_is_denied(old, monkeypatch):
    real = old.copy_object

    def call(**kwargs):
        if "Tagging" in kwargs:
            raise botocore.exceptions.ClientError(
                {"Error": {"Code": "AccessDenied"}}, "CopyObject"
            )
        return real(**kwargs)

    monkeypatch.setattr(old, "copy_object", call)
    lines = run(old)
    assert sum(line.startswith("warning: tagging") for line in lines) == 1
    store = S3ManifestStore(old, BUCKET, P)
    assert tag(old, store.record_key("net", OLD)) is None


def test_other_write_errors_are_raised(old, monkeypatch):
    def fail(**kwargs):
        raise botocore.exceptions.ClientError({"Error": {"Code": "SlowDown"}}, "op")

    monkeypatch.setattr(old, "copy_object", fail)
    with pytest.raises(botocore.exceptions.ClientError):
        run(old)


def test_ids_that_are_not_ulids(s3):
    put(s3, f"{ROOT}/runs/2026/10/31/run-x.json", "{}")
    old_plan(s3, "p1", "net", f"{P}/net", status="discarded")
    run(s3)
    assert {
        f"{ROOT}/history/2026/10/runs/run-x.json",
        f"{ROOT}/history/2026/11/plans/net/p1/manifest.json",
    } <= keys(s3)


def test_deployments_nested_in_the_prefix_are_untouched(old):
    before = keys(old)
    lines = run(old, prefix="tf")
    assert keys(old) == before
    assert not [line for line in lines if line.startswith(("copy", "write", "delete"))]


def test_unreadable_records_are_left(s3):
    record = f"{ROOT}/plans/net/{NET}.json"
    put(s3, record, "not json")
    put(s3, f"{ROOT}/plans/dns/{DNS}.json", "[]")
    before = keys(s3)
    lines = run(s3)
    assert keys(s3) == before
    assert any(
        line.startswith(f"left {record}: unreadable plan record") for line in lines
    )


def test_record_month_without_a_ulid_or_created_time(s3):
    put(s3, f"{ROOT}/plans/net/p2.json", json.dumps({"status": "applied"}))
    run(s3)
    month = datetime.now(timezone.utc).strftime("%Y/%m")
    assert keys(s3) == {f"{ROOT}/history/{month}/plans/net/p2/manifest.json"}


def test_main(old, capsys):
    assert migrate.main(["--bucket", BUCKET, "--prefix", P, "--dry-run"]) == 0
    assert migrate.main(["--bucket", "missing", "--prefix", P]) == 1
    assert "error: tf/east" in capsys.readouterr().err
