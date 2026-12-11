"""Move a bucket's terraform-worker objects to the `_tfworker` live/history layout.

Usage:
    migrate_bucket_layout.py --bucket BUCKET --prefix PREFIX [--prefix ...]
        [--dry-run] [--keep-old] [--delete-orphans] [--profile P] [--region R]

PREFIX is a deployment's rendered `--backend-prefix`, as the worker writes it.
Run this with the terraform-worker release it ships with installed, after
stopping every worker run against those prefixes: a prefix holding a terraform
lock or a worker lease is refused. It copies, under `<prefix>/_tfworker/`:

- run records, `runs/YYYY/MM/DD/<id>.json`, to `history/YYYY/MM/runs/`
- status snapshots, `status/<definition>.json`, to `live/status/`
- plan records, `plans/<definition>/<plan_id>.json`, to
  `history/YYYY/MM/plans/<definition>/<plan_id>/manifest.json`
- pending plan index entries, `pending/`, to `live/pending/`

and moves each pending saved plan, `<prefix>/[<run_id>/]<definition>/`
`terraform.tfplan` with its `terraform.tfplan.manifest.json` slot and
`terraform.log`, to `live/plans/`, `live/slots/` and its history folder,
rewriting its record's `plan_key`. Objects are tagged as the worker tags them.
Files of plans that are no longer pending are deleted. A `terraform.tfplan`
without a slot, saved by a worker older than 2.0, is listed, and deleted only
with --delete-orphans.

Every copy is checked before any old key is deleted, and an object already at
its new key is kept, so the script can be run again. --dry-run lists what would
change, and --keep-old leaves the old keys. Afterwards, run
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
        self.written: Dict[str, int] = {}
        self.old: List[str] = []
        self.orphans: List[str] = []
        self.left: List[str] = []
        self.tag_denied = False

    def run(self) -> None:
        keys = self._list(self.prefix + "/")
        held = [k for k in keys if k.endswith(".tflock") or ".tfworker-lease" in k]
        if held:
            raise Refused(
                f"{self.prefix} has locks or leases held, stop its runs first: "
                + ", ".join(held)
            )
        records: Dict[Tuple[str, str], str] = {}
        pending: List[Tuple[str, str, str]] = []
        plans: Dict[str, Dict[str, str]] = {}
        for key in keys:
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
                    records[(m[1], m[2])] = key
                elif m := OLD_PENDING.match(rel):
                    pending.append((m[1], m[2], key))
                else:
                    self.left.append(key)
                continue
            folder, _, name = key.rpartition("/")
            if name in (PLAN, POINTER, LOG):
                plans.setdefault(folder, {})[name] = key

        rewrites = self._plans(plans, records)
        for (definition, plan_id), key in sorted(records.items()):
            self._record(key, definition, plan_id, rewrites.get(key))
        for definition, plan_id, key in pending:
            record = records.get((definition, plan_id))
            if record is None:
                self.old.append(key)
                continue
            body = self._key(self._record_path(definition, plan_id, record)).encode()
            entry = self._key(layout.pending(definition) + plan_id)
            self._write(entry, body, "plan", "text/plain")
            self.old.append(key)

        self._verify()
        self._delete()

    def _plans(
        self, plans: Dict[str, Dict[str, str]], records: Dict[Tuple[str, str], str]
    ) -> Dict[str, str]:
        """Move each pending saved plan; return the new plan key by record key."""
        rewrites: Dict[str, str] = {}
        by_key = {key: ids for ids, key in records.items()}
        for folder, found in sorted(plans.items()):
            pointer = found.get(POINTER)
            if pointer is None:
                if PLAN in found:
                    self.orphans.append(found[PLAN])
                    if LOG in found:
                        self.orphans.append(found[LOG])
                else:
                    self.left.append(found[LOG])
                continue
            record_key = self._read(pointer).decode().strip()
            rel = folder[len(self.prefix) + 1 :]
            definition, plan_id = by_key.get(record_key, (rel.rpartition("/")[2], ""))
            if rel != definition and not rel.endswith("/" + definition):
                self.left.extend(found.values())
                continue
            manifest = self._json(record_key) if plan_id else None
            self.old.extend(found.values())
            if (
                manifest is None
                or manifest.get("status") != "pending"
                or manifest.get("storage") != "backend"
                or PLAN not in found
            ):
                continue
            run_id = rel[: -len(definition)].strip("/")
            plan_key = self._key(layout.plan_file(definition, plan_id))
            self._copy(found[PLAN], plan_key, "plan")
            if LOG in found:
                path = self._record_path(definition, plan_id, record_key)
                log = path.rpartition("/")[0] + "/plan.log"
                self._copy(found[LOG], self._key(log), "history")
            slot = self._key(layout.slot(definition, run_id or None))
            path = self._record_path(definition, plan_id, record_key)
            self._write(slot, self._key(path).encode(), "plan", "text/plain")
            rewrites[record_key] = plan_key
        return rewrites

    def _record_path(self, definition: str, plan_id: str, old_key: str) -> str:
        try:
            return layout.plan_record(definition, plan_id)
        except ValueError:
            created = self._json(old_key).get("created_at", "")
            month = datetime.fromisoformat(created).strftime("%Y/%m")
            return (
                f"{layout.HISTORY}/{month}/plans/{definition}/{plan_id}/manifest.json"
            )

    def _record(
        self, key: str, definition: str, plan_id: str, plan_key: Optional[str]
    ) -> None:
        dest = self._key(self._record_path(definition, plan_id, key))
        if plan_key is None:
            self._copy(key, dest, "history")
            return
        manifest = self._json(key)
        manifest["plan_key"] = plan_key
        body = json.dumps(manifest, indent=2, sort_keys=True).encode()
        self._write(dest, body, "history", "application/json")
        self.old.append(key)

    def _key(self, path: str) -> str:
        return self.root + path

    def _list(self, prefix: str) -> List[str]:
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        )
        return [o["Key"] for page in pages for o in page.get("Contents", [])]

    def _read(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def _json(self, key: str) -> dict:
        return json.loads(self._read(key))

    def _size(self, key: str) -> Optional[int]:
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"]
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return None
            raise

    def _copy(self, src: str, dest: str, tag: str) -> None:
        if src not in self.old:
            self.old.append(src)
        size = self._size(src)
        if self._size(dest) is not None:
            self.out(f"kept {dest}: already there")
            return
        self.out(f"copy {src} -> {dest}")
        self.written[dest] = size
        if self.dry_run:
            return
        args = dict(
            Bucket=self.bucket, Key=dest, CopySource={"Bucket": self.bucket, "Key": src}
        )
        self._tagged(self.client.copy_object, args, tag, TaggingDirective="REPLACE")

    def _write(self, dest: str, body: bytes, tag: str, content_type: str) -> None:
        if self._size(dest) is not None:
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
        gone = list(dict.fromkeys(self.old))
        if self.delete_orphans:
            gone += self.orphans
        for key in self.orphans:
            verb = "delete" if self.delete_orphans else "orphan, kept"
            self.out(f"{verb} {key}: saved plan without a slot")
        for key in self.left:
            self.out(f"left {key}: not a key this script moves")
        if self.keep_old:
            gone = [k for k in gone if k in self.orphans]
        for key in gone:
            if key not in self.orphans:
                self.out(f"delete {key}")
        if self.dry_run or not gone:
            return
        for start in range(0, len(gone), 1000):
            batch = [{"Key": k} for k in gone[start : start + 1000]]
            result = self.client.delete_objects(
                Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True}
            )
            for error in result.get("Errors", []):
                self.out(f"error deleting {error['Key']}: {error.get('Message')}")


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
