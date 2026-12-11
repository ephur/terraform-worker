"""Move a bucket's terraform-worker objects to the `_tfworker` live/history layout.

Usage:
    migrate_bucket_layout.py --bucket BUCKET --prefix PREFIX [--prefix ...]
        [--dry-run] [--keep-old] [--delete-orphans] [--profile P] [--region R]

PREFIX is a deployment's rendered `--backend-prefix`, as the worker writes it;
deployments nested below it are left alone. Run this with the terraform-worker
release it ships with installed, after stopping every worker run against those
prefixes: a prefix holding a terraform lock or a worker lease is refused (runs
locking with DynamoDB leave no such object). It copies, under
`<prefix>/_tfworker/`:

- run records, `runs/YYYY/MM/DD/<id>.json`, to `history/YYYY/MM/runs/`
- status snapshots, `status/<definition>.json`, to `live/status/`
- plan records, `plans/<definition>/<plan_id>.json`, to
  `history/YYYY/MM/plans/<definition>/<plan_id>/manifest.json`

and moves each pending saved plan, `<prefix>/[<run_id>/]<definition>/`
`terraform.tfplan` with its `terraform.tfplan.manifest.json` slot,
`terraform.log` and `pending/` index entry, to `live/plans/`, `live/slots/`,
its history folder and `live/pending/`, rewriting its record's `plan_key`.
Objects are tagged as the worker tags them. Files of plans that are no longer
pending are deleted. Anything it can't place is listed and left. A
`terraform.tfplan` without a slot, saved by a worker older than 2.0, is listed,
and deleted only with --delete-orphans.

Every object written is checked before any old key is deleted, and an object
already at its new key is kept, so the script can be run again. --dry-run lists
what would change, and --keep-old leaves the old keys. Afterwards, run
`tfworker-console reconcile --rebuild` against every console that reads the
bucket.
"""

import argparse
import json
import re
import sys
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

import boto3
import botocore.exceptions

from tfworker.report import layout

