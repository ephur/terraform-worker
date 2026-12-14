"""
Admin actions on saved plans and state locks, each written to the audit log.

Operators can re-check a pending plan against its state, expire a plan past
its TTL, and discard a plan with a reason. Plans move with the worker's own
conditional writes (``tfworker.util.plan_manifest.move``), so a run taking
the plan at the same moment wins or loses cleanly, and the move lands in the
manifest's history with who made it and why.

A state lock can be force-unlocked only when it is provably dead: its
holder's worker lease stopped beating, or it has no lease and is older than
``lock_stale_after``. The lock is read again from the store, never judged
from the projection, and deleted only if it is still the same object. The
group's ``force_unlock`` policy says whether operators or only admins may do
it, and the caller must type the definition's name.

The console writes only plan manifests and their index entries under
``_tfworker/``, the retired plan's file and log, the ``.tflock`` object and
the dead holder's lease object. State is read only to re-check a plan.

Every attempt is audited: done, unchanged, refused, forbidden or failed.
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import botocore.exceptions
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from tfworker.backends.lock import LockInfo, WorkerLease
from tfworker.exceptions import BackendError
from tfworker.report import PlanManifest
from tfworker.report.ulid import new_ulid
from tfworker.util.plan_manifest import S3ManifestStore, move

from . import db, triggers
from .auth import Principal
from .groups import Groups
from .logs import describe, failure
from .plans import project as project_plan
from .reconcile import LEASE_SUFFIX, LOCK_SUFFIX, MISSING, STATE_FILE
from .reconcile import client_error_code as _code
from .stores import StoreConfig

log = logging.getLogger(__name__)

PLAN_ACTIONS = ("recheck", "expire", "discard")
CONFLICT = ("PreconditionFailed", "412", "ConditionalRequestConflict", "409")
CLIENT_ERRORS = (
    BackendError,
    botocore.exceptions.ClientError,
    botocore.exceptions.BotoCoreError,
)
TEXT = 2048
# a second apply of the same plan inside this window is held back
RESEND_AFTER = timedelta(minutes=15)
# failed sends of a batch named in its outcome; the audit log has them all
FAILURES_SHOWN = 3
ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


class ActionError(Exception):
    """An action that did not happen; `status` is the HTTP status to answer."""

    status = 409
    outcome = "refused"


class NotFound(ActionError):
    status = 404


class Invalid(ActionError):
    status = 400


class Refused(ActionError):
    status = 409


class Denied(ActionError):
    status = 403
    outcome = "forbidden"


class Failed(ActionError):
    status = 502
    outcome = "failed"


def _record_key(plans: S3ManifestStore, target) -> str:
    try:
        return plans.record_key(target.definition, target.target)
    except ValueError as e:
        raise Refused(f"no plan record can be found for {target.target}: {e}") from e


@dataclass
class ActionResult:
    action: str
    # done, or unchanged when a re-check found nothing to do
    outcome: str
    message: str
    # the plan's status afterwards, for plan actions
    status: Optional[str] = None


@dataclass
class _Target:
    store: str
    deployment: str
    definition: str
    group: str
    target: str


class Actions:
    def __init__(
        self,
        stores: Dict[str, StoreConfig],
        sessions: sessionmaker,
        groups: Groups,
        stale_after: float,
        client_for: Optional[Callable[[StoreConfig], object]] = None,
        policy: Optional[triggers.Policy] = None,
        queue_client_for: Optional[Callable[[triggers.TriggerSpec], object]] = None,
    ):
        self.stores = stores
        self.sessions = sessions
        self.groups = groups
        self.stale_after = stale_after
        self._client_for = client_for or (lambda store: store.session().client("s3"))
        self.policy = policy or triggers.Policy()
        self._queue_client_for = queue_client_for

    # plans

    def plan(
        self,
        principal: Principal,
        store: str,
        plan_id: str,
        action: str,
        now: datetime,
        reason: str = "",
    ) -> ActionResult:
        if action not in PLAN_ACTIONS:
            raise NotFound(f"no plan action named {action}")
        with self.sessions() as session:
            row = session.get(db.Plan, (store, plan_id))
            target = row and self._target(store, row.deployment, row.definition)
        if row is None or not principal.allows("viewer", target.group):
            raise NotFound(f"no plan {plan_id} in {store}")
        target.target = plan_id
        reason = " ".join(reason.split())
        return self._audited(
            principal,
            f"plan.{action}",
            target,
            reason,
            now,
            lambda: self._plan(principal, target, action, reason, now),
        )

    def _plan(self, principal, target, action, reason, now) -> ActionResult:
        if not principal.allows("operator", target.group):
            raise Denied(f"this needs the operator role on {target.group}")
        if action == "discard" and not reason:
            raise Invalid("give a reason for discarding the plan")
        config = self._store(target.store)
        client = self._client_for(config)
        plans = S3ManifestStore(client, config.bucket, config.render(target.deployment))
        key = _record_key(plans, target)
        found = plans.read(key)
        if found is None or found[0] is None:
            raise Refused(f"the plan's manifest {key} is gone or unreadable")
        manifest = found[0]
        if manifest.status != "pending":
            self._project_plan(target.store, manifest)
            raise Refused(f"the plan is {manifest.status}, not pending")

        if action == "recheck":
            verdict = self._verdict(client, config, target, manifest, now)
            if verdict is None:
                return ActionResult(
                    action,
                    "unchanged",
                    "the plan still matches its state and can be applied",
                    "pending",
                )
            status, why = verdict
            note = f"re-checked by {principal.name}: {why}"
        elif action == "expire":
            why = self._past_ttl(target, manifest, now)
            if why is None:
                raise Refused(
                    "the plan is within its expiry and its group's plan TTL; "
                    "discard it instead"
                )
            status = "expired"
            note = f"expired by {principal.name}: {reason or why}"
        else:
            status = "discarded"
            note = f"discarded by {principal.name}: {reason}"

        moved = move(
            plans,
            key,
            status,
            now,
            reason=f"console: {note}",
            expect={"pending"},
            plan_id=target.target,
        )
        if moved is None:
            raise Refused("the plan changed while acting on it; reload and try again")
        message = f"the plan is now {status}: {note}"
        if self._owns(config, target, moved.plan_key, ".tfplan"):
            plans.retire(key, moved)
        else:
            # a manifest names its plan file; never delete outside the deployment
            log.warning(f"not removing {moved.plan_key}: outside {target.deployment}")
            message += f"; its plan file {moved.plan_key} was left alone"
        self._project_plan(target.store, moved)
        return ActionResult(action, "done", message, status)

    @staticmethod
    def _owns(config: StoreConfig, target, key: str, suffix: str) -> bool:
        """Whether `key` is a `suffix` object of this definition in this deployment."""
        base = f"{config.render(target.deployment)}/{target.definition}/"
        return key.startswith(base) and key.endswith(suffix) and ".." not in key

    def _past_ttl(self, target, manifest: PlanManifest, now) -> Optional[str]:
        if manifest.is_expired(now):
            return f"expired at {manifest.expires_at.isoformat()}"
        ttl = self.groups.group(target.group).plan_ttl
        if ttl is not None and manifest.storage != "preview":
            if now >= manifest.created_at + timedelta(seconds=ttl):
                return f"older than the {target.group} plan TTL"
        return None

    def _verdict(
        self, client, config: StoreConfig, target, manifest, now
    ) -> Optional[Tuple[str, str]]:
        """What a re-check finds: (status, why) to retire the plan, or None."""
        if manifest.is_expired(now):
            return "expired", f"expired at {manifest.expires_at.isoformat()}"
        # only the definition's own state, whatever the manifest says
        bucket = config.bucket
        key = f"{config.render(target.deployment)}/{target.definition}/{STATE_FILE}"
        named = manifest.state
        if named is not None and (
            named.state_key != key or (named.bucket or bucket) != bucket
        ):
            raise Refused(
                f"the manifest names state {named.state_key} outside "
                f"{target.deployment}; discard the plan instead"
            )
        try:
            head = client.head_object(Bucket=bucket, Key=key)
        except botocore.exceptions.ClientError as e:
            if _code(e) not in MISSING:
                raise
            if manifest.base_lineage:
                return "stale", "its state no longer exists"
            return None
        version = head.get("VersionId")
        if manifest.base_state_version_id and version == manifest.base_state_version_id:
            return None
        try:
            state = json.loads(client.get_object(Bucket=bucket, Key=key)["Body"].read())
        except ValueError as e:
            raise BackendError(f"state {key} is not readable: {e}") from e
        if not isinstance(state, dict):
            raise BackendError(f"state {key} is not a terraform state")
        lineage, serial = state.get("lineage") or None, state.get("serial")
        if (lineage, serial) == (manifest.base_lineage, manifest.base_serial):
            return None
        if lineage != manifest.base_lineage:
            return "stale", "the state was replaced (its lineage changed)"
        return (
            "stale",
            f"the state moved from serial {manifest.base_serial} to {serial}",
        )

    def _project_plan(self, store: str, manifest: PlanManifest) -> None:
        """
        Show the plan's new status now rather than after the next reconcile,
        which catches up if this fails.
        """
        try:
            with self.sessions() as session:
                row = session.get(db.Plan, (store, manifest.plan_id))
                if row is not None:
                    project_plan(session, store, row.deployment, manifest)
                    session.commit()
        except SQLAlchemyError as e:
            log.warning(f"unable to project plan {manifest.plan_id} now: {describe(e)}")

    # locks

    def force_unlock(
        self,
        principal: Principal,
        store: str,
        deployment: str,
        definition: str,
        lock_id: str,
        confirm: str,
        now: datetime,
    ) -> ActionResult:
        target = self._target(store, deployment, definition)
        with self.sessions() as session:
            row = session.get(db.Lock, (store, deployment, definition))
        if row is None or not principal.allows("viewer", target.group):
            raise NotFound(f"no lock on {definition} in {store}/{deployment}")
        target.target = lock_id
        return self._audited(
            principal,
            "lock.force_unlock",
            target,
            None,
            now,
            lambda: self._force_unlock(principal, target, lock_id, confirm, now),
        )

    def _force_unlock(self, principal, target, lock_id, confirm, now) -> ActionResult:
        policy = self.groups.group(target.group)
        role = "operator" if policy.force_unlock == "operators" else "admin"
        if not principal.allows(role, target.group):
            raise Denied(
                f"force-unlocking in {target.group} needs the {role} role there"
            )
        if confirm.strip() != target.definition:
            raise Invalid(f"type {target.definition} to confirm the force-unlock")
        config = self._store(target.store)
        client = self._client_for(config)
        state_key = (
            f"{config.render(target.deployment)}/{target.definition}/{STATE_FILE}"
        )
        lock_key = state_key + LOCK_SUFFIX
        try:
            obj = client.get_object(Bucket=config.bucket, Key=lock_key)
        except botocore.exceptions.ClientError as e:
            if _code(e) not in MISSING:
                raise
            self._forget_lock(target)
            raise Refused("the lock was already released")
        try:
            lock = LockInfo.model_validate_json(obj["Body"].read())
        except ValueError as e:
            raise Refused(
                f"the lock object is not a terraform lock, so it can't be judged: {e}"
            )
        if lock.id != lock_id:
            raise Refused(
                f"the lock changed: it is now {lock.id}, held by {lock.who or 'unknown'}; "
                "reload and look again"
            )
        lease_key, lease, lease_tag = self._lease(
            client, config.bucket, state_key, lock
        )
        if lease is not None and lease.holds(lock):
            if lease.is_fresh(now):
                raise Refused(
                    f"the lock is live: its holder's lease beat at "
                    f"{lease.heartbeat_at.isoformat()}"
                )
            why = f"its holder's lease last beat at {lease.heartbeat_at.isoformat()}"
        else:
            lease = None
            if lock.age(now) <= self.stale_after:
                raise Refused(
                    "the lock may be live: it has no worker lease and is younger "
                    f"than {int(self.stale_after)}s"
                )
            why = f"it has no worker lease and was taken at {lock.created.isoformat()}"
        try:
            client.delete_object(
                Bucket=config.bucket, Key=lock_key, IfMatch=obj["ETag"]
            )
        except botocore.exceptions.ClientError as e:
            if _code(e) in CONFLICT or _code(e) in MISSING:
                raise Refused(
                    "the lock changed while removing it; reload and look again"
                )
            raise
        held = f"held by {lock.who or 'unknown'}" + (
            f" for {lock.operation}" if lock.operation else ""
        )
        message = f"removed the lock {held}: {why}"
        if lease is not None:
            # the lock is gone either way; a lease left behind is harmless
            try:
                client.delete_object(
                    Bucket=config.bucket, Key=lease_key, IfMatch=lease_tag
                )
            except CLIENT_ERRORS as e:
                log.warning(f"unable to remove the dead lease {lease_key}: {e}")
                message += f"; its dead lease could not be removed ({_describe(e)})"
        self._forget_lock(target)
        return ActionResult("force_unlock", "done", message)

    @staticmethod
    def _lease(
        client, bucket, state_key, lock
    ) -> Tuple[str, Optional[WorkerLease], Optional[str]]:
        """The holder's lease key, the lease if readable, and its ETag."""
        key = f"{state_key}{LEASE_SUFFIX}{quote(lock.host, safe='')}"
        if not lock.host:
            return key, None, None
        try:
            obj = client.get_object(Bucket=bucket, Key=key)
        except botocore.exceptions.ClientError as e:
            if _code(e) not in MISSING:
                raise
            return key, None, None
        try:
            lease = WorkerLease.model_validate_json(obj["Body"].read())
        except ValueError as e:
            log.warning(f"ignoring unreadable worker lease {key}: {e}")
            return key, None, None
        return key, lease, obj["ETag"]

    def _forget_lock(self, target: _Target) -> None:
        """Drop the lock from the projection now; the next reconcile would too."""
        try:
            with self.sessions() as session:
                row = session.get(
                    db.Lock, (target.store, target.deployment, target.definition)
                )
                if row is not None:
                    session.delete(row)
                    session.commit()
        except SQLAlchemyError as e:
            log.warning(
                f"unable to drop the lock on {target.definition} now: {describe(e)}"
            )

    # triggers

    def trigger_preview(
        self,
        principal: Principal,
        store: str,
        plan_id: str,
        action: str,
        now: datetime,
        console_url: Optional[str],
    ) -> "TriggerCheck":
        """
        What sending this trigger would do, without sending it: why it would
        be refused, or the message it would send. Reads the plan from the
        store, like the send itself.
        """
        target, _ = self._trigger_target(principal, store, plan_id, action)
        return self._prepare(
            principal, target, action, now, console_url, new_ulid(), project=False
        )

    def trigger_batch_preview(
        self,
        principal: Principal,
        plans: List[Tuple[str, str]],
        action: str,
        now: datetime,
        url_for: Callable[[str, str], Optional[str]],
    ) -> "BatchCheck":
        """
        What sending a trigger for each of `plans` (store, plan id) would do,
        without sending anything. Re-plans share one new run id.
        """
        return self._batch(principal, plans, action, now, url_for, project=False)

    def trigger_batch(
        self,
        principal: Principal,
        plans: List[Tuple[str, str]],
        action: str,
        now: datetime,
        url_for: Callable[[str, str], Optional[str]],
        expected: int,
        reason: str = "",
        digest: Optional[str] = None,
        new_run_id: Optional[str] = None,
    ) -> ActionResult:
        """
        Send a trigger for each of `plans` that passes its checks, each sent
        and audited on its own. Nothing is sent when any message can't be
        rendered, when the number that would be sent is not `expected`, or,
        given the `digest` of a preview, when the plans that would be sent
        are not the ones previewed. Re-plans use `new_run_id` when given.
        """
        batch = self._batch(
            principal, plans, action, now, url_for, project=True, new_run_id=new_run_id
        )
        label = triggers.LABELS[action].lower()
        if batch.broken:
            first = batch.broken[0]
            raise Refused(
                f"{len(batch.broken)} of the messages can't be rendered, so none "
                f"were sent; {first.target.definition} in "
                f"{first.target.deployment}: {first.refused}"
            )
        if not batch.ready:
            raise Refused(f"none of these plans can be sent a {label} now")
        if len(batch.ready) != expected:
            raise Refused(
                f"{len(batch.ready)} plans can be sent a {label} now, not the "
                f"{expected} confirmed; nothing was sent, so review them again"
            )
        if digest is not None and digest != batch.digest:
            raise Refused(
                f"the plans that can be sent a {label} now are not the ones "
                "confirmed; nothing was sent, so review them again"
            )
        sent, failed = [], []
        for check in batch.ready:
            try:
                self._audited(
                    principal,
                    f"plan.{triggers.VERBS[action]}",
                    check.target,
                    reason,
                    now,
                    lambda check=check: self._send(check),
                )
                sent.append(check)
            except (ActionError, SQLAlchemyError) as e:
                why = str(e) if isinstance(e, ActionError) else describe(e)
                failed.append(
                    f"{check.target.definition} in {check.target.deployment}: {why}"
                )
        detail = f"{label} requested for {len(sent)} of {len(batch.ready)} plans"
        if batch.skipped:
            detail += f"; {len(batch.skipped)} skipped"
        if failed:
            shown = failed[:FAILURES_SHOWN]
            detail += f"; {len(failed)} failed: " + "; ".join(shown)
            if len(failed) > len(shown):
                detail += f"; and {len(failed) - len(shown)} more"
            detail += "; see the audit log"
        if not sent:
            raise Failed(detail)
        return ActionResult(
            f"{triggers.VERBS[action]}-all", "partial" if failed else "done", detail
        )

    def _batch(self, principal, plans, action, now, url_for, project, new_run_id=None):
        if action not in triggers.ACTIONS:
            raise NotFound(f"no trigger named {action}")
        if action == "plan":
            new_run_id = new_run_id or new_ulid()
            if not ULID.match(new_run_id):
                raise Invalid(f"{new_run_id} is not a run id")
        else:
            new_run_id = None
        checks = []
        for store, plan_id in plans:
            try:
                target, _ = self._trigger_target(principal, store, plan_id, action)
            except NotFound as e:
                target = _Target(store, "", "", "", plan_id)
                checks.append(TriggerCheck(action, target, refused=str(e)))
                continue
            checks.append(
                self._prepare(
                    principal,
                    target,
                    action,
                    now,
                    url_for(store, plan_id),
                    new_run_id or new_ulid(),
                    project,
                )
            )
        return BatchCheck(action, checks, new_run_id)

    def _prepare(
        self, principal, target, action, now, console_url, new_run_id, project
    ):
        """The checked and rendered trigger for one plan, or why it can't be sent."""
        try:
            spec, manifest = self._trigger_check(
                principal, target, action, now, project
            )
        except ActionError as e:
            return TriggerCheck(action, target, refused=str(e), error=e)
        except CLIENT_ERRORS as e:
            log.warning(f"checking {action} of {target.target} failed: {e}")
            error = Failed(f"the store could not be read: {_describe(e)}")
            return TriggerCheck(action, target, refused=str(error), error=error)
        context = build_message_variables(
            action, target, manifest, principal, console_url, new_run_id, new_ulid()
        )
        try:
            message = triggers.render_message(action, spec, context)
        except triggers.TemplateError as e:
            error = Refused(f"the message can't be rendered: {e}")
            return TriggerCheck(
                action, target, refused=str(error), error=error, broken=True
            )
        return TriggerCheck(
            action,
            target,
            message=message,
            queue=spec.queue_url,
            spec=spec,
            status=manifest.status,
            new_run_id=new_run_id if action == "plan" else None,
        )

    def trigger(
        self,
        principal: Principal,
        store: str,
        plan_id: str,
        action: str,
        now: datetime,
        console_url: Optional[str],
        new_run_id: Optional[str] = None,
    ) -> ActionResult:
        """Send an apply or re-plan message for one plan's definition; audited."""
        target, _ = self._trigger_target(principal, store, plan_id, action)
        return self._audited(
            principal,
            f"plan.{triggers.VERBS[action]}",
            target,
            "",
            now,
            lambda: self._trigger(
                principal, target, action, now, console_url, new_run_id or new_ulid()
            ),
        )

    def _trigger_target(self, principal, store, plan_id, action):
        if action not in triggers.ACTIONS:
            raise NotFound(f"no trigger named {action}")
        with self.sessions() as session:
            row = session.get(db.Plan, (store, plan_id))
            target = row and self._target(store, row.deployment, row.definition)
        if row is None or not principal.allows("viewer", target.group):
            raise NotFound(f"no plan {plan_id} in {store}")
        target.target = plan_id
        return target, row

    def _trigger_check(self, principal, target, action, now, project=True):
        """The trigger's spec and the plan's manifest, or why it can't be sent."""
        why = self.policy.denied(
            principal,
            action,
            target.store,
            target.deployment,
            target.definition,
            target.group,
        )
        if why:
            raise Denied(why)
        config = self._store(target.store)
        spec = config.triggers.spec(action)
        if spec is None:
            raise Refused(
                f"no {triggers.LABELS[action].lower()} trigger is configured for "
                f"store {target.store}"
            )
        client = self._client_for(config)
        plans = S3ManifestStore(client, config.bucket, config.render(target.deployment))
        found = plans.read(_record_key(plans, target))
        if found is None or found[0] is None:
            raise Refused("the plan's manifest is gone or unreadable")
        manifest = found[0]
        if action == "apply":
            self._check_apply(client, config, plans, target, manifest, now, project)
        recent = self._recent(target, action, now)
        if recent:
            raise Refused(recent)
        return spec, manifest

    def _check_apply(self, client, config, plans, target, manifest, now, project):
        if manifest.status != "pending":
            if project:
                self._project_plan(target.store, manifest)
            raise Refused(f"the plan is {manifest.status}, not pending")
        if manifest.storage != "backend":
            raise Refused(f"the plan is kept {manifest.storage}, not in the backend")
        expired_reason = self._past_ttl(target, manifest, now)
        if expired_reason:
            raise Refused(f"the plan is {expired_reason}")
        newer_plan_id = self._newer_pending(plans, target, manifest, now)
        if newer_plan_id:
            raise Refused(f"superseded by the newer pending plan {newer_plan_id}")
        verdict = self._verdict(client, config, target, manifest, now)
        if verdict is not None:
            status, reason = verdict
            raise Refused(f"the plan is {status}: {reason}")

    @staticmethod
    def _newer_pending(plans, target, manifest, now) -> Optional[str]:
        """A newer plan for the definition that could be applied, read from the store."""
        newer = []
        for key in plans.keys_for(target.definition, prune=False):
            found = plans.read(key)
            other = found and found[0]
            if (
                other is None
                or other.plan_id == manifest.plan_id
                or other.status != "pending"
                or other.storage == "preview"
                or other.is_expired(now)
                or other.created_at <= manifest.created_at
            ):
                continue
            newer.append(other)
        return max(newer, key=lambda m: m.created_at).plan_id if newer else None

    def _recent(self, target, action, now) -> Optional[str]:
        """Why a second apply or re-plan of the same plan is held back, if one was sent recently."""
        with self.sessions() as session:
            entry_id = session.scalar(
                select(db.AuditEntry.id)
                .where(
                    db.AuditEntry.action == f"plan.{triggers.VERBS[action]}",
                    # a send still in flight counts; this request's own entry is at `now`
                    or_(
                        db.AuditEntry.outcome == "done",
                        and_(
                            db.AuditEntry.outcome == "started", db.AuditEntry.at < now
                        ),
                    ),
                    db.AuditEntry.store == target.store,
                    db.AuditEntry.target == target.target,
                    db.AuditEntry.at >= now - RESEND_AFTER,
                )
                .order_by(db.AuditEntry.id.desc())
                .limit(1)
            )
            entry = entry_id and session.get(db.AuditEntry, entry_id)
        if not entry:
            return None
        return (
            f"{entry.actor} asked for this {triggers.LABELS[action].lower()} at "
            f"{entry.at:%Y-%m-%d %H:%M} UTC; "
            "wait for that run, or try again after "
            f"{int(RESEND_AFTER.total_seconds() // 60)} minutes"
        )

    def _trigger(self, principal, target, action, now, console_url, new_run_id):
        check = self._prepare(
            principal, target, action, now, console_url, new_run_id, project=True
        )
        if check.error:
            raise check.error
        return self._send(check)

    def _send(self, check: "TriggerCheck") -> ActionResult:
        target, action = check.target, check.action
        try:
            message_id = triggers.send(
                check.spec, check.message, self._queue_client_for
            )
        except CLIENT_ERRORS as e:
            raise Failed(f"the message could not be sent: {_describe(e)}") from e
        label = triggers.LABELS[action].lower()
        detail = f"{label} requested for {target.definition} in {target.deployment}"
        return ActionResult(
            triggers.VERBS[action],
            "done",
            f"{detail}; sent to {check.queue} as message {message_id}",
            check.status,
        )

    # shared

    def _target(self, store: str, deployment: str, definition: str) -> _Target:
        return _Target(
            store, deployment, definition, self.groups.of(store, deployment), ""
        )

    def _store(self, name: str) -> StoreConfig:
        config = self.stores.get(name)
        if config is None:
            raise Refused(f"store {name} is not configured, so it can't be changed")
        return config

    def _audited(self, principal, action, target, reason, now, act) -> ActionResult:
        """
        Run an action between two audit writes: the entry is recorded as
        started before the store is touched, so an action that happens is
        never missing from the log, and then given its outcome.
        """
        entry = self._audit_start(principal, action, target, reason, now)
        try:
            result = act()
        except ActionError as e:
            self._audit_end(entry, e.outcome, str(e))
            raise
        except CLIENT_ERRORS as e:
            log.warning(f"{action} on {target.target} failed: {e}")
            message = f"the store could not be changed: {_describe(e)}"
            self._audit_end(entry, "failed", message)
            raise Failed(message) from e
        except Exception as e:
            failure(log, f"{action} on {target.target} failed", e)
            message = f"the action failed: {e.__class__.__name__}"
            self._audit_end(entry, "failed", message)
            raise Failed(message) from e
        self._audit_end(entry, result.outcome, result.message)
        return result

    def _audit_start(self, principal, action, target, reason, now) -> int:
        with self.sessions() as session:
            entry = db.AuditEntry(
                at=now,
                actor=principal.name[:255],
                actor_kind=principal.kind,
                action=action,
                store=target.store[:128],
                deployment=target.deployment[:255],
                definition=target.definition[:255],
                group_name=target.group[:64],
                target=target.target[:255],
                outcome="started",
                reason=(reason or None) and reason[:TEXT],
            )
            session.add(entry)
            session.commit()
            return entry.id

    def _audit_end(self, entry: int, outcome: str, detail: str) -> None:
        with self.sessions() as session:
            row = session.get(db.AuditEntry, entry)
            row.outcome = outcome
            row.detail = detail[:TEXT]
            session.commit()


