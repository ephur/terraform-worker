"""Move a bucket's terraform-worker history to the `_tfworker` live/history layout.

Usage:
    migrate_bucket_layout.py --bucket BUCKET --prefix PREFIX [--prefix ...]
        [--dry-run] [--keep-old] [--delete-orphans] [--profile P] [--region R]

PREFIX is a deployment's rendered `--backend-prefix`, as the worker writes it;
deployments nested below it are left alone. Run it with the terraform-worker
release it ships with installed.

Workers of that release still read pending plans that 2.x workers saved at the
old keys, so saved plans and their slots are left where they are: they are
applied, superseded or expire, and the worker removes their old keys. This
script moves what no longer changes, under `<prefix>/_tfworker/`:

- run records, `runs/YYYY/MM/DD/<id>.json`, to `history/YYYY/MM/runs/`
- status snapshots, `status/<definition>.json`, merged into `live/status/`
  event by event, the newer of each kept
- records of finished plans, `plans/<definition>/<plan_id>.json`, to
  `history/YYYY/MM/plans/<definition>/<plan_id>/manifest.json`, deleting their
  `pending/` index entries

Records of plans still pending or applying are listed and left. A
`terraform.tfplan` without a slot pointer, saved by a worker older than 2.0, is
listed, and deleted with the `terraform.log` beside it only with
--delete-orphans; a 2.x worker would apply it without the apply gate. A
`terraform.log` with neither a plan nor a slot pointer beside it, in a folder
where workers saved plans (`<definition>/` or `<run_id>/<definition>/` below the
prefix), is treated the same way: a worker or an earlier --delete-orphans
removed its plan. Each orphan's folder is checked for a slot pointer again just
before it is deleted.

Every copy is checked before any old key is deleted, and status snapshots are
written and deleted conditionally, so the script can run while workers run, and
again later for what 2.x workers wrote since. --dry-run lists what would change, and
--keep-old leaves the old keys. Afterwards, run `tfworker-console reconcile
--rebuild` against every console that reads the bucket.
"""

import argparse
import json
import re
import sys
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple, get_args

import boto3
import botocore.exceptions

from tfworker.report import DefinitionStatus, layout
from tfworker.report.plans import TRANSITIONS, PlanStatus

PLAN = "terraform.tfplan"
POINTER = "terraform.tfplan.manifest.json"
LOG = "terraform.log"
OLD_RUN = re.compile(r"^runs/(\d{4})/(\d{2})/\d{2}/([^/]+)\.json$")
OLD_STATUS = re.compile(r"^status/([^/]+)\.json$")
OLD_RECORD = re.compile(r"^plans/([^/]+)/([^/]+)\.json$")
OLD_PENDING = re.compile(r"^pending/([^/]+)/([^/]+)$")
EVENTS = ("last_plan", "last_apply", "last_failure", "pending_plan")


def finished(status) -> bool:
    """Whether a plan record's status can no longer change."""
    return status in get_args(PlanStatus) and status not in TRANSITIONS


def merge(old: DefinitionStatus, live: Optional[DefinitionStatus]) -> DefinitionStatus:
    """Both snapshots' events, the newer of each kept, as the worker merges them."""
    if live is None:
        return old
    merged = live.model_copy(deep=True)
    for field in EVENTS:
        event = getattr(old, field)
        current = getattr(merged, field)
        if event is not None and (current is None or event.at > current.at):
            setattr(merged, field, event)
    pending, applied = merged.pending_plan, merged.last_apply
    if (
        pending is not None
        and applied is not None
        and applied.status == "succeeded"
        and applied.at >= pending.at
    ):
        merged.pending_plan = None
    if old.updated_at > live.updated_at:
        merged.updated_at = old.updated_at
        merged.updated_by_run = old.updated_by_run
        merged.state = old.state
    return merged


class Refused(Exception):
    pass


def history_month(plan_or_record_id: str, fallback: str) -> str:
    try:
        return layout.month(plan_or_record_id)
    except ValueError:
        return fallback


