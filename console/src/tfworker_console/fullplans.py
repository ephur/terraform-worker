"""
Full plans: a saved plan's JSON, read from its store when a page asks for it.

The worker's s3 handler keeps each plan's redacted JSON, with `plan_json`, as
`plan.json.gz` in the plan's history folder, so the bucket's lifecycle rule
decides how long full plans can be shown. Nothing is copied into the database.
"""

import json
import logging
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, Optional, Tuple

import botocore.exceptions
from tfworker.report import layout

from . import fullplan
from .groups import Groups
from .stores import StoreConfig

log = logging.getLogger(__name__)

# resource changes a plan page shows in full; the download has the rest
MAX_CHANGES = 200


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
    # off, missing, too_large, unreadable or ok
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
        state, body, written = self.body(plan, read=render)
        view = FullPlanView(on=on, source=source, state=state, written_at=written)
        if state != "ok" or not render:
            return view
        try:
            data = unpack(body, self.stores[plan.store].plan_json.max_json_size)
        except TooLarge:
            view.state = "too_large"
            return view
        except (zlib.error, ValueError) as e:
            log.warning(f"unable to read plan JSON {plan.store}/{plan.plan_id}: {e}")
            view.state = "unreadable"
            return view
        view.plan = fullplan.build(data, all_attributes)
        shown = [c for _, changes in view.plan.groups() for c in changes]
        view.more = max(0, len(shown) - MAX_CHANGES)
        view.plan.resources = shown[:MAX_CHANGES]
        return view


class TooLarge(Exception):
    pass


def inflate(body: bytes, limit: int) -> bytes:
    """Unpack gzip, refusing more than `limit` bytes."""
    unpacker = zlib.decompressobj(wbits=31)
    data = unpacker.decompress(body, limit + 1)
    if len(data) > limit or unpacker.unconsumed_tail:
        raise TooLarge()
    if not unpacker.eof:
        raise ValueError("the gzip stream is cut short")
    return data


def unpack(body: bytes, limit: int):
    return json.loads(inflate(body, limit))
