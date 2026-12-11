"""
Read-only views over the projection.

Each function takes a session and a `Scope` and returns the API's response
models, which the JSON API serves as they are and the screens render.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Literal, Optional, Set, Tuple

import re2
from pydantic import BaseModel
from sqlalchemy import and_, exists, false, func, or_, select, tuple_, union
from sqlalchemy.orm import Session, aliased, defer
from tfworker.backends.lock import LockInfo, WorkerLease
from tfworker.report.plan_json import decode

from . import db, fullplan
from .groups import Groups
from .plans import ACTIONS, action_of
from .stores import StoreConfig

log = logging.getLogger(__name__)

Health = Literal["failing", "changes", "locked", "unreported", "ok"]
# exceptions first, in this order
HEALTH_ORDER: Dict[str, int] = {
    "failing": 0,
    "changes": 1,
    "locked": 2,
    "unreported": 3,
    "ok": 4,
}
# counted, but not listed with the exceptions: a fleet adopting the console
# can hold many state files the worker has not reported on yet
QUIET = {"unreported", "ok"}


@dataclass
class Scope:
    """
    Narrows every view to some stores, deployments and groups; empty means all.

    Groups filter in SQL on each deployment's stored group, so a scope works
    the same however many deployments a group holds. ``resolver`` places
    deployments in groups for display and policy.
    """

    stores: List[str] = field(default_factory=list)
    deployments: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=list)
    resolver: Groups = field(default_factory=Groups)
    # the groups the caller may see; None means every group
    allowed: Optional[Set[str]] = None
    # a regular expression on definition names, and the names it matched
    definition_pattern: Optional[str] = None
    definition_names: Optional[Set[str]] = None
    definition_error: Optional[str] = None

    @property
    def wanted(self) -> Optional[List[str]]:
        """The groups to filter to, None for no group filter."""
        if self.allowed is None:
            return self.groups or None
        return [
            name
            for name in (self.groups or sorted(self.allowed))
            if name in self.allowed
        ]

    def where(self, model, deployment=None):
        deployment = deployment if deployment is not None else model.deployment
        clauses = []
        if self.stores:
            clauses.append(model.store.in_(self.stores))
        if self.deployments:
            clauses.append(deployment.in_(self.deployments))
        if self.definition_names is not None:
            clauses.append(self._definitions(model, deployment))
        wanted = self.wanted
        if wanted is not None:
            if not wanted:
                clauses.append(false())
            elif model is db.Deployment:
                clauses.append(db.Deployment.group_name.in_(wanted))
            else:
                members = select(db.Deployment.store, db.Deployment.name).where(
                    db.Deployment.group_name.in_(wanted)
                )
                clauses.append(tuple_(model.store, deployment).in_(members))
        return clauses

    def group(self, store: str, deployment: str) -> str:
        return self.resolver.of(store, deployment)

    def _definitions(self, model, deployment):
        names = sorted(self.definition_names or ())
        if not names:
            return false()
        if model is db.Definition:
            return db.Definition.name.in_(names)
        if model is db.Deployment:
            return or_(
                exists().where(
                    db.Definition.store == model.store,
                    db.Definition.deployment == deployment,
                    db.Definition.name.in_(names),
                ),
                exists().where(
                    db.Status.store == model.store,
                    db.Status.deployment == deployment,
                    db.Status.definition.in_(names),
                ),
            )
        if model is db.Run:
            part = aliased(db.RunDefinition)
            return exists().where(
                part.store == model.store,
                part.record_id == model.record_id,
                part.definition.in_(names),
            )
        return model.definition.in_(names)

    def match_definitions(self, session: Session) -> None:
        """Resolves ``definition_pattern`` to the definition names it matches."""
        if not self.definition_pattern:
            return
        # RE2 matches in linear time, so no pattern can stall the console
        options = re2.Options()
        options.log_errors = False
        try:
            pattern = re2.compile(self.definition_pattern, options=options)
        except re2.error as error:
            reason = error.args[0] if error.args else error
            if isinstance(reason, bytes):
                reason = reason.decode(errors="replace")
            self.definition_error = str(reason)
            self.definition_names = set()
            return
        known = union(
            select(db.Definition.name),
            select(db.Status.definition),
            select(db.AuditEntry.definition),
        )
        self.definition_names = {
            name for name in session.scalars(known) if pattern.search(name)
        }


class Event(BaseModel):
    run_id: str
    at: datetime
    status: Optional[str] = None
    add: int = 0
    change: int = 0
    destroy: int = 0
    outputs: int = 0
    reason: Optional[str] = None


class DefinitionHealth(BaseModel):
    store: str
    deployment: str
    group: str
    definition: str
    health: Health
    last_plan: Optional[Event] = None
    last_apply: Optional[Event] = None
    last_failure: Optional[Event] = None
    pending_plan: Optional[Event] = None
    # every plan that could be applied now; more than one are siblings
    pending_count: int = 0
    locked: bool = False
    # every pending plan it has changes outputs and no resources
    outputs_only: bool = False


class GroupView(BaseModel):
    name: str
    plan_ttl: Optional[float] = None
    force_unlock: Literal["operators", "admins"]
    deployments: List[str]
    counts: Dict[str, int]


class Fleet(BaseModel):
    counts: Dict[str, int]
    exceptions: List[DefinitionHealth]


class DeploymentSummary(BaseModel):
    store: str
    group: str
    # the prefix segment, which identifies the deployment
    deployment: str
    # the name its newest run record gives, when that differs
    record_name: Optional[str] = None
    prefix: str
    last_seen: datetime
    definitions: int
    counts: Dict[str, int]


class LockView(BaseModel):
    store: str
    deployment: str
    group: str
    definition: str
    lock_id: str
    who: str
    operation: str
    created: datetime
    age_seconds: float
    state: Literal["live", "stale"]
    lease: Optional[dict] = None
    # the state is judged as of the last reconcile that saw the lock
    observed_at: datetime
    observed_seconds_ago: float
    # who the group's policy lets force-unlock it
    force_unlock: Literal["operators", "admins"]


class PlanView(BaseModel):
    store: str
    deployment: str
    group: str
    definition: str
    plan_id: str
    run_id: str
    status: str
    storage: str
    destroy: bool
    created_at: datetime
    expires_at: Optional[datetime] = None
    # pending past the manifest's expiry; the worker will refuse to apply it
    expired: bool = False
    # when the plan passes its group's plan TTL, and whether it has; the
    # worker still applies it, so it stays pending and is flagged for cleanup
    ttl_expires_at: Optional[datetime] = None
    over_ttl: bool = False
    add: int = 0
    change: int = 0
    destroy_count: int = 0
    import_count: int = 0
    resource_count: int = 0
    # changes no resources, so only outputs
    outputs_only: bool = False
    base_serial: Optional[int] = None
    # other plans pending for the same definition and deployment; applying
    # any one of them makes the rest stale
    siblings: int = 0
    # addresses that matched a search, when the list was searched
    matched: List[str] = []


class PlanPage(BaseModel):
    """One page of plans, with counts over everything the status matched."""

    total: int
    plans: List[PlanView]
    pending: int
    with_siblings: int
    over_ttl: int
    with_deletes: int
    outputs_only: int = 0
    # plans on the whole list by store and deployment, for group headings
    by_deployment: Dict[str, int]


class ResourceChangeView(BaseModel):
    address: str
    actions: List[str]
    importing: bool = False


class OutputChangeView(BaseModel):
    name: str
    actions: List[str]


class ChangePreview(BaseModel):
    resources: List[ResourceChangeView]
    outputs: List[OutputChangeView]


class ResourceGroup(BaseModel):
    action: str
    total: int
    resources: List[ResourceChangeView]


class PlanCheck(BaseModel):
    at: datetime
    actor: str
    outcome: str
    detail: Optional[str] = None


class ApplyOutcome(BaseModel):
    status: str
    at: datetime
    run_id: Optional[str] = None
    reason: Optional[str] = None
    # the first error the applying run recorded for this definition
    error: Optional[str] = None


class PlanDetail(BaseModel):
    plan: PlanView
    base_lineage: Optional[str] = None
    base_state_version_id: Optional[str] = None
    plan_key: str
    sha256: str
    size: int
    provenance: dict
    history: List[dict]
    changes: List[ResourceGroup]
    # names and actions only; output values are never recorded
    outputs: List[OutputChangeView] = []
    output_count: int = 0
    # whether any group was cut short at the cap
    truncated: bool = False
    siblings: List[PlanView]
    last_check: Optional[PlanCheck] = None
    run: Optional["RunView"] = None
    module_sources: List[dict] = []
    # "run" for a manifest from a worker that did not record module sources
    modules_from: Literal["manifest", "run", "none"] = "none"
    local_modules: bool = False
    apply: Optional[ApplyOutcome] = None


class RunView(BaseModel):
    store: str
    deployment: str
    group: str
    record_id: str
    run_id: str
    status: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    actions: List[str]
    definitions: List[str]


RunOutcome = Literal[
    "failed",
    "applied",
    "destroyed",
    "changes",
    "no_changes",
    "skipped",
    "succeeded",
    "unknown",
]


class DefinitionRunView(RunView):
    """A run as one definition saw it."""

    outcome: RunOutcome
    # the plan's counts; None when the record has no change summary
    add: Optional[int] = None
    change: Optional[int] = None
    destroy: Optional[int] = None
    imports: Optional[int] = None
    outputs: Optional[int] = None
    # the first failed phase's reason
    reason: Optional[str] = None
    # the plan this record saved for the definition
    plan_id: Optional[str] = None


PlanDetail.model_rebuild()


class DefinitionDeployment(BaseModel):
    health: DefinitionHealth
    # the newest of pending_plans
    pending_plan: Optional[PlanView] = None
    pending_plans: List[PlanView] = []
    # the newest plan of any status, when none is pending, to re-plan from
    latest_plan: Optional[PlanView] = None
    # the riskiest changes of the newest pending plan
    preview: List[ResourceChangeView] = []
    lock: Optional[LockView] = None
    recent_runs: List[DefinitionRunView]


class DefinitionView(BaseModel):
    definition: str
    deployments: List[DefinitionDeployment]


class RunPlan(BaseModel):
    plan: PlanView
    # a newer plan for the definition and deployment could be applied instead
    newer: bool = False


class RunPlans(BaseModel):
    """The plans a run id made, across the deployments and stores it touched."""

    run_id: str
    planned_at: datetime
    plans: List[RunPlan]
    stores: List[str]
    deployments: List[str]
    commit: Optional[str] = None
    branch: Optional[str] = None
    labels: Dict[str, str] = {}
    metadata: Dict[str, object] = {}


class TimelineEntry(BaseModel):
    at: datetime
    store: str
    deployment: str
    kind: Literal["phase", "plan"]
    run_id: Optional[str] = None
    action: str
    status: str
    detail: Optional[str] = None


def _event(data: Optional[dict]) -> Optional[Event]:
    if not data:
        return None
    changes = data.get("changes") or {}
    return Event(
        run_id=data["run_id"],
        at=data["at"],
        status=data.get("status"),
        add=changes.get("add", 0),
        change=changes.get("change", 0),
        destroy=changes.get("destroy", 0),
        outputs=changes.get("output_changes", 0),
        reason=data.get("reason"),
    )


def _failing(body: dict) -> bool:
    """
    Whether the newest failure is newer than every success since.

    The worker records every apply in last_apply whatever its outcome, so a
    failed apply is both the last apply and the last failure; only a newer
    succeeded plan or apply clears the failure.
    """
    failure = _event(body.get("last_failure"))
    if failure is None:
        return False
    successes = [
        event.at
        for event in (_event(body.get("last_apply")), _event(body.get("last_plan")))
        if event is not None and event.status == "succeeded"
    ]
    return not successes or failure.at >= max(successes)


RESOURCE_COUNTS = ("add", "change", "destroy", "import")


def _unapplied_changes(
    body: dict, counts=RESOURCE_COUNTS + ("output_changes",)
) -> bool:
    """
    Whether the newest succeeded plan found changes of the kinds in `counts`
    and no apply has succeeded since.
    """
    plan = body.get("last_plan") or {}
    if plan.get("status") != "succeeded":
        return False
    changes = plan.get("changes") or {}
    if not any(changes.get(k, 0) for k in counts):
        return False
    apply = _event(body.get("last_apply"))
    planned = _event(plan)
    return not (
        apply is not None and apply.status == "succeeded" and apply.at >= planned.at
    )


def _health(body: dict, locked: bool, pending: bool, has_state: bool = True) -> Health:
    if _failing(body):
        return "failing"
    if pending or _unapplied_changes(body):
        return "changes"
    if locked:
        return "locked"
    # a state file with no status snapshot: the worker has never reported on
    # it, because reporting is off or no configuration runs it any more
    if not body and has_state:
        return "unreported"
    return "ok"


def _pending_where(scope: Scope) -> list:
    """Saved plans that are pending, previews left out."""
    return [
        db.Plan.status == "pending",
        or_(db.Plan.storage.is_(None), db.Plan.storage != "preview"),
        *scope.where(db.Plan),
    ]


def _pending_query(scope: Scope):
    """Saved plans that are pending, previews left out, oldest first."""
    return (
        select(db.Plan)
        .options(defer(db.Plan.body))
        .where(*_pending_where(scope))
        .order_by(db.Plan.created_at, db.Plan.plan_id)
    )


def _pending_plans(session: Session, scope: Scope, now: datetime) -> dict:
    """
    The unexpired pending plans by definition, newest last.
    """
    found: Dict[Tuple[str, str, str], List[db.Plan]] = defaultdict(list)
    for row in session.scalars(_pending_query(scope)):
        if not _plan_expired(row, now):
            found[(row.store, row.deployment, row.definition)].append(row)
    return found


def _plan_event(body: dict, plan: "db.Plan") -> Event:
    """
    A pending plan as an event: the status snapshot's when it names one, or
    else from the plan's own manifest, which is what made it pending.
    """
    recorded = _event(body.get("pending_plan"))
    if recorded is not None:
        return recorded
    return Event(
        run_id=plan.run_id or plan.plan_id,
        at=plan.created_at,
        status="pending",
        add=plan.add_count,
        change=plan.change_count,
        destroy=plan.destroy_count,
    )


def _healths(session: Session, scope: Scope, now: datetime) -> List[DefinitionHealth]:
    locks = {
        (row.store, row.deployment, row.definition)
        for row in session.scalars(select(db.Lock).where(*scope.where(db.Lock)))
    }
    pending = _pending_plans(session, scope, now)
    statuses = {
        (row.store, row.deployment, row.definition): row.body
        for row in session.scalars(select(db.Status).where(*scope.where(db.Status)))
    }
    # the definitions whose state file was last seen; a row from run records
    # alone, or whose state is gone, has nothing to be unreported about
    state = {}
    for row in session.scalars(
        select(db.Definition).where(*scope.where(db.Definition))
    ):
        state[(row.store, row.deployment, row.name)] = row.state_key is not None
    keys = set(state) | set(statuses)
    healths = []
    for key in keys:
        store, deployment, name = key
        body = statuses.get(key, {})
        health = _health(body, key in locks, key in pending, state.get(key, False))
        healths.append(
            DefinitionHealth(
                store=store,
                deployment=deployment,
                group=scope.group(store, deployment),
                definition=name,
                health=health,
                last_plan=_event(body.get("last_plan")),
                last_apply=_event(body.get("last_apply")),
                last_failure=_event(body.get("last_failure")),
                pending_plan=(
                    _plan_event(body, pending[key][-1]) if key in pending else None
                ),
                pending_count=len(pending.get(key, [])),
                locked=key in locks,
                outputs_only=health == "changes"
                and _outputs_only_health(body, pending.get(key, [])),
            )
        )
    return sorted(
        healths,
        key=lambda h: (
            HEALTH_ORDER[h.health],
            scope.resolver.rank(h.group),
            h.store,
            h.deployment,
            h.definition,
        ),
    )


def _count(healths: List[DefinitionHealth]) -> Dict[str, int]:
    counts = {health: 0 for health in HEALTH_ORDER}
    for item in healths:
        counts[item.health] += 1
    return counts


def definition_healths(
    session: Session, scope: Scope, now: datetime
) -> List[DefinitionHealth]:
    """Every definition in scope with its health, worst first."""
    return _healths(session, scope, now)


def count_healths(items: List[DefinitionHealth]) -> Dict[str, int]:
    """How many of the definitions are in each health, every health listed."""
    return _count(items)


def fleet(
    session: Session, scope: Scope, now: datetime, unreported: bool = False
) -> Fleet:
    """
    Counts for every definition, and the ones that need attention. Unreported
    definitions are listed only when asked for, since a fleet adopting run
    reporting can have hundreds of them.
    """
    healths = _healths(session, scope, now)
    quiet = QUIET - {"unreported"} if unreported else QUIET
    return Fleet(
        counts=_count(healths),
        exceptions=[h for h in healths if h.health not in quiet],
    )


def deployments(
    session: Session,
    scope: Scope,
    now: datetime,
    healths: Optional[List[DefinitionHealth]] = None,
) -> List[DeploymentSummary]:
    """Every deployment in scope with its health counts; ``healths`` reuses a
    `definition_healths` result for the same scope and time."""
    if healths is None:
        healths = _healths(session, scope, now)
    by_deployment: Dict[Tuple[str, str], List[DefinitionHealth]] = defaultdict(list)
    for item in healths:
        by_deployment[(item.store, item.deployment)].append(item)
    query = select(db.Deployment).where(*scope.where(db.Deployment, db.Deployment.name))
    result = []
    for row in session.scalars(query):
        items = by_deployment[(row.store, row.name)]
        result.append(
            DeploymentSummary(
                store=row.store,
                group=scope.group(row.store, row.name),
                deployment=row.name,
                record_name=row.record_name,
                prefix=row.prefix,
                last_seen=row.last_seen,
                definitions=len(items),
                counts=_count(items),
            )
        )
    result.sort(key=lambda d: (scope.resolver.rank(d.group), d.store, d.deployment))
    return result


def groups(session: Session, scope: Scope, now: datetime) -> List[GroupView]:
    """Every group in sort order with its policy, members and health counts."""
    # a group scope picks which groups are listed; each lists all its members
    unscoped = replace(scope, groups=[])
    members: Dict[str, List[DeploymentSummary]] = defaultdict(list)
    for summary in deployments(session, unscoped, now):
        members[summary.group].append(summary)
    result = []
    for name in scope.resolver.names:
        if scope.groups and name not in scope.groups:
            continue
        if scope.allowed is not None and name not in scope.allowed:
            continue
        group = scope.resolver.group(name)
        counts = {health: 0 for health in HEALTH_ORDER}
        for summary in members[name]:
            for health, n in summary.counts.items():
                counts[health] += n
        result.append(
            GroupView(
                name=name,
                plan_ttl=group.plan_ttl,
                force_unlock=group.force_unlock,
                deployments=[f"{d.store}/{d.deployment}" for d in members[name]],
                counts=counts,
            )
        )
    return result


def _lock_view(
    row: db.Lock, now: datetime, stale_after: float, scope: Scope
) -> LockView:
    """
    Judge the lock as it was observed: the lease is a snapshot from the last
    reconcile, so comparing it with the time of the request would call every
    healthy lock stale once the snapshot ages past the freshness window.
    """
    lock = LockInfo(
        ID=row.lock_id, Operation=row.operation, Who=row.who, Created=row.created
    )
    seen = row.observed_at
    state = "live"
    lease = WorkerLease.model_validate(row.lease) if row.lease else None
    if lease is not None and lease.holds(lock):
        if not lease.is_fresh(seen):
            state = "stale"
    elif lock.age(seen) > stale_after:
        state = "stale"
    policy = scope.resolver.policy(row.store, row.deployment)
    return LockView(
        store=row.store,
        deployment=row.deployment,
        group=policy.name,
        force_unlock=policy.force_unlock,
        definition=row.definition,
        lock_id=row.lock_id,
        who=row.who,
        operation=row.operation,
        created=lock.created,
        age_seconds=round(max(lock.age(now), 0), 1),
        state=state,
        lease=row.lease,
        observed_at=seen,
        observed_seconds_ago=round(max((now - seen).total_seconds(), 0), 1),
    )


def locks(
    session: Session,
    scope: Scope,
    now: datetime,
    stale_after: float,
    state: Optional[str] = None,
) -> List[LockView]:
    rows = session.scalars(select(db.Lock).where(*scope.where(db.Lock)))
    views = [
        _lock_view(row, now, stale_after, scope)
        for row in sorted(rows, key=lambda row: row.created)
    ]
    return [view for view in views if not state or view.state == state]


def _plan_expired(row: db.Plan, now: datetime) -> bool:
    """Pending past the manifest's own expiry, so the worker will refuse it."""
    return (
        row.status == "pending" and row.expires_at is not None and now >= row.expires_at
    )


