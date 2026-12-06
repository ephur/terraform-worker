"""The JSON API, served under /api/v1 (see /docs for OpenAPI)."""

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Callable, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import queries, triggers
from .actions import ActionError, Actions
from .auth import Principal
from .queries import Scope
from .security import require_admin, require_operator, require_viewer


def get_session(request: Request):
    sessions = request.app.state.sessions
    if sessions is None:
        raise HTTPException(503, "the console has no database configured")
    with sessions() as session:
        yield session


def get_scope(
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_viewer),
    store: List[str] = Query(default=[], description="Only these stores"),
    deployment: List[str] = Query(default=[], description="Only these deployments"),
    group: List[str] = Query(default=[], description="Only these deployment groups"),
    definitions: str = Query(
        "",
        max_length=200,
        description="Only definitions whose name matches this regular expression "
        "(RE2 syntax, matched anywhere in the name)",
    ),
) -> Scope:
    # the screens' pickers send an empty value for "all"
    scope = Scope(
        stores=[name for name in store if name],
        deployments=[name for name in deployment if name],
        groups=[name for name in group if name],
        resolver=request.app.state.groups,
        allowed=principal.visible_groups(),
        definition_pattern=definitions or None,
    )
    scope.match_definitions(session)
    if scope.definition_error and request.url.path.startswith("/api/"):
        raise HTTPException(
            422, f"definitions is not a valid pattern: {scope.definition_error}"
        )
    return scope


def get_now(request: Request) -> datetime:
    clock: Callable[[], datetime] = getattr(
        request.app.state, "clock", lambda: datetime.now(timezone.utc)
    )
    return clock()


def stale_after(request: Request) -> float:
    return request.app.state.settings.lock_stale_after


router = APIRouter(prefix="/api/v1", tags=["read"])


@router.get("/me", tags=["auth"])
def me(principal: Principal = Depends(require_viewer)) -> dict:
    """Who the caller is and the roles they hold."""
    return {
        "name": principal.name,
        "kind": principal.kind,
        "role": principal.highest_role,
        "grants": [grant.as_dict() for grant in principal.grants],
    }


@router.post("/reconcile", tags=["reconcile"])
def reconcile(
    request: Request,
    store: Optional[str] = None,
    principal: Principal = Depends(require_admin),
) -> List[dict]:
    """
    Reconcile every store, or one, now instead of waiting for the schedule.

    It runs before the response returns and is safe to repeat: a store that is
    already reconciling is waited for. It needs the admin role on every group.
    """
    if not principal.allows("admin"):
        raise HTTPException(403, "reconciling needs the admin role on every group")
    reconciler = request.app.state.reconciler
    if reconciler is None:
        raise HTTPException(
            503,
            "nothing to reconcile: the console has no database, or is showing "
            "the demo",
        )
    if store is None:
        return [asdict(summary) for summary in reconciler.reconcile_all()]
    if store not in reconciler.stores:
        raise HTTPException(404, f"no store named {store}")
    return [asdict(reconciler.reconcile(store))]


@router.get("/fleet", response_model=queries.Fleet)
def fleet(
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
    unreported: bool = False,
):
    """
    Health counts, and every definition that needs attention, worst first.
    Unreported definitions are counted, and listed too with unreported=true.
    """
    return queries.fleet(session, scope, now, unreported=unreported)


