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


@pytest.fixture
def old(s3):
    put(s3, f"{ROOT}/runs/2026/11/05/{RUN}.json", "{}")
    put(s3, f"{ROOT}/status/net.json", "old net")
    put(s3, f"{ROOT}/status/dns.json", "old dns")
    put(s3, f"{ROOT}/live/status/dns.json", "new dns")
    old_plan(s3, NET, "net", f"{P}/net")
    old_plan(s3, DNS, "dns", f"{P}/run-7/dns")
    old_plan(s3, STALE, "net", f"{P}/run-6/net", status="stale")
    put(
        s3,
        f"{ROOT}/plans/net/{OLD}.json",
        manifest(OLD, "net", f"{P}/net/terraform.tfplan", "applied"),
    )
    put(s3, f"{P}/web/terraform.tfplan", "pre-2.0 plan")
    put(s3, f"{P}/web/terraform.log", "pre-2.0 log")
    put(s3, f"{ROOT}/pending/net/gone", f"{ROOT}/plans/net/gone.json")
    put(s3, STATE, "{}")
    put(s3, f"{ROOT}/previews/x", "?")
    return s3


def run(s3, prefix=P, **options):
    lines = []
    migrate.Migration(s3, BUCKET, prefix, out=lines.append, **options).run()
    return lines


def migrated(s3):
    """The keys the old fixture's objects move to."""
    store = S3ManifestStore(s3, BUCKET, P)
    return {
        f"{ROOT}/history/2026/11/runs/{RUN}.json",
        f"{ROOT}/live/status/net.json",
        f"{ROOT}/live/status/dns.json",
        store.record_key("net", NET),
        store.record_key("dns", DNS),
        store.record_key("net", OLD),
        store.record_key("net", STALE),
        store.plan_key("net", NET),
        store.plan_key("dns", DNS),
        store.log_key("net", NET),
        store.log_key("dns", DNS),
        store.slot_key("net"),
        store.slot_key("dns", "run-7"),
        f"{ROOT}/live/pending/net/{NET}",
        f"{ROOT}/live/pending/dns/{DNS}",
    }


KEPT = {
    f"{P}/web/terraform.tfplan",
    f"{P}/web/terraform.log",
    f"{ROOT}/pending/net/gone",
    STATE,
    f"{ROOT}/previews/x",
}


def test_moves_everything(old):
    s3 = old
    run(s3)
    store = S3ManifestStore(s3, BUCKET, P)
    net = store.record_key("net", NET)
    dns = store.record_key("dns", DNS)
    assert keys(s3) == migrated(s3) | KEPT
    assert read(s3, f"{ROOT}/live/status/dns.json") == "new dns"
    assert store.current(store.slot_key("net")) == net
    assert store.current(store.slot_key("dns", "run-7")) == dns
    assert store.read(net)[0].plan_key == store.plan_key("net", NET)
    assert store.read(store.record_key("net", OLD))[0].status == "applied"
    assert (store.keys_for("net"), store.keys_for("dns")) == ([net], [dns])
    assert read(s3, store.plan_key("net", NET)) == "plan bytes"
    assert read(s3, store.log_key("net", NET)) == "plan output"
    assert tag(s3, net) == "history"
    assert tag(s3, store.plan_key("net", NET)) == "plan"
    assert tag(s3, store.slot_key("net")) == "plan"
    assert tag(s3, f"{ROOT}/live/pending/net/{NET}") == "plan"
    assert tag(s3, f"{ROOT}/live/status/net.json") is None


def test_lists_orphans_and_unknown_keys(old):
    lines = run(old)
    assert f"orphan, kept {P}/web/terraform.tfplan: saved plan without a slot" in lines
    assert f"left {ROOT}/previews/x: not a key this script moves" in lines


def test_deletes_orphans_when_asked(old):
    run(old, delete_orphans=True)
    assert not [key for key in keys(old) if key.startswith(f"{P}/web/")]


def test_failed_deletes_fail_the_run(old, monkeypatch):
    status = f"{ROOT}/status/net.json"
    monkeypatch.setattr(
        old,
        "delete_objects",
        lambda **kw: {"Errors": [{"Key": status, "Message": "denied"}]},
    )
    lines = []
    m = migrate.Migration(old, BUCKET, P, out=lines.append)
    with pytest.raises(migrate.Refused, match="1 old keys could not be deleted"):
        m.run()
    assert f"error deleting {status}: denied" in lines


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
    assert f"delete {P}/net/terraform.tfplan" in lines


def test_keep_old(old):
    before = keys(old)
    run(old, keep_old=True)
    assert keys(old) == before | migrated(old)


def test_keep_old_still_deletes_orphans_when_asked(old):
    before = keys(old)
    run(old, keep_old=True, delete_orphans=True)
    orphans = {f"{P}/web/terraform.tfplan", f"{P}/web/terraform.log"}
    assert keys(old) == (before - orphans) | migrated(old)


def test_running_again_changes_nothing(old):
    run(old, keep_old=True)
    lines = run(old)
    assert not [line for line in lines if line.startswith(("copy", "write"))]
    assert keys(old) == migrated(old) | KEPT
    assert set(run(old)) == {
        f"orphan, kept {P}/web/terraform.tfplan: saved plan without a slot",
        f"orphan, kept {P}/web/terraform.log: saved plan without a slot",
        f"left {ROOT}/previews/x: not a key this script moves",
        f"left {ROOT}/pending/net/gone: its plan record could not be read",
    }