def _ttl_expires(row: db.Plan, scope: Scope) -> Optional[datetime]:
    """When a saved plan passes its group's plan TTL; previews have none."""
    policy = scope.resolver.policy(row.store, row.deployment)
    if policy.plan_ttl is None or row.storage == "preview":
        return None
    return row.created_at + timedelta(seconds=policy.plan_ttl)


def _outputs_only_health(body: dict, pending: List[db.Plan]) -> bool:
    """
    Whether every change a definition has waiting is to outputs: its pending
    plans change no resources, and neither does a newer unsaved plan.
    """
    if _unapplied_changes(body, RESOURCE_COUNTS):
        return False
    if pending:
        return all(_changes_outputs_only(row) for row in pending)
    return _unapplied_changes(body, ("output_changes",))


def _changes_outputs_only(row: db.Plan) -> bool:
    """A saved plan that changes no resources changes only outputs."""
    return not (
        row.destroy
        or row.resource_count
        or row.add_count
        or row.change_count
        or row.destroy_count
        or row.import_count
    )


def _outputs_only():
    """SQL for `_changes_outputs_only`."""
    return and_(
        db.Plan.destroy.is_(False),
        db.Plan.resource_count == 0,
        db.Plan.add_count == 0,
        db.Plan.change_count == 0,
        db.Plan.destroy_count == 0,
        db.Plan.import_count == 0,
    )