@router.get("/groups", response_model=List[queries.GroupView])
def groups(
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """Deployment groups in sort order, with policy, members and health counts."""
    return queries.groups(session, scope, now)


@router.get("/deployments", response_model=List[queries.DeploymentSummary])
def deployments(
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    return queries.deployments(session, scope, now)


@router.get(
    "/definitions/{name:path}/timeline", response_model=List[queries.TimelineEntry]
)
def timeline(
    name: str,
    limit: int = Query(200, ge=1, le=1000),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    return queries.timeline(session, scope, name, limit)


@router.get("/definitions/{name:path}", response_model=queries.DefinitionView)
def definition(
    name: str,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
    stale: float = Depends(stale_after),
):
    """A definition across its deployments: health, plans, lock and recent runs."""
    view = queries.definition(session, scope, name, now, stale)
    if view is None:
        raise HTTPException(404, f"no definition named {name}")
    return view


@router.get("/plans", response_model=List[queries.PlanView])
def plans(
    status: Optional[str] = None,
    definition: Optional[str] = None,
    limit: int = Query(200, ge=1, le=1000),
    q: str = Query("", max_length=200),
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """
    Plans newest first. `q` matches a definition name or the address of a
    resource a pending plan changes; `siblings` keeps plans that share their
    definition and deployment with other pending plans, `deletes` plans that
    delete or replace something, `over_ttl` plans past their expiry or their
    group's plan TTL, `local_modules` plans from runs that used local
    module paths, and `outputs_only` plans that change no resources (a
    saved plan always has changes, so those are to outputs).
    """
    return queries.plans(
        session,
        scope,
        now,
        status,
        definition,
        limit,
        q,
        siblings,
        deletes,
        over_ttl,
        local_modules,
        outputs_only,
    )


# the scope's query parameter is named store, so the path's is named apart
@router.get("/plans/{plan_store}/{plan_id}", response_model=queries.PlanDetail)
def plan(
    plan_store: str,
    plan_id: str,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """One plan: its changes grouped by action, how its apply ended, and its siblings."""
    view = queries.plan(session, scope, plan_store, plan_id, now, cap=None)
    if view is None:
        raise HTTPException(404, f"no plan {plan_id} in {plan_store}")
    return view


@router.get("/locks", response_model=List[queries.LockView])
def locks(
    state: Optional[str] = Query(None, pattern="^(live|stale)$"),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
    stale: float = Depends(stale_after),
):
    return queries.locks(session, scope, now, stale, state)


@router.get("/runs", response_model=List[queries.RunView])
def runs(
    status: Optional[str] = None,
    definition: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    return queries.runs(session, scope, status, definition, limit)


@router.get("/runs/{store}/{record_id}")
def run(
    record_id: str,
    store: str,
    request: Request,
    session: Session = Depends(get_session),
    principal: Principal = Depends(require_viewer),
) -> dict:
    """The full tfworker.run/v1 record."""
    row = session.get(queries.db.Run, (store, record_id))
    # a record in a group the caller can't see is as missing as one that isn't
    if row is None or not principal.allows(
        "viewer", request.app.state.groups.of(store, row.deployment)
    ):
        raise HTTPException(404, f"no run record {record_id} in {store}")
    return row.body


def get_actions(request: Request) -> Actions:
    actions = request.app.state.actions
    if actions is None:
        raise HTTPException(
            503,
            "nothing to act on: the console has no database, or is showing the demo",
        )
    return actions


def _plan_url(request: Request, store: str, plan_id: str) -> Optional[str]:
    """A plan's link for messages; only from the public URL, never the request's host."""
    base = request.app.state.settings.public_url
    return base and triggers.plan_url(base, store, plan_id)


def trigger_why(
    actions: Optional[Actions],
    principal: Optional[Principal],
    plan: queries.PlanView,
    action: str,
    newer: bool = False,
) -> Optional[str]:
    """
    Judges from the projection why a plan can't be sent a trigger, or None.
    The send itself checks again against the store.
    """
    if actions is None or plan.store not in actions.stores:
        return f"store {plan.store} is not configured"
    if actions.stores[plan.store].triggers.spec(action) is None:
        return (
            f"no {triggers.LABELS[action].lower()} trigger is configured for "
            f"store {plan.store}"
        )
    why = actions.policy.denied(
        principal, action, plan.store, plan.deployment, plan.definition, plan.group
    )
    if why is None and action == "apply":
        why = _apply_blocked(plan, newer)
    return why


def _apply_blocked(plan: queries.PlanView, newer: bool) -> Optional[str]:
    if plan.status != "pending":
        return f"the plan is {plan.status}"
    if plan.storage != "backend":
        return f"the plan is kept {plan.storage}, not in the backend"
    if plan.expired:
        return "the plan has expired"
    if plan.over_ttl:
        return "the plan is older than its group's plan TTL"
    if newer:
        return "superseded by a newer pending plan"
    return None


def run_candidates(
    actions: Optional[Actions],
    principal: Optional[Principal],
    run: queries.RunPlans,
    action: str,
) -> Tuple[List[queries.RunPlan], List[Tuple[queries.RunPlan, str]]]:
    """A run's plans a bulk trigger would check and send, and the rest with why not."""
    ready, skipped = [], []
    for item in run.plans:
        why = trigger_why(actions, principal, item.plan, action, item.newer)
        if why:
            skipped.append((item, why))
        else:
            ready.append(item)
    return ready, skipped


def set_candidates(
    actions: Optional[Actions],
    principal: Optional[Principal],
    plans: queries.PlanSet,
    action: str,
) -> Tuple[List[queries.RunPlan], List[Tuple[object, str]]]:
    """
    The plans of a filtered set a bulk trigger would check and send, and the
    rest with why not. A definition is re-planned once, from its newest plan.
    """
    ready, skipped, seen = [], [], set()
    for item in plans.plans:
        key = (item.plan.store, item.plan.deployment, item.plan.definition)
        if action == "plan" and key in seen:
            skipped.append((item.plan, "a newer plan of it is re-planned instead"))
            continue
        seen.add(key)
        why = trigger_why(actions, principal, item.plan, action, item.newer)
        if why:
            skipped.append((item.plan, why))
        else:
            ready.append(item)
    skipped.extend((h, "it has no pending plan") for h in plans.without_plan)
    return ready, skipped


def _filter_text(**filters) -> str:
    """The filters a bulk trigger used, for its audit entries."""
    shown = [
        k if v is True else f"{k}={v}"
        for k, v in filters.items()
        if v not in (None, "", False)
    ]
    return ", ".join(shown) or "no filters"


class PlanAction(BaseModel):
    reason: str = Field("", max_length=1000, description="Required to discard")


class ForceUnlock(BaseModel):
    lock_id: str = Field(
        max_length=255, description="The lock's ID, as the locks view shows it"
    )
    confirm: str = Field(description="The definition's name, typed to confirm")


@router.post("/plans/{store}/{plan_id}/{action}", tags=["actions"])
def plan_action(
    store: str,
    plan_id: str,
    action: str,
    request: Request,
    body: Optional[PlanAction] = None,
    actions: Actions = Depends(get_actions),
    principal: Principal = Depends(require_viewer),
    now: datetime = Depends(get_now),
) -> dict:
    """
    Act on a saved plan: `recheck` a pending plan against its state,
    `expire` it once past its expiry or its group's plan TTL, or `discard`
    it with a reason. With triggers configured for its store, `apply` sends
    a message asking for a pending plan to be applied, and `replan` one
    asking for a new plan made with the plan's inputs. Needs the operator
    role on the plan's group; every attempt is audited.
    """
    try:
        if action in triggers.BY_VERB:
            result = actions.trigger(
                principal,
                store,
                plan_id,
                triggers.BY_VERB[action],
                now,
                _plan_url(request, store, plan_id),
            )
            return asdict(result)
        reason = body.reason if body else ""
        result = actions.plan(principal, store, plan_id, action, now, reason)
    except ActionError as e:
        raise HTTPException(e.status, str(e))
    return asdict(result)


class RunTrigger(BaseModel):
    expected: int = Field(
        ge=1,
        description="How many plans you expect to be sent; nothing is sent "
        "when the checks find a different number",
    )


@router.post("/runs/{run_id}/{action}", tags=["actions"])
def run_trigger(
    run_id: str,
    action: str,
    body: RunTrigger,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    actions: Actions = Depends(get_actions),
    principal: Principal = Depends(require_viewer),
    now: datetime = Depends(get_now),
) -> dict:
    """
    `apply` sends an apply for every current plan the run id made, and
    `replan` a re-plan for each of its plans with one new run id shared by
    all. Each plan is checked against its store first and sent on its own;
    plans that fail their checks are skipped. Nothing is sent when a message
    can't be rendered or the number to send is not `expected`. Every send
    is audited.
    """
    if action not in triggers.BY_VERB:
        raise HTTPException(404, f"no run action {action}")
    run = queries.run_plans(session, scope, run_id, now)
    if run is None:
        raise HTTPException(404, f"no plans for run {run_id}")
    trigger = triggers.BY_VERB[action]
    ready, _ = run_candidates(actions, principal, run, trigger)
    # the sends write the audit log, which a reader left open would block
    session.close()
    try:
        result = actions.trigger_batch(
            principal,
            [(i.plan.store, i.plan.plan_id) for i in ready],
            trigger,
            now,
            lambda store, plan_id: _plan_url(request, store, plan_id),
            body.expected,
            f"{triggers.LABELS[trigger].lower()} all for run {run_id}",
        )
    except ActionError as e:
        raise HTTPException(e.status, str(e))
    return asdict(result)


def _send_set(request, actions, principal, plans, verb, expected, now, what):
    if verb not in triggers.BY_VERB:
        raise HTTPException(404, f"no bulk action {verb}")
    action = triggers.BY_VERB[verb]
    if plans.truncated:
        raise HTTPException(
            422, f"more than {queries.BULK_LIMIT} matches; narrow the filters"
        )
    ready, _ = set_candidates(actions, principal, plans, action)
    try:
        result = actions.trigger_batch(
            principal,
            [(i.plan.store, i.plan.plan_id) for i in ready],
            action,
            now,
            lambda store, plan_id: _plan_url(request, store, plan_id),
            expected,
            f"{triggers.LABELS[action].lower()} all {what}",
        )
    except ActionError as e:
        raise HTTPException(e.status, str(e))
    return asdict(result)


@router.post("/bulk/plans/{verb}", tags=["actions"])
def plans_trigger(
    verb: str,
    body: RunTrigger,
    request: Request,
    status: Optional[str] = "pending",
    q: str = Query("", max_length=200),
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    actions: Actions = Depends(get_actions),
    principal: Principal = Depends(require_viewer),
    now: datetime = Depends(get_now),
) -> dict:
    """
    `apply` or `replan` every plan the plans list matches with these filters,
    every page of it, with the same checks as a run's Apply all current and
    Re-plan all. A definition is re-planned once, from its newest plan.
    """
    status = None if status in ("", "all") else status
    filters = dict(
        status=status,
        q=q.strip(),
        siblings=siblings,
        deletes=deletes,
        over_ttl=over_ttl,
        local_modules=local_modules,
        outputs_only=outputs_only,
    )
    plans = queries.plan_set(session, scope, now, **filters)
    session.close()
    return _send_set(
        request,
        actions,
        principal,
        plans,
        verb,
        body.expected,
        now,
        f"matching plans ({_filter_text(**filters)})",
    )


@router.post("/bulk/fleet/{verb}", tags=["actions"])
def fleet_trigger(
    verb: str,
    body: RunTrigger,
    request: Request,
    health: Optional[str] = None,
    changes: Optional[str] = None,
    q: str = Query("", max_length=200),
    unreported: bool = False,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    actions: Actions = Depends(get_actions),
    principal: Principal = Depends(require_viewer),
    now: datetime = Depends(get_now),
) -> dict:
    """
    `apply` or `replan` the newest current pending plan of every definition
    Fleet lists with these filters, every page of it. Definitions without a
    pending plan are skipped.
    """
    matched = queries.fleet_matches(
        queries.definition_healths(session, scope, now),
        health,
        changes,
        q,
        unreported,
    )
    plans = queries.fleet_set(session, scope, now, matched)
    session.close()
    return _send_set(
        request,
        actions,
        principal,
        plans,
        verb,
        body.expected,
        now,
        "matching definitions ("
        + _filter_text(
            health=health, changes=changes, q=q.strip(), unreported=unreported
        )
        + ")",
    )


@router.post(
    "/locks/{store}/{deployment}/{definition:path}/force-unlock", tags=["actions"]
)
def force_unlock(
    store: str,
    deployment: str,
    definition: str,
    body: ForceUnlock,
    actions: Actions = Depends(get_actions),
    principal: Principal = Depends(require_operator),
    now: datetime = Depends(get_now),
) -> dict:
    """
    Remove a dead state lock: its holder's lease stopped beating, or it has
    no lease and is older than the stale threshold. The group's policy says
    whether operators or only admins may; every attempt is audited.
    """
    try:
        result = actions.force_unlock(
            principal, store, deployment, definition, body.lock_id, body.confirm, now
        )
    except ActionError as e:
        raise HTTPException(e.status, str(e))
    return asdict(result)


@router.get("/audit", response_model=List[queries.AuditView], tags=["actions"])
def audit(
    limit: int = Query(200, ge=1, le=1000),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    """Admin actions and attempts, newest first, in the groups the caller sees."""
    return queries.audit(session, scope, limit)