class Migration:
    def __init__(
        self,
        client,
        bucket: str,
        prefix: str,
        dry_run: bool = False,
        keep_old: bool = False,
        delete_orphans: bool = False,
        out: Callable[[str], None] = print,
    ):
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.root = f"{self.prefix}/{layout.ROOT}/"
        self.dry_run = dry_run
        self.keep_old = keep_old
        self.delete_orphans = delete_orphans
        self.out = out
        self.objects: Dict[str, dict] = {}
        self.written: Dict[str, int] = {}
        self.old: Dict[str, None] = {}
        self.orphans: Dict[str, str] = {}
        # merged status snapshots, deleted only if unchanged since read
        self.statuses: Dict[str, str] = {}
        self.tag_denied = False

    def run(self) -> None:
        self.objects = self._list()
        finished: Dict[str, str] = {}
        pending: List[Tuple[str, str]] = []
        slots: Dict[str, Dict[str, str]] = {}
        for key in self.objects:
            if key.startswith(self.root):
                rel = key[len(self.root) :]
                if rel.startswith((layout.LIVE + "/", layout.HISTORY + "/")):
                    continue
                if m := OLD_RUN.match(rel):
                    path = layout.HISTORY + "/{}/runs/{}.json".format(
                        history_month(m[3], f"{m[1]}/{m[2]}"), m[3]
                    )
                    self._copy(key, self._key(path), "history")
                elif m := OLD_STATUS.match(rel):
                    self._status(key, self._key(layout.status(m[1])))
                elif m := OLD_RECORD.match(rel):
                    record = self._record(key, m[1], m[2])
                    if record:
                        finished[f"{m[1]}/{m[2]}"] = record
                elif m := OLD_PENDING.match(rel):
                    pending.append((f"{m[1]}/{m[2]}", key))
                else:
                    self._leave(key, "not a key this script moves")
                continue
            folder, _, name = key.rpartition("/")
            if name in (PLAN, POINTER, LOG):
                slots.setdefault(folder, {})[name] = key
        for plan, key in pending:
            if plan in finished:
                self.old[key] = None
        for found in slots.values():
            if POINTER in found:
                continue
            if PLAN in found:
                self.orphans[found[PLAN]] = "saved plan without a slot"
                if LOG in found:
                    self.orphans[found[LOG]] = "log of a saved plan without a slot"
            elif self._plan_folder(found[LOG]):
                self.orphans[found[LOG]] = "plan log without a plan or a slot"
        self._verify()
        self._delete()

    def _record(self, key: str, definition: str, plan_id: str) -> Optional[str]:
        """Copy a finished plan's record to the history; return its new key."""
        try:
            manifest = self._json(key)
            if not isinstance(manifest, dict):
                raise ValueError("not a JSON object")
        except ValueError as e:
            self._leave(key, f"unreadable plan record: {e}")
            return None
        if not finished(manifest.get("status")):
            why = f"plan is {manifest.get('status')}; workers read it in place"
            self._leave(key, why)
            return None
        month = history_month(plan_id, "")
        if not month:
            created = manifest.get("created_at") or ""
            when = (
                datetime.fromisoformat(created)
                if created
                else self.objects[key]["LastModified"]
            )
            month = when.strftime("%Y/%m")
        dest = self._key(
            f"{layout.HISTORY}/{month}/plans/{definition}/{plan_id}/manifest.json"
        )
        self._copy(key, dest, "history")
        return dest

    def _status(self, key: str, dest: str) -> None:
        """
        Merge a status snapshot into the live one, event by event, then delete
        it. Both writes are conditional, so a snapshot a worker rewrote
        meanwhile is kept for the next run of the script.
        """
        try:
            old, old_tag = self._snapshot(key)
            live, live_tag = self._snapshot(dest)
        except ValueError as e:
            self._leave(key, f"unreadable status snapshot: {e}")
            return
        if old is None:
            return
        merged = merge(old, live)
        if merged == live:
            self.out(f"kept {dest}: holds everything {key} does")
        else:
            self.out(f"merge {key} -> {dest}")
            condition = {"IfMatch": live_tag} if live else {"IfNoneMatch": "*"}
            if not self._conditional(
                self.client.put_object,
                key,
                Bucket=self.bucket,
                Key=dest,
                Body=merged.model_dump_json(by_alias=True).encode(),
                ContentType="application/json",
                **condition,
            ):
                return
        self.statuses[key] = old_tag

    def _snapshot(self, key: str) -> Tuple[Optional[DefinitionStatus], Optional[str]]:
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=key)
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return None, None
            raise
        body = obj["Body"].read()
        return DefinitionStatus.model_validate_json(body), obj["ETag"]

    def _conditional(self, call, key: str, **kwargs) -> bool:
        """Make a conditional write or delete; False when `key` changed meanwhile."""
        if self.dry_run:
            return True
        try:
            call(**kwargs)
            return True
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") not in (
                "PreconditionFailed",
                "ConditionalRequestConflict",
            ):
                raise
        self.out(f"left {key}: changed meanwhile; run the script again")
        return False

    def _leave(self, key: str, why: str) -> None:
        self.out(f"left {key}: {why}")

    def _key(self, path: str) -> str:
        return self.root + path

    def _list(self) -> Dict[str, dict]:
        """Every object under the prefix, except those of deployments nested in it."""
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self.prefix + "/"
        )
        found = {o["Key"]: o for page in pages for o in page.get("Contents", [])}
        marker = f"/{layout.ROOT}/"
        nested = {
            key.partition(marker)[0] + "/"
            for key in found
            if marker in key and not key.startswith(self.root)
        }
        return {
            key: o
            for key, o in found.items()
            if not any(key.startswith(other) for other in nested)
        }

    def _read(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def _json(self, key: str):
        return json.loads(self._read(key))

    def _size(self, key: str) -> Optional[int]:
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"]
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return None
            raise

    def _copy(self, src: str, dest: str, tag: str) -> None:
        self.old[src] = None
        if dest in self.objects:
            self.out(f"kept {dest}: already there")
            return
        self.out(f"copy {src} -> {dest}")
        self.written[dest] = self.objects[src]["Size"]
        if self.dry_run:
            return
        source = {"Bucket": self.bucket, "Key": src}
        args = dict(Bucket=self.bucket, Key=dest, CopySource=source)
        self._tagged(self.client.copy_object, args, tag, TaggingDirective="REPLACE")

    def _tagged(self, call, args: dict, tag: str, **tagged) -> None:
        if not tag:
            call(**args)
            return
        try:
            call(Tagging=f"{layout.RETENTION_TAG}={tag}", **tagged, **args)
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") != "AccessDenied":
                raise
            if not self.tag_denied:
                self.out(
                    f"warning: tagging {args['Key']} was denied, so objects are "
                    "written untagged (does the role have s3:PutObjectTagging?)"
                )
                self.tag_denied = True
            call(**args)

    def _verify(self) -> None:
        if self.dry_run:
            return
        wrong = [k for k, size in self.written.items() if self._size(k) != size]
        if wrong:
            raise Refused(
                "copies did not check out, so no old keys were deleted: "
                + ", ".join(wrong)
            )

    def _plan_folder(self, key: str) -> bool:
        """Whether `key` is in a folder where workers saved plans."""
        return 1 <= key[len(self.prefix) + 1 :].count("/") <= 2

    def _recheck_orphans(self) -> None:
        """Drop orphans whose folder got a slot pointer since the listing."""
        folders: Dict[str, bool] = {}
        for key in list(self.orphans):
            folder = key.rpartition("/")[0]
            if folder not in folders:
                folders[folder] = self._size(f"{folder}/{POINTER}") is not None
            if folders[folder]:
                del self.orphans[key]
                self._leave(key, "changed meanwhile; run the script again")

    def _delete(self) -> None:
        if self.delete_orphans and not self.dry_run:
            self._recheck_orphans()
        for key, why in self.orphans.items():
            verb = "delete" if self.delete_orphans else "orphan, kept"
            self.out(f"{verb} {key}: {why}")
        gone = [] if self.keep_old else list(self.old)
        for key in gone:
            self.out(f"delete {key}")
        for key, tag in self.statuses.items():
            if self.keep_old:
                break
            self.out(f"delete {key}")
            self._conditional(
                self.client.delete_object, key, Bucket=self.bucket, Key=key, IfMatch=tag
            )
        if self.delete_orphans:
            gone += list(self.orphans)
        if self.dry_run or not gone:
            return
        failed = []
        for start in range(0, len(gone), 1000):
            batch = [{"Key": k} for k in gone[start : start + 1000]]
            result = self.client.delete_objects(
                Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True}
            )
            for error in result.get("Errors", []):
                self.out(f"error deleting {error['Key']}: {error.get('Message')}")
                failed.append(error["Key"])
        if failed:
            raise Refused(f"{len(failed)} old keys could not be deleted")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", required=True, action="append")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keep-old", action="store_true")
    parser.add_argument("--delete-orphans", action="store_true")
    parser.add_argument("--profile")
    parser.add_argument("--region")
    args = parser.parse_args(argv)
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    client = session.client("s3")
    failed = False
    for prefix in args.prefix:
        try:
            Migration(
                client,
                args.bucket,
                prefix,
                dry_run=args.dry_run,
                keep_old=args.keep_old,
                delete_orphans=args.delete_orphans,
            ).run()
        except (
            Refused,
            botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError,
        ) as e:
            print(f"error: {prefix}: {e}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