def _plan_view(
    row: db.Plan, now: datetime, scope: Scope, siblings: int = 0
) -> PlanView:
    ttl_expires_at = _ttl_expires(row, scope)
    return PlanView(
        store=row.store,
        deployment=row.deployment,
        group=scope.group(row.store, row.deployment),
        definition=row.definition,
        plan_id=row.plan_id,
        run_id=row.run_id or "",
        status=row.status,
        storage=row.storage or "backend",
        destroy=row.destroy,
        created_at=row.created_at,
        expires_at=row.expires_at,
        expired=_plan_expired(row, now),
        ttl_expires_at=ttl_expires_at,
        over_ttl=row.status == "pending"
        and ttl_expires_at is not None
        and now >= ttl_expires_at,
        add=row.add_count,
        change=row.change_count,
        destroy_count=row.destroy_count,
        import_count=row.import_count,
        resource_count=row.resource_count,
        outputs_only=_changes_outputs_only(row),
        base_serial=row.base_serial,
        siblings=siblings,
    )


def _applicable(now: datetime) -> list:
    """Clauses for plans a run could apply now: pending, saved, unexpired."""
    return [
        db.Plan.status == "pending",
        or_(db.Plan.storage.is_(None), db.Plan.storage != "preview"),
        or_(db.Plan.expires_at.is_(None), db.Plan.expires_at > now),
    ]


