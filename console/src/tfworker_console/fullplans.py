"""
Full plans: a saved plan's JSON, read from its store when a page asks for it.

The worker's s3 handler keeps each plan's redacted JSON, with `plan_json`, as
`plan.json.gz` in the plan's history folder, so the bucket's lifecycle rule
decides how long full plans can be shown. Nothing is copied into the database.
"""

import json
import logging
import threading
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

import botocore.exceptions
from tfworker.report import layout

from . import fullplan
from .groups import Groups
from .stores import StoreConfig

log = logging.getLogger(__name__)

# resource changes a plan page shows in full; the download has the rest
MAX_CHANGES = 200
# full plans read and unpacked at once, which bounds their memory
READERS = 4
# seconds a page or download waits for a reader before giving up
WAIT = 10
CHUNK = 1024**2


@dataclass
class PlanAt:
    store: str
    deployment: str
    definition: str
    plan_id: str


@dataclass
class FullPlanView:
    """What a plan page can show of a plan's full JSON, and why."""

    on: bool
    # the group or store whose full_plans setting decides, such as "group Prod"
    source: Optional[str]
    # off, missing, too_large, unreadable, busy or ok
    state: str
    written_at: Optional[datetime] = None
    plan: Optional[fullplan.FullPlan] = None
    # resource changes past MAX_CHANGES, left out of plan
    more: int = 0


class FullPlans:
    def __init__(
        self,
        stores: Dict[str, StoreConfig],
        groups: Groups,
        client_for: Optional[Callable[[StoreConfig], object]] = None,
    ):
        self.stores = stores
        self.groups = groups
        self._client_for = client_for or (lambda store: store.session().client("s3"))
        self._reading = threading.BoundedSemaphore(READERS)

    def setting(self, store: str, deployment: str) -> Tuple[bool, Optional[str]]:
        """Whether a deployment shows full plans, and the group or store that says so."""
        config = self.stores.get(store)
        if config is None:
            return False, None
        group = self.groups.policy(config.name, deployment)
        source = f"group {group.name}" if group.full_plans is not None else None
        return self.groups.full_plans(config, deployment), source or f"store {store}"

    def key(self, plan: PlanAt) -> Optional[str]:
        try:
            path = layout.plan_json(plan.definition, plan.plan_id)
        except ValueError:
            return None
        config = self.stores[plan.store]
        return f"{config.render(plan.deployment)}/{layout.ROOT}/{path}"

    def body(
        self, plan: PlanAt, read: bool = True
    ) -> Tuple[str, Optional[bytes], Optional[datetime]]:
        """
        The plan's gzipped JSON: a state (off, missing, too_large, unreadable
        or ok), the body when read, and when the worker wrote it. Without
        `read`, only whether there is one, from the object's metadata.
        """
        on, _ = self.setting(plan.store, plan.deployment)
        key = self.key(plan) if on else None
        if not on or key is None:
            return ("off" if not on else "missing"), None, None
        config = self.stores[plan.store]
        try:
            client = self._client_for(config)
            call = client.get_object if read else client.head_object
            found = call(Bucket=config.bucket, Key=key)
        except botocore.exceptions.ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                return "missing", None, None
            log.warning(f"unable to read plan JSON s3://{config.bucket}/{key}: {e}")
            return "unreadable", None, None
        except botocore.exceptions.BotoCoreError as e:
            log.warning(f"unable to read plan JSON s3://{config.bucket}/{key}: {e}")
            return "unreadable", None, None
        written = found.get("LastModified")
        if found.get("ContentLength", 0) > config.plan_json.max_size:
            if read:
                found["Body"].close()
            return "too_large", None, written
        if not read:
            return "ok", None, written
        try:
            body = found["Body"].read()
        except (botocore.exceptions.BotoCoreError, OSError) as e:
            log.warning(f"unable to read plan JSON s3://{config.bucket}/{key}: {e}")
            return "unreadable", None, written
        return "ok", body, written

    def view(
        self, plan: PlanAt, all_attributes: bool = False, render: bool = True
    ) -> FullPlanView:
        """
        The plan's full view; without render, only whether there is one, so the
        body is not read.
        """
        on, source = self.setting(plan.store, plan.deployment)
        if not on:
            return FullPlanView(on=False, source=source, state="off")
        if not render:
            state, _, written = self.body(plan, read=False)
            return FullPlanView(on=on, source=source, state=state, written_at=written)
        if not self._reading.acquire(timeout=WAIT):
            return FullPlanView(on=on, source=source, state="busy")
        try:
            state, data, written = self.unpacked(plan)
            view = FullPlanView(on=on, source=source, state=state, written_at=written)
            if state != "ok":
                return view
            try:
                view.plan = fullplan.build(
                    json.loads(data), all_attributes, MAX_CHANGES
                )
            except (ValueError, RecursionError) as e:
                self._unreadable(plan, e)
                view.state = "unreadable"
                return view
        finally:
            self._reading.release()
        view.more = view.plan.more
        return view

    def download(self, plan: PlanAt, gzipped: bool) -> Tuple[str, Optional[bytes]]:
        """
        The plan's JSON to send, gzipped as kept or unpacked. Either way it is
        unpacked first, within `max_json_size`, so only a sound body is sent.
        """
        if not self.setting(plan.store, plan.deployment)[0]:
            return "off", None
        if not self._reading.acquire(timeout=WAIT):
            return "busy", None
        try:
            state, body, _ = self.body(plan)
            if state != "ok":
                return state, None
            limit = self.stores[plan.store].plan_json.max_json_size
            try:
                data = inflate(body, limit, keep=not gzipped)
            except TooLarge:
                return "too_large", None
            except (zlib.error, ValueError) as e:
                self._unreadable(plan, e)
                return "unreadable", None
            return "ok", body if gzipped else data
        finally:
            self._reading.release()

    def unpacked(self, plan: PlanAt) -> Tuple[str, Optional[bytes], Optional[datetime]]:
        state, body, written = self.body(plan)
        if state != "ok":
            return state, None, written
        try:
            limit = self.stores[plan.store].plan_json.max_json_size
            return "ok", inflate(body, limit), written
        except TooLarge:
            return "too_large", None, written
        except (zlib.error, ValueError) as e:
            self._unreadable(plan, e)
            return "unreadable", None, written

    @staticmethod
    def _unreadable(plan: PlanAt, error: Exception) -> None:
        log.warning(f"unable to read plan JSON {plan.store}/{plan.plan_id}: {error}")


class TooLarge(Exception):
    pass


def inflate(body: bytes, limit: int, keep: bool = True) -> bytes:
    """
    Unpack gzip, every member of it, refusing more than `limit` bytes; without
    `keep`, only check it and return nothing.
    """
    out: List[bytes] = []
    total = 0
    data = body
    while True:
        unpacker = zlib.decompressobj(wbits=31)
        pending = data
        while not unpacker.eof:
            chunk = unpacker.decompress(pending, CHUNK)
            total += len(chunk)
            if total > limit:
                raise TooLarge()
            if keep:
                out.append(chunk)
            pending = unpacker.unconsumed_tail
            if not pending and not chunk:
                break
        if not unpacker.eof:
            raise ValueError("the gzip stream is cut short")
        data = unpacker.unused_data
        if not data:
            return b"".join(out)