PLAN = "terraform.tfplan"
POINTER = "terraform.tfplan.manifest.json"
LOG = "terraform.log"
OLD_RUN = re.compile(r"^runs/(\d{4})/(\d{2})/\d{2}/([^/]+)\.json$")
OLD_STATUS = re.compile(r"^status/([^/]+)\.json$")
OLD_RECORD = re.compile(r"^plans/([^/]+)/([^/]+)\.json$")
OLD_PENDING = re.compile(r"^pending/([^/]+)/([^/]+)$")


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
        self.orphans: Dict[str, None] = {}
        self.tag_denied = False

    def run(self) -> None:
        self.objects = self._list()
        self._check_runs()
        records: Dict[str, Tuple[str, str]] = {}
        pending: List[Tuple[str, str, str]] = []
        plans: Dict[str, Dict[str, str]] = {}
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
                    self._copy(key, self._key(layout.status(m[1])), "")
                elif m := OLD_RECORD.match(rel):
                    records[key] = (m[1], m[2])
                elif m := OLD_PENDING.match(rel):
                    pending.append((m[1], m[2], key))
                else:
                    self._leave(key, "not a key this script moves")
                continue
            folder, _, name = key.rpartition("/")
            if name in (PLAN, POINTER, LOG):
                plans.setdefault(folder, {})[name] = key

        manifests = {key: self._manifest(key, *ids) for key, ids in records.items()}
        moved = self._plans(plans, records, manifests)
        for key, (definition, plan_id) in sorted(records.items()):
            found = manifests[key]
            if found is None:
                continue
            self._record(key, found[0], moved.get(key))
            manifest = found[1]
            if key not in moved and manifest.get("status") == "pending":
                if manifest.get("storage") == "backend":
                    self.out(f"note {key}: pending plan with no slot to move")
        for definition, plan_id, key in pending:
            record = self.root + f"plans/{definition}/{plan_id}.json"
            if record in moved:
                body = manifests[record][0].encode()
                entry = self._key(layout.pending(definition) + plan_id)
                self._write(entry, body, "plan", "text/plain")
            if record in moved or manifests.get(record) is not None:
                self.old[key] = None
            else:
                self._leave(key, "its plan record could not be read")

        self._verify()
        self._check_runs()
        self._delete()

    def _check_runs(self) -> None:
        keys = self._list() if self.written else self.objects
        held = [k for k in keys if k.endswith(".tflock") or ".tfworker-lease" in k]
        if held:
            raise Refused(
                f"{self.prefix} has locks or leases held, stop its runs first: "
                + ", ".join(held)
            )

    def _manifest(
        self, key: str, definition: str, plan_id: str
    ) -> Optional[Tuple[str, dict]]:
        """The record's new key and its current content, new copy first."""
        try:
            old = self._json(key)
            if not isinstance(old, dict):
                raise ValueError("not a JSON object")
            month = history_month(plan_id, "")
            if not month:
                created = old.get("created_at") or ""
                when = (
                    datetime.fromisoformat(created)
                    if created
                    else self.objects[key]["LastModified"]
                )
                month = when.strftime("%Y/%m")
            dest = self._key(
                f"{layout.HISTORY}/{month}/plans/{definition}/{plan_id}/manifest.json"
            )
            current = self._json(dest) if dest in self.objects else old
            if not isinstance(current, dict):
                raise ValueError("not a JSON object")
        except ValueError as e:
            self._leave(key, f"unreadable plan record: {e}")
            return None
        return dest, current

    def _plans(
        self,
        plans: Dict[str, Dict[str, str]],
        records: Dict[str, Tuple[str, str]],
        manifests: Dict[str, Optional[Tuple[str, dict]]],
    ) -> Dict[str, str]:
        """Move each pending saved plan; return the new plan key by record key."""
        moved: Dict[str, str] = {}
        for folder, found in sorted(plans.items()):
            pointer = found.get(POINTER)
            if pointer is None:
                if PLAN in found:
                    self.orphans.update(dict.fromkeys(found.values()))
                else:
                    self._leave(found[LOG], "not a key this script moves")
                continue
            record = self._read(pointer).decode().strip()
            rel = folder[len(self.prefix) + 1 :]
            if record not in records:
                for key in found.values():
                    self._leave(key, "its slot names no plan record of this prefix")
                continue
            definition, plan_id = records[record]
            if manifests[record] is None or (
                rel != definition and not rel.endswith("/" + definition)
            ):
                for key in found.values():
                    self._leave(key, "not a key this script moves")
                continue
            dest, manifest = manifests[record]
            plan_key = self._key(layout.plan_file(definition, plan_id))
            if (
                manifest.get("status") != "pending"
                or manifest.get("storage") != "backend"
            ):
                self.old.update(dict.fromkeys(found.values()))
                continue
            if PLAN not in found and plan_key not in self.objects:
                for key in found.values():
                    self._leave(key, "slot of a pending plan whose file is missing")
                continue
            if PLAN in found:
                self._copy(found[PLAN], plan_key, "plan")
            if LOG in found:
                log = dest.rpartition("/")[0] + "/plan.log"
                self._copy(found[LOG], log, "history")
            run_id = rel[: -len(definition)].strip("/")
            slot = self._key(layout.slot(definition, run_id or None))
            self._write(slot, dest.encode(), "plan", "text/plain")
            self.old[pointer] = None
            moved[record] = plan_key
        return moved

    def _record(self, key: str, dest: str, plan_key: Optional[str]) -> None:
        if plan_key is None:
            self._copy(key, dest, "history")
            return
        manifest = self._json(key)
        manifest["plan_key"] = plan_key
        body = json.dumps(manifest, indent=2, sort_keys=True).encode()
        self._write(dest, body, "history", "application/json")
        self.old[key] = None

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

    def _write(self, dest: str, body: bytes, tag: str, content_type: str) -> None:
        if dest in self.objects:
            self.out(f"kept {dest}: already there")
            return
        self.out(f"write {dest}")
        self.written[dest] = len(body)
        if self.dry_run:
            return
        args = dict(Bucket=self.bucket, Key=dest, Body=body, ContentType=content_type)
        self._tagged(self.client.put_object, args, tag)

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

    def _delete(self) -> None:
        for key in self.orphans:
            verb = "delete" if self.delete_orphans else "orphan, kept"
            self.out(f"{verb} {key}: saved plan without a slot")
        gone = [] if self.keep_old else list(self.old)
        for key in gone:
            self.out(f"delete {key}")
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