def _sibling_counts(
    session: Session,
    scope: Scope,
    now: datetime,
    keys: Optional[Iterable[Tuple[str, str, str]]] = None,
) -> Dict:
    """How many applicable plans each definition in each deployment has."""
    key = tuple_(db.Plan.store, db.Plan.deployment, db.Plan.definition)
    query = (
        select(db.Plan.store, db.Plan.deployment, db.Plan.definition, func.count())
        .where(*_applicable(now), *scope.where(db.Plan))
        .group_by(db.Plan.store, db.Plan.deployment, db.Plan.definition)
    )
    if keys is not None:
        keys = list(set(keys))
        if not keys:
            return {}
        query = query.where(key.in_(keys))
    return {(s, d, n): count for s, d, n, count in session.execute(query)}


def _siblings(row: db.Plan, counts: Dict, now: datetime) -> int:
    if row.status != "pending" or row.storage == "preview" or _plan_expired(row, now):
        return 0
    return max(counts.get((row.store, row.deployment, row.definition), 1) - 1, 0)


def _with_siblings(now: datetime, scope: Scope):
    """Applicable plans whose definition has more than one applicable plan."""
    crowded = (
        select(db.Plan.store, db.Plan.deployment, db.Plan.definition)
        .where(*_applicable(now), *scope.where(db.Plan))
        .group_by(db.Plan.store, db.Plan.deployment, db.Plan.definition)
        .having(func.count() > 1)
    )
    return and_(
        *_applicable(now),
        tuple_(db.Plan.store, db.Plan.deployment, db.Plan.definition).in_(crowded),
    )


def _with_deletes():
    return or_(db.Plan.destroy_count > 0, db.Plan.destroy.is_(True))


def _past_expiry(now: datetime, scope: Scope):
    """Pending saved plans past their own expiry or their group's plan TTL."""
    clauses = [and_(db.Plan.expires_at.is_not(None), db.Plan.expires_at <= now)]
    for name in scope.resolver.names:
        ttl = scope.resolver.group(name).plan_ttl
        if ttl is None:
            continue
        members = select(db.Deployment.store, db.Deployment.name).where(
            db.Deployment.group_name == name
        )
        clauses.append(
            and_(
                db.Plan.created_at <= now - timedelta(seconds=ttl),
                tuple_(db.Plan.store, db.Plan.deployment).in_(members),
            )
        )
    return and_(
        db.Plan.status == "pending",
        or_(db.Plan.storage.is_(None), db.Plan.storage != "preview"),
        or_(*clauses),
    )


def _with_local_modules(scope: Scope):
    """Plans made by a run that used a module from a local path."""
    return (
        select(db.Run.record_id)
        .join(
            db.RunDefinition,
            and_(
                db.RunDefinition.store == db.Run.store,
                db.RunDefinition.record_id == db.Run.record_id,
            ),
        )
        .where(
            db.Run.store == db.Plan.store,
            db.Run.deployment == db.Plan.deployment,
            db.Run.run_id == db.Plan.run_id,
            db.RunDefinition.definition == db.Plan.definition,
            db.RunDefinition.local_modules.is_(True),
            *scope.where(db.Run),
        )
        .exists()
    )


def _searched(needle: str):
    """Plans whose definition, or a pending resource's address, contains it."""
    touched = (
        select(db.PlanResource.plan_id)
        .where(
            db.PlanResource.store == db.Plan.store,
            db.PlanResource.plan_id == db.Plan.plan_id,
            db.PlanResource.address.icontains(needle, autoescape=True),
        )
        .exists()
    )
    return or_(db.Plan.definition.icontains(needle, autoescape=True), touched)


def _address_hits(session: Session, needle: str, keys: List[Tuple[str, str]]) -> Dict:
    """The addresses containing `needle` of the plans in `keys`."""
    found: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    if not keys:
        return found
    query = (
        select(db.PlanResource.store, db.PlanResource.plan_id, db.PlanResource.address)
        .where(
            tuple_(db.PlanResource.store, db.PlanResource.plan_id).in_(keys),
            db.PlanResource.address.icontains(needle, autoescape=True),
        )
        .order_by(
            db.PlanResource.store, db.PlanResource.plan_id, db.PlanResource.position
        )
    )
    for store, plan_id, address in session.execute(query):
        found[(store, plan_id)].append(address)
    return found


def _filters(
    scope: Scope,
    now: datetime,
    status: Optional[str] = None,
    definition: Optional[str] = None,
    q: str = "",
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
) -> list:
    clauses = list(scope.where(db.Plan))
    if status:
        clauses.append(db.Plan.status == status)
    if definition:
        clauses.append(db.Plan.definition == definition)
    if q.strip():
        clauses.append(_searched(q.strip()))
    if siblings:
        clauses.append(_with_siblings(now, scope))
    if deletes:
        clauses.append(_with_deletes())
    if over_ttl:
        clauses.append(_past_expiry(now, scope))
    if local_modules:
        clauses.append(_with_local_modules(scope))
    if outputs_only:
        clauses.append(_outputs_only())
    return clauses


def _views(
    session: Session, scope: Scope, now: datetime, rows: List[db.Plan], q: str = ""
) -> List[PlanView]:
    """Views of a page of plans, with sibling counts and matched addresses."""
    counts = _sibling_counts(
        session, scope, now, [(r.store, r.deployment, r.definition) for r in rows]
    )
    hits = (
        _address_hits(session, q.strip(), [(r.store, r.plan_id) for r in rows])
        if q.strip()
        else {}
    )
    views = []
    for row in rows:
        view = _plan_view(row, now, scope, _siblings(row, counts, now))
        view.matched = hits.get((row.store, row.plan_id), [])[:5]
        views.append(view)
    return views


def _plan_count(session: Session, *clauses) -> int:
    return session.scalar(select(func.count()).select_from(db.Plan).where(*clauses))


def plans(
    session: Session,
    scope: Scope,
    now: datetime,
    status: Optional[str] = None,
    definition: Optional[str] = None,
    limit: int = 200,
    q: str = "",
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
) -> List[PlanView]:
    """Plans newest first; `q` matches a definition or a pending plan's addresses."""
    clauses = _filters(
        scope,
        now,
        status,
        definition,
        q,
        siblings,
        deletes,
        over_ttl,
        local_modules,
        outputs_only,
    )
    rows = list(
        session.scalars(
            select(db.Plan)
            .options(defer(db.Plan.body))
            .where(*clauses)
            .order_by(db.Plan.created_at.desc(), db.Plan.plan_id)
            .limit(limit)
        )
    )
    return _views(session, scope, now, rows, q)