@dataclass
class TriggerCheck:
    """A trigger's preview: why it would be refused, or what it would send."""

    action: str
    target: _Target
    refused: Optional[str] = None
    message: Optional[triggers.Rendered] = None
    queue: Optional[str] = None
    error: Optional[ActionError] = None
    # the message could not be rendered, which blocks a whole batch
    broken: bool = False
    spec: Optional[triggers.TriggerSpec] = None
    status: Optional[str] = None
    new_run_id: Optional[str] = None


@dataclass
class BatchCheck:
    """Triggers for several plans: each one's check, and the re-plans' shared run id."""

    action: str
    checks: List[TriggerCheck]
    new_run_id: Optional[str] = None

    @property
    def ready(self) -> List[TriggerCheck]:
        return [c for c in self.checks if c.message is not None]

    @property
    def skipped(self) -> List[TriggerCheck]:
        return [c for c in self.checks if c.message is None]

    @property
    def broken(self) -> List[TriggerCheck]:
        return [c for c in self.checks if c.broken]

    @property
    def digest(self) -> str:
        """Names the set of plans that would be sent, to confirm exactly those."""
        keys = sorted(f"{c.target.store}\n{c.target.target}" for c in self.ready)
        return hashlib.sha256("\n\n".join(keys).encode()).hexdigest()[:20]


def build_message_variables(
    action: str,
    target: _Target,
    manifest: PlanManifest,
    principal: Principal,
    console_url: Optional[str],
    new_run_id: str,
    event_id: str,
) -> Dict[str, object]:
    """The variables a trigger message is rendered with; see triggers.VARIABLES."""
    provenance = manifest.provenance
    repo = provenance.repository
    return {
        "action": action,
        "deployment": target.deployment,
        "definition": target.definition,
        "store": target.store,
        "run_id": manifest.run_id,
        "plan_id": manifest.plan_id,
        "new_run_id": new_run_id if action == "plan" else None,
        "event_id": event_id,
        "console_url": console_url,
        "user": principal.name,
        "commit": repo.sha if repo else None,
        "branch": repo.branch if repo else None,
        "labels": dict(provenance.labels),
        "metadata": dict(getattr(provenance, "metadata", None) or {}),
        "plan_created_at": manifest.created_at.isoformat(),
        "plan_expires_at": (
            manifest.expires_at.isoformat() if manifest.expires_at else None
        ),
    }


def _describe(error: Exception) -> str:
    if isinstance(error, botocore.exceptions.ClientError):
        return f"{_code(error)}: {error}"
    return str(error)