def test_running_again_after_an_apply_moves_nothing_back(old):
    run(old, keep_old=True)
    store = S3ManifestStore(old, BUCKET, P)
    net = store.record_key("net", NET)
    applied = store.read(net)[0].model_copy(update={"status": "applied"})
    store.write(net, applied)
    store.retire(net, applied)
    run(old)
    assert store.plan_key("net", NET) not in keys(old)
    assert store.current(store.slot_key("net")) is None
    assert not [k for k in keys(old) if k.startswith(f"{P}/net/terraform.tfplan")]


@pytest.mark.parametrize("held", [f"{STATE}.tflock", f"{STATE}.tfworker-lease.abc"])
def test_refuses_while_runs_hold_locks(old, held):
    put(old, held)
    before = keys(old)
    with pytest.raises(migrate.Refused, match="stop its runs"):
        run(old)
    assert keys(old) == before


def test_bad_copies_delete_nothing(old, monkeypatch):
    before = keys(old)
    real = old.head_object

    def head(**kwargs):
        found = real(**kwargs)
        if "/live/plans/" in kwargs["Key"]:
            found["ContentLength"] += 1
        return found

    monkeypatch.setattr(old, "head_object", head)
    with pytest.raises(migrate.Refused, match="no old keys were deleted"):
        run(old)
    assert before < keys(old)


def test_untagged_when_tagging_is_denied(old, monkeypatch):
    for name in ("put_object", "copy_object"):
        real = getattr(old, name)

        def call(real=real, **kwargs):
            if "Tagging" in kwargs:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "AccessDenied"}}, "PutObject"
                )
            return real(**kwargs)

        monkeypatch.setattr(old, name, call)
    lines = run(old)
    assert sum(line.startswith("warning: tagging") for line in lines) == 1
    store = S3ManifestStore(old, BUCKET, P)
    assert tag(old, store.plan_key("net", NET)) is None


def test_other_write_errors_are_raised(old, monkeypatch):
    def fail(**kwargs):
        raise botocore.exceptions.ClientError({"Error": {"Code": "SlowDown"}}, "op")

    monkeypatch.setattr(old, "copy_object", fail)
    with pytest.raises(botocore.exceptions.ClientError):
        run(old)


def test_ids_that_are_not_ulids(s3):
    put(s3, f"{ROOT}/runs/2026/10/31/run-x.json", "{}")
    old_plan(s3, "p1", "net", f"{P}/net")
    run(s3)
    assert {
        f"{ROOT}/history/2026/10/runs/run-x.json",
        f"{ROOT}/history/2026/11/plans/net/p1/manifest.json",
        f"{ROOT}/live/plans/net/p1.tfplan",
    } <= keys(s3)


def test_slot_outside_its_definition_folder_is_left(s3):
    old_plan(s3, NET, "net", f"{P}/elsewhere")
    lines = run(s3)
    assert f"left {P}/elsewhere/terraform.tfplan: not a key this script moves" in lines
    assert f"{P}/elsewhere/terraform.tfplan" in keys(s3)


def test_slot_naming_a_missing_record_is_left(s3):
    put(s3, f"{P}/net/terraform.tfplan", "x")
    put(s3, f"{P}/net/terraform.tfplan.manifest.json", f"{ROOT}/plans/net/gone.json")
    put(s3, f"{P}/dns/terraform.log", "lone log")
    before = keys(s3)
    lines = run(s3)
    assert keys(s3) == before
    assert f"left {P}/dns/terraform.log: not a key this script moves" in lines
    assert (
        f"left {P}/net/terraform.tfplan: its slot names no plan record of this prefix"
        in lines
    )


def test_deployments_nested_in_the_prefix_are_untouched(old):
    before = keys(old)
    lines = run(old, prefix="tf")
    assert keys(old) == before
    assert not [line for line in lines if line.startswith(("copy", "write", "delete"))]


def test_unreadable_records_are_left(s3):
    old_plan(s3, NET, "net", f"{P}/net")
    record = f"{ROOT}/plans/net/{NET}.json"
    put(s3, record, "not json")
    put(s3, f"{ROOT}/plans/dns/{DNS}.json", "[]")
    before = keys(s3)
    lines = run(s3)
    assert keys(s3) == before
    assert any(
        line.startswith(f"left {record}: unreadable plan record") for line in lines
    )


def test_pending_plan_without_its_file(s3):
    old_plan(s3, NET, "net", f"{P}/net")
    s3.delete_object(Bucket=BUCKET, Key=f"{P}/net/terraform.tfplan")
    lines = run(s3)
    record = f"{ROOT}/plans/net/{NET}.json"
    assert f"note {record}: pending plan with no slot to move" in lines
    store = S3ManifestStore(s3, BUCKET, P)
    assert store.read(store.record_key("net", NET))[0].status == "pending"
    assert store.keys_for("net") == []
    assert f"{P}/net/terraform.tfplan.manifest.json" in keys(s3)


def test_record_month_without_a_ulid_or_created_time(s3):
    put(s3, f"{ROOT}/plans/net/p2.json", json.dumps({"status": "applied"}))
    run(s3)
    month = datetime.now(timezone.utc).strftime("%Y/%m")
    assert keys(s3) == {f"{ROOT}/history/{month}/plans/net/p2/manifest.json"}


def test_main(old, capsys):
    assert migrate.main(["--bucket", BUCKET, "--prefix", P, "--dry-run"]) == 0
    put(old, f"{STATE}.tflock")
    assert migrate.main(["--bucket", BUCKET, "--prefix", P]) == 1
    assert "stop its runs" in capsys.readouterr().err