def plan_page(
    session: Session,
    scope: Scope,
    now: datetime,
    status: Optional[str] = "pending",
    q: str = "",
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    offset: int = 0,
    limit: int = 50,
    outputs_only: bool = False,
) -> PlanPage:
    """
    One page of plans grouped by deployment, then definition, newest first,
    with counts over every pending plan in scope.
    """
    clauses = _filters(
        scope,
        now,
        status,
        None,
        q,
        siblings,
        deletes,
        over_ttl,
        local_modules,
        outputs_only,
    )
    by_deployment = {
        f"{store}/{deployment}": count
        for store, deployment, count in session.execute(
            select(db.Plan.store, db.Plan.deployment, func.count())
            .where(*clauses)
            .group_by(db.Plan.store, db.Plan.deployment)
        )
    }
    rows = list(
        session.scalars(
            select(db.Plan)
            .options(defer(db.Plan.body))
            .where(*clauses)
            .order_by(
                db.Plan.store,
                db.Plan.deployment,
                db.Plan.definition,
                db.Plan.created_at.desc(),
                db.Plan.plan_id,
            )
            .offset(offset)
            .limit(limit)
        )
    )
    saved = [
        *scope.where(db.Plan),
        db.Plan.status == "pending",
        or_(db.Plan.storage.is_(None), db.Plan.storage != "preview"),
    ]
    return PlanPage(
        total=sum(by_deployment.values()),
        plans=_views(session, scope, now, rows, q),
        pending=_plan_count(session, *saved),
        with_siblings=_plan_count(session, *saved, _with_siblings(now, scope)),
        over_ttl=_plan_count(session, *saved, _past_expiry(now, scope)),
        with_deletes=_plan_count(session, *saved, _with_deletes()),
        outputs_only=_plan_count(session, *saved, _outputs_only()),
        by_deployment=by_deployment,
    )


def _change_views(body: dict) -> List[Tuple[str, ResourceChangeView]]:
    changes = (body.get("changes") or {}).get("resources") or []
    return [
        (
            action_of(rc.get("actions") or [], bool(rc.get("importing"))),
            ResourceChangeView(
                address=rc.get("address", ""),
                actions=rc.get("actions") or [],
                importing=bool(rc.get("importing")),
            ),
        )
        for rc in changes
    ]


def _output_views(body: dict) -> List[OutputChangeView]:
    outputs = (body.get("changes") or {}).get("outputs")
    return [
        OutputChangeView(name=o["name"], actions=[str(a) for a in o["actions"]])
        for o in (outputs if isinstance(outputs, list) else [])
        if isinstance(o, dict)
        and isinstance(o.get("name"), str)
        and isinstance(o.get("actions"), list)
    ]


def _output_count(body: dict) -> int:
    """Changed outputs, counted where the names were not recorded."""
    changes = body.get("changes") or {}
    count = changes.get("output_changes")
    return max(len(_output_views(body)), count if isinstance(count, int) else 0)


def _riskiest(body: dict, count: int) -> List[ResourceChangeView]:
    order = {action: i for i, action in enumerate(ACTIONS)}
    ranked = sorted(
        enumerate(_change_views(body)),
        key=lambda item: (order.get(item[1][0], len(order)), item[0]),
    )
    return [view for _, (_, view) in ranked[:count]]


def plan_changes(
    session: Session, scope: Scope, store: str, plan_id: str, count: int = 8
) -> Optional[List[ResourceChangeView]]:
    """The riskiest changes of one plan, for a list row opened in place."""
    row = session.scalars(
        select(db.Plan).where(
            db.Plan.store == store, db.Plan.plan_id == plan_id, *scope.where(db.Plan)
        )
    ).first()
    return None if row is None else _riskiest(row.body, count)


def plan_preview(
    session: Session, scope: Scope, store: str, plan_id: str, count: int = 8
) -> Optional[ChangePreview]:
    """The riskiest resource changes and every changed output of one plan."""
    row = session.scalars(
        select(db.Plan).where(
            db.Plan.store == store, db.Plan.plan_id == plan_id, *scope.where(db.Plan)
        )
    ).first()
    if row is None:
        return None
    return ChangePreview(
        resources=_riskiest(row.body, count), outputs=_output_views(row.body)
    )


def plan(
    session: Session,
    scope: Scope,
    store: str,
    plan_id: str,
    now: datetime,
    cap: Optional[int] = 200,
) -> Optional[PlanDetail]:
    """One plan: what it changes, whether it can still apply, and its siblings."""
    row = session.scalars(
        select(db.Plan).where(
            db.Plan.store == store, db.Plan.plan_id == plan_id, *scope.where(db.Plan)
        )
    ).first()
    if row is None:
        return None
    body = row.body
    counts = _sibling_counts(
        session, scope, now, [(row.store, row.deployment, row.definition)]
    )
    view = _plan_view(row, now, scope, _siblings(row, counts, now))

    grouped: Dict[str, List[ResourceChangeView]] = defaultdict(list)
    for action, change in _change_views(body):
        grouped[action].append(change)
    order = list(ACTIONS) + sorted(set(grouped) - set(ACTIONS))
    groups = [
        ResourceGroup(
            action=action,
            total=len(grouped[action]),
            resources=grouped[action][:cap] if cap else grouped[action],
        )
        for action in order
        if grouped.get(action)
    ]

    siblings = [
        _plan_view(other, now, scope, _siblings(other, counts, now))
        for other in session.scalars(
            _pending_query(scope).where(
                db.Plan.store == row.store,
                db.Plan.deployment == row.deployment,
                db.Plan.definition == row.definition,
                db.Plan.plan_id != row.plan_id,
            )
        )
        if not _plan_expired(other, now)
    ]
    siblings.reverse()

    check = session.scalars(
        select(db.AuditEntry)
        .where(
            db.AuditEntry.action == "plan.recheck",
            db.AuditEntry.store == row.store,
            db.AuditEntry.target == row.plan_id,
            db.AuditEntry.outcome != "started",
        )
        .order_by(db.AuditEntry.at.desc(), db.AuditEntry.id.desc())
    ).first()

    run, part = _plan_run(session, scope, row, row.run_id)
    if isinstance(body.get("module_sources"), list):
        modules, modules_from = body["module_sources"], "manifest"
    elif part is not None and part.module_sources:
        modules, modules_from = part.module_sources, "run"
    else:
        modules, modules_from = [], "none"
    modules = [m for m in modules if isinstance(m, dict)]
    return PlanDetail(
        plan=view,
        base_lineage=body.get("base_lineage"),
        base_state_version_id=body.get("base_state_version_id"),
        plan_key=body.get("plan_key", ""),
        sha256=body.get("sha256", ""),
        size=body.get("size", 0),
        provenance=body.get("provenance") or {},
        history=body.get("history") or [],
        changes=groups,
        outputs=_output_views(body),
        output_count=_output_count(body),
        truncated=any(len(g.resources) < g.total for g in groups),
        siblings=siblings,
        last_check=(
            PlanCheck(
                at=check.at,
                actor=check.actor,
                outcome=check.outcome,
                detail=check.detail,
            )
            if check
            else None
        ),
        run=_run_view(run, scope) if run is not None else None,
        module_sources=modules,
        modules_from=modules_from,
        local_modules=any(m.get("kind") == "local" for m in modules)
        or (modules_from == "run" and bool(part.local_modules)),
        apply=_apply_outcome(session, scope, row, body),
    )


def _plan_run(session: Session, scope: Scope, row: db.Plan, run_id: Optional[str]):
    """
    The run record with this run id in the plan's deployment, and its part
    for the plan's definition; a record with such a part comes first.
    """
    if not run_id:
        return None, None
    found = session.execute(
        select(db.Run.store, db.Run.record_id, db.RunDefinition.definition)
        .outerjoin(
            db.RunDefinition,
            and_(
                db.RunDefinition.store == db.Run.store,
                db.RunDefinition.record_id == db.Run.record_id,
                db.RunDefinition.definition == row.definition,
            ),
        )
        .where(
            db.Run.store == row.store,
            db.Run.deployment == row.deployment,
            db.Run.run_id == run_id,
            *scope.where(db.Run),
        )
        .order_by(
            db.RunDefinition.definition.is_(None),
            db.Run.started_at.desc(),
            db.Run.record_id,
        )
        .limit(1)
    ).first()
    if not found:
        return None, None
    store, record_id, definition = found
    run = session.get(db.Run, (store, record_id))
    part = (
        session.get(db.RunDefinition, (store, record_id, definition))
        if definition is not None
        else None
    )
    return run, part


def _apply_outcome(
    session: Session, scope: Scope, row: db.Plan, body: dict
) -> Optional[ApplyOutcome]:
    """How applying the plan ended, with the applying run's first error."""
    ended = [
        change
        for change in body.get("history") or []
        if change.get("status") in ("applied", "failed")
    ]
    if not ended:
        return None
    last = ended[-1]
    error = None
    if last.get("status") == "failed":
        _, part = _plan_run(session, scope, row, last.get("run_id"))
        if part is not None:
            error = ((part.phases or {}).get("apply") or {}).get("reason")
    return ApplyOutcome(
        status=last["status"],
        at=last["at"],
        run_id=last.get("run_id"),
        reason=last.get("reason"),
        error=error,
    )


def _run_view(row: db.Run, scope: Scope) -> RunView:
    body = row.body
    return RunView(
        store=row.store,
        deployment=row.deployment,
        group=scope.group(row.store, row.deployment),
        record_id=row.record_id,
        run_id=row.run_id,
        status=row.status,
        started_at=row.started_at,
        finished_at=row.finished_at,
        actions=body.get("actions", []),
        definitions=[d["definition"] for d in body.get("definitions", [])],
    )


def _outcome(item: Optional[dict]) -> RunOutcome:
    """How a run went for one definition, from its part of the run record."""
    if item is None:
        return "unknown"
    statuses = {
        action: phase.get("status")
        for action, phase in (item.get("phases") or {}).items()
        if isinstance(phase, dict)
    }
    if "failed" in statuses.values():
        return "failed"
    if statuses.get("destroy") == "succeeded":
        return "destroyed"
    if statuses.get("apply") == "succeeded":
        return "applied"
    changes = item.get("changes")
    if statuses.get("plan") == "succeeded" and isinstance(changes, dict):
        counted = ("add", "change", "destroy", "import", "output_changes")
        return "changes" if any(changes.get(k) for k in counted) else "no_changes"
    beyond_init = {a: s for a, s in statuses.items() if a != "init"}
    if beyond_init and set(beyond_init.values()) == {"skipped"}:
        return "skipped"
    return "succeeded"


def _definition_run(
    row: db.Run, name: str, scope: Scope, plan_id: Optional[str]
) -> DefinitionRunView:
    item = next(
        (
            d
            for d in row.body.get("definitions", [])
            if isinstance(d, dict) and d.get("definition") == name
        ),
        None,
    )
    changes = (item or {}).get("changes")
    counts = (
        {
            "add": changes.get("add") or 0,
            "change": changes.get("change") or 0,
            "destroy": changes.get("destroy") or 0,
            "imports": changes.get("import") or 0,
            "outputs": changes.get("output_changes") or 0,
        }
        if isinstance(changes, dict)
        else {}
    )
    failed = [
        phase
        for phase in ((item or {}).get("phases") or {}).values()
        if isinstance(phase, dict) and phase.get("status") == "failed"
    ]
    return DefinitionRunView(
        **_run_view(row, scope).model_dump(),
        outcome=_outcome(item),
        **counts,
        reason=failed[0].get("reason") if failed else None,
        plan_id=plan_id,
    )


def runs(
    session: Session,
    scope: Scope,
    status: Optional[str] = None,
    definition: Optional[str] = None,
    limit: int = 100,
) -> List[RunView]:
    query = select(db.Run.store, db.Run.record_id).where(*scope.where(db.Run))
    if status:
        query = query.where(db.Run.status == status)
    if definition:
        query = query.join(
            db.RunDefinition,
            and_(
                db.RunDefinition.store == db.Run.store,
                db.RunDefinition.record_id == db.Run.record_id,
            ),
        ).where(db.RunDefinition.definition == definition)
    query = query.order_by(db.Run.started_at.desc(), db.Run.record_id.desc())
    rows = db.by_key(session, db.Run, session.execute(query.limit(limit)))
    return [_run_view(row, scope) for row in rows]


def run_plans(
    session: Session, scope: Scope, run_id: str, now: datetime
) -> Optional[RunPlans]:
    """The plans recorded under `run_id`, grouped by deployment, or None."""
    rows = list(
        session.scalars(
            select(db.Plan)
            .options(defer(db.Plan.body))
            .where(db.Plan.run_id == run_id, *scope.where(db.Plan))
            .order_by(db.Plan.store, db.Plan.deployment, db.Plan.definition)
        )
    )
    if not rows:
        found = session.execute(
            select(db.Run.store, db.Run.deployment, db.Run.started_at).where(
                db.Run.run_id == run_id, *scope.where(db.Run)
            )
        ).all()
        if not found:
            return None
        return RunPlans(
            run_id=run_id,
            planned_at=min(r.started_at for r in found),
            plans=[],
            stores=sorted({r.store for r in found}),
            deployments=sorted({r.deployment for r in found}),
        )
    keys = list({(r.store, r.deployment, r.definition) for r in rows})
    newest = {
        (store, deployment, name): created
        for store, deployment, name, created in session.execute(
            select(
                db.Plan.store,
                db.Plan.deployment,
                db.Plan.definition,
                func.max(db.Plan.created_at),
            )
            .where(
                *_applicable(now),
                tuple_(db.Plan.store, db.Plan.deployment, db.Plan.definition).in_(keys),
            )
            .group_by(db.Plan.store, db.Plan.deployment, db.Plan.definition)
        )
    }
    plans = [
        RunPlan(
            plan=_plan_view(row, now, scope),
            newer=(row.store, row.deployment, row.definition) in newest
            and newest[(row.store, row.deployment, row.definition)] > row.created_at,
        )
        for row in rows
    ]
    plans.sort(
        key=lambda p: (
            scope.resolver.rank(p.plan.group),
            p.plan.store,
            p.plan.deployment,
            p.plan.definition,
        )
    )
    first = min(rows, key=lambda r: r.created_at)
    provenance = (session.get(db.Plan, (first.store, first.plan_id)).body or {}).get(
        "provenance"
    ) or {}
    repo = provenance.get("repository")
    repo = repo if isinstance(repo, dict) else {}
    labels = provenance.get("labels")
    metadata = provenance.get("metadata")
    return RunPlans(
        run_id=run_id,
        planned_at=first.created_at,
        plans=plans,
        stores=sorted({r.store for r in rows}),
        deployments=sorted({r.deployment for r in rows}),
        commit=_text(repo.get("sha")),
        branch=_text(repo.get("branch")),
        labels=(
            {str(k): str(v) for k, v in labels.items()}
            if isinstance(labels, dict)
            else {}
        ),
        metadata=metadata if isinstance(metadata, dict) else {},
    )


def _text(value) -> Optional[str]:
    return value if isinstance(value, str) else None


def definition(
    session: Session,
    scope: Scope,
    name: str,
    now: datetime,
    stale_after: float,
    recent: int = 5,
) -> Optional[DefinitionView]:
    healths = [h for h in _healths(session, scope, now) if h.definition == name]
    if not healths:
        return None
    lock_rows = {
        (row.store, row.deployment): _lock_view(row, now, stale_after, scope)
        for row in session.scalars(
            select(db.Lock).where(db.Lock.definition == name, *scope.where(db.Lock))
        )
    }
    deployments_ = []
    for health in sorted(
        healths, key=lambda h: (scope.resolver.rank(h.group), h.store, h.deployment)
    ):
        key = (health.store, health.deployment)
        plans = (
            select(db.Plan)
            .options(defer(db.Plan.body))
            .where(
                db.Plan.store == health.store,
                db.Plan.deployment == health.deployment,
                db.Plan.definition == name,
                *scope.where(db.Plan),
            )
            .order_by(db.Plan.created_at.desc(), db.Plan.plan_id)
        )
        pending = [
            _plan_view(row, now, scope)
            for row in session.scalars(plans.where(*_applicable(now)))
        ]
        pending = [p.model_copy(update={"siblings": len(pending) - 1}) for p in pending]
        preview = []
        latest = None
        if pending:
            newest = session.get(db.Plan, (pending[0].store, pending[0].plan_id))
            preview = _riskiest(newest.body, 3)
        else:
            row = session.scalars(plans.limit(1)).first()
            latest = row and _plan_view(row, now, scope)
        recent_keys = session.execute(
            select(db.Run.store, db.Run.record_id)
            .join(
                db.RunDefinition,
                and_(
                    db.Run.store == db.RunDefinition.store,
                    db.Run.record_id == db.RunDefinition.record_id,
                ),
            )
            .where(
                db.RunDefinition.store == health.store,
                db.RunDefinition.definition == name,
                db.RunDefinition.deployment == health.deployment,
                *scope.where(db.RunDefinition),
            )
            .order_by(
                db.RunDefinition.started_at.desc(),
                db.RunDefinition.record_id.desc(),
            )
            .limit(recent)
        )
        rows = db.by_key(session, db.Run, recent_keys)
        saved = _saved_plans(session, health, name, rows)
        runs = [
            _definition_run(row, name, scope, saved.get(row.record_id)) for row in rows
        ]
        deployments_.append(
            DefinitionDeployment(
                health=health,
                pending_plan=pending[0] if pending else None,
                pending_plans=pending,
                latest_plan=latest,
                preview=preview,
                lock=lock_rows.get(key),
                recent_runs=runs,
            )
        )
    return DefinitionView(definition=name, deployments=deployments_)


def _saved_plans(
    session: Session, health: "DefinitionHealth", name: str, runs: List[db.Run]
) -> Dict[str, str]:
    """
    The newest plan each run record saved for the definition, by record id.

    A plan job, its apply job and retries can share a run id, so a plan
    belongs to the record with its run id that was running when it was made.
    """
    if not runs:
        return {}
    rows = session.execute(
        select(db.Plan.run_id, db.Plan.plan_id, db.Plan.created_at)
        .where(
            db.Plan.store == health.store,
            db.Plan.deployment == health.deployment,
            db.Plan.definition == name,
            db.Plan.run_id.in_({run.run_id for run in runs}),
        )
        .order_by(db.Plan.created_at, db.Plan.plan_id)
    ).all()
    saved: Dict[str, str] = {}
    for run in runs:
        end = run.finished_at or run.started_at
        for run_id, plan_id, created in rows:
            if run_id == run.run_id and run.started_at <= created <= end:
                saved[run.record_id] = plan_id
    return saved


def timeline(
    session: Session, scope: Scope, name: str, limit: int = 200
) -> List[TimelineEntry]:
    """The newest phases and plan status changes; each source is read up to `limit`."""
    entries: List[TimelineEntry] = []
    found = session.execute(
        select(
            db.RunDefinition.store,
            db.RunDefinition.record_id,
            db.RunDefinition.definition,
            db.Run.run_id,
        )
        .join(
            db.Run,
            and_(
                db.Run.store == db.RunDefinition.store,
                db.Run.record_id == db.RunDefinition.record_id,
            ),
        )
        .where(db.RunDefinition.definition == name, *scope.where(db.RunDefinition))
        .order_by(db.RunDefinition.started_at.desc())
        .limit(limit)
    ).all()
    parts = db.by_key(session, db.RunDefinition, [row[:3] for row in found])
    run_ids = {row[:2]: row[3] for row in found}
    for part in parts:
        run_id = run_ids[(part.store, part.record_id)]
        for action, phase in part.phases.items():
            at = phase.get("finished_at") or phase.get("started_at")
            if not at:
                continue
            entries.append(
                TimelineEntry(
                    at=at,
                    store=part.store,
                    deployment=part.deployment,
                    kind="phase",
                    run_id=run_id,
                    action=action,
                    status=phase["status"],
                    detail=phase.get("reason"),
                )
            )
    plan_keys = session.execute(
        select(db.Plan.store, db.Plan.plan_id)
        .where(db.Plan.definition == name, *scope.where(db.Plan))
        .order_by(db.Plan.created_at.desc())
        .limit(limit)
    )
    for row in db.by_key(session, db.Plan, plan_keys):
        for change in row.body.get("history", []):
            entries.append(
                TimelineEntry(
                    at=change["at"],
                    store=row.store,
                    deployment=row.deployment,
                    kind="plan",
                    run_id=change.get("run_id"),
                    action=f"plan {row.plan_id}",
                    status=change["status"],
                    detail=change.get("reason"),
                )
            )
    entries.sort(key=lambda e: e.at, reverse=True)
    return entries[:limit]


class AuditView(BaseModel):
    at: datetime
    actor: str
    actor_kind: str
    action: str
    store: str
    deployment: str
    definition: str
    group: str
    target: str
    outcome: str
    reason: Optional[str] = None
    detail: Optional[str] = None


def audit(session: Session, scope: Scope, limit: int = 200) -> List[AuditView]:
    """
    Admin actions, newest first. Each entry keeps the group its deployment
    was in at the time, and is shown to whoever may see that group.
    """
    query = select(db.AuditEntry)
    if scope.stores:
        query = query.where(db.AuditEntry.store.in_(scope.stores))
    if scope.deployments:
        query = query.where(db.AuditEntry.deployment.in_(scope.deployments))
    if scope.definition_names is not None:
        query = query.where(
            db.AuditEntry.definition.in_(sorted(scope.definition_names))
        )
    wanted = scope.wanted
    if wanted is not None:
        query = query.where(db.AuditEntry.group_name.in_(wanted))
    query = query.order_by(db.AuditEntry.at.desc(), db.AuditEntry.id.desc())
    return [
        AuditView(
            at=row.at,
            actor=row.actor,
            actor_kind=row.actor_kind,
            action=row.action,
            store=row.store,
            deployment=row.deployment,
            definition=row.definition,
            group=row.group_name,
            target=row.target,
            outcome=row.outcome,
            reason=row.reason,
            detail=row.detail,
        )
        for row in session.scalars(query.limit(limit))
    ]


# the most plans one bulk trigger over a filtered list may cover
BULK_LIMIT = 250


class PlanSet(BaseModel):
    """Plans a filtered screen matched, for a bulk trigger over all of them."""

    plans: List[RunPlan]
    # matches beyond BULK_LIMIT are left out
    total: int
    # definitions the filter matched that have no pending plan to act on
    without_plan: List[DefinitionHealth] = []

    @property
    def truncated(self) -> bool:
        return self.total > len(self.plans) + len(self.without_plan)


def _plans_by_key(session: Session, keys: List[Tuple[str, str]]) -> dict:
    """Plan rows by (store, plan id), without their bodies."""
    rows = {}
    for chunk in range(0, len(keys), 500):
        rows.update(
            {
                (r.store, r.plan_id): r
                for r in session.scalars(
                    select(db.Plan)
                    .options(defer(db.Plan.body))
                    .where(
                        tuple_(db.Plan.store, db.Plan.plan_id).in_(
                            keys[chunk : chunk + 500]
                        )
                    )
                )
            }
        )
    return rows


def _superseded(session: Session, now: datetime, rows: List[db.Plan]) -> set:
    """(store, plan id) of each row a newer applicable plan would replace."""
    keys = list({(r.store, r.deployment, r.definition) for r in rows})
    if not keys:
        return set()
    newest = {}
    for chunk in range(0, len(keys), 500):
        newest.update(
            {
                (store, deployment, name): created
                for store, deployment, name, created in session.execute(
                    select(
                        db.Plan.store,
                        db.Plan.deployment,
                        db.Plan.definition,
                        func.max(db.Plan.created_at),
                    )
                    .where(
                        *_applicable(now),
                        tuple_(
                            db.Plan.store, db.Plan.deployment, db.Plan.definition
                        ).in_(keys[chunk : chunk + 500]),
                    )
                    .group_by(db.Plan.store, db.Plan.deployment, db.Plan.definition)
                )
            }
        )
    return {
        (r.store, r.plan_id)
        for r in rows
        if newest.get((r.store, r.deployment, r.definition), r.created_at)
        > r.created_at
    }


def plan_set(
    session: Session,
    scope: Scope,
    now: datetime,
    status: Optional[str] = "pending",
    q: str = "",
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
    definition: Optional[str] = None,
    limit: int = BULK_LIMIT,
) -> PlanSet:
    """Every plan the plans list matches with these filters, not one page."""
    clauses = _filters(
        scope,
        now,
        status,
        definition,
        q,
        siblings,
        deletes,
        over_ttl,
        local_modules,
        outputs_only,
    )
    keys = session.execute(
        select(db.Plan.store, db.Plan.plan_id)
        .where(*clauses)
        .order_by(
            db.Plan.store,
            db.Plan.deployment,
            db.Plan.definition,
            db.Plan.created_at.desc(),
            db.Plan.plan_id,
        )
        .limit(limit)
    ).all()
    rows = _plans_by_key(session, [tuple(k) for k in keys])
    ordered = [rows[tuple(k)] for k in keys if tuple(k) in rows]
    newer = _superseded(session, now, ordered)
    return PlanSet(
        plans=[
            RunPlan(
                plan=_plan_view(row, now, scope),
                newer=(row.store, row.plan_id) in newer,
            )
            for row in ordered
        ],
        total=_plan_count(session, *clauses),
    )


def search_healths(healths: List[DefinitionHealth], q: str) -> List[DefinitionHealth]:
    """The definitions Fleet's search matches by name, deployment, group or store."""
    needle = q.strip().lower()
    if not needle:
        return healths
    return [
        h
        for h in healths
        if any(
            needle in value.lower()
            for value in (h.definition, h.deployment, h.group, h.store)
        )
    ]


def fleet_matches(
    healths: List[DefinitionHealth],
    health: Optional[str] = None,
    changes: Optional[str] = None,
    q: str = "",
    unreported: bool = False,
) -> List[DefinitionHealth]:
    """The definitions Fleet lists for these filters, every page of them."""
    healths = search_healths(healths, q)
    if health:
        items = [h for h in healths if h.health == health]
        if health == "changes" and changes:
            items = [h for h in items if h.outputs_only == (changes == "outputs")]
        return items
    quiet = QUIET - {"unreported"} if unreported else QUIET
    return [h for h in healths if h.health not in quiet]


def fleet_set(
    session: Session, scope: Scope, now: datetime, matched: List[DefinitionHealth]
) -> PlanSet:
    """The newest current pending plan of each definition Fleet matched."""
    wanted = {(h.store, h.deployment, h.definition) for h in matched[:BULK_LIMIT]}
    newest: Dict[Tuple[str, str, str], tuple] = {}
    keys = list(wanted)
    for chunk in range(0, len(keys), 500):
        for store, deployment, name, plan_id, created, expires in session.execute(
            select(
                db.Plan.store,
                db.Plan.deployment,
                db.Plan.definition,
                db.Plan.plan_id,
                db.Plan.created_at,
                db.Plan.expires_at,
            ).where(
                *_pending_where(scope),
                tuple_(db.Plan.store, db.Plan.deployment, db.Plan.definition).in_(
                    keys[chunk : chunk + 500]
                ),
            )
        ):
            key = (store, deployment, name)
            if expires is not None and now >= expires:
                continue
            if key not in newest or (created, plan_id) > newest[key][1:]:
                newest[key] = (store, created, plan_id)
    rows = _plans_by_key(session, [(v[0], v[2]) for v in newest.values()])
    plans, without = [], []
    for h in matched[:BULK_LIMIT]:
        found = newest.get((h.store, h.deployment, h.definition))
        row = rows.get((found[0], found[2])) if found else None
        if row is not None:
            plans.append(RunPlan(plan=_plan_view(row, now, scope)))
        else:
            without.append(h)
    return PlanSet(plans=plans, total=len(matched), without_plan=without)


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


# resource changes a plan page shows in full; the download has the rest
MAX_CHANGES = 200


def full_plans_for(
    groups: Groups, config: Optional[StoreConfig], deployment: str
) -> Tuple[bool, Optional[str]]:
    """Whether a deployment shows full plans, and the group or store that says so."""
    if config is None:
        return False, None
    group = groups.policy(config.name, deployment)
    source = f"group {group.name}" if group.full_plans is not None else None
    return groups.full_plans(config, deployment), source or f"store {config.name}"


def _plan_json_row(session: Session, plan: "PlanView") -> Optional[db.PlanJson]:
    """The kept JSON of a plan, if it was found beside that plan's own state."""
    row = session.get(db.PlanJson, (plan.store, plan.plan_id))
    if row is None or (row.deployment, row.definition) != (
        plan.deployment,
        plan.definition,
    ):
        return None
    return row


def plan_json_body(session: Session, plan: "PlanView") -> Optional[bytes]:
    row = _plan_json_row(session, plan)
    return row.body if row is not None else None


def full_plan(
    session: Session,
    groups: Groups,
    config: Optional[StoreConfig],
    plan: "PlanView",
    all_attributes: bool = False,
    render: bool = True,
) -> FullPlanView:
    """
    The plan's full view; without render, only whether there is one, so the
    kept body is not read.
    """
    on, source = full_plans_for(groups, config, plan.deployment)
    if not on:
        return FullPlanView(on=False, source=source, state="off")
    row = _plan_json_row(session, plan)
    if row is None:
        return FullPlanView(on=True, source=source, state="missing")
    view = FullPlanView(on=True, source=source, state="ok", written_at=row.written_at)
    empty = session.scalar(
        select(db.PlanJson.body.is_(None)).where(
            db.PlanJson.store == plan.store, db.PlanJson.plan_id == plan.plan_id
        )
    )
    if empty:
        view.state = "too_large"
    elif render:
        try:
            view.plan = fullplan.build(decode(row.body), all_attributes)
        except Exception as e:  # a gzip or JSON error
            log.warning(
                f"unable to read plan JSON {plan.store}/{plan.plan_id}: {e}",
                exc_info=True,
            )
            view.state = "unreadable"
            return view
        shown = [c for _, changes in view.plan.groups() for c in changes]
        view.more = max(0, len(shown) - MAX_CHANGES)
        view.plan.resources = shown[:MAX_CHANGES]
    return view
