"""The JSON API, served under /api/v1 (see /docs for OpenAPI)."""

import re
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Callable, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import queries, triggers
from .actions import ActionError, Actions, BatchCheck
from .auth import Principal
from .fullplans import PlanAt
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


def _file_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _accepts_gzip(header: str) -> bool:
    for part in header.split(","):
        token, _, params = part.partition(";")
        if token.strip().lower() != "gzip":
            continue
        for param in params.split(";"):
            name, _, value = param.strip().partition("=")
            if name.strip().lower() == "q":
                try:
                    return float(value) > 0
                except ValueError:
                    return False
        return True
    return False


@router.get(
    "/plans/{plan_store}/{plan_id}/json",
    responses={200: {"content": {"application/json": {}}}},
)
def plan_json(
    plan_store: str,
    plan_id: str,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    """
    A plan's JSON as the worker keeps it in the store, with sensitive values
    removed by the worker; only where the plan's group or store shows full
    plans.
    """
    row = queries.plan_row(session, scope, plan_store, plan_id)
    if row is None:
        raise HTTPException(404, f"no plan {plan_id} in {plan_store}")
    reader = request.app.state.full_plans
    gzipped = _accepts_gzip(request.headers.get("accept-encoding", ""))
    at = PlanAt(row.store, row.deployment, row.definition, row.plan_id)
    state, body = reader.download(at, gzipped) if reader else ("off", None)
    if state == "too_large":
        raise HTTPException(413, f"the plan JSON of {plan_id} is over its size limit")
    if state == "unreadable":
        raise HTTPException(502, f"the plan JSON of {plan_id} can't be read")
    if state == "busy":
        raise HTTPException(
            503, "the console is reading other plan JSON", {"Retry-After": "10"}
        )
    if body is None:
        raise HTTPException(404, f"no full plan for {plan_id} in {plan_store}")
    headers = {
        "Content-Disposition": f'attachment; filename="{_file_name(plan_id)}.json"',
        "Cache-Control": "private, no-store",
        "Vary": "Accept-Encoding",
    }
    if gzipped:
        headers["Content-Encoding"] = "gzip"
    return Response(body, media_type="application/json", headers=headers)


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


def trigger_blocked_reason(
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
        why = _apply_blocked_reason(plan, newer)
    return why


def _apply_blocked_reason(plan: queries.PlanView, newer: bool) -> Optional[str]:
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


def unfiltered_scope(scope: Scope) -> Scope:
    """A scope for a whole run: what the caller may see, whatever filters are set."""
    return Scope(resolver=scope.resolver, allowed=scope.allowed)


def run_preview(
    request: Request,
    session: Session,
    scope: Scope,
    run_id: str,
    action: str,
    now: datetime,
) -> Tuple[queries.RunPlans, BatchCheck, List[Tuple[queries.PlanView, str]]]:
    """A run, the batch a bulk trigger would send, and every skipped plan with why."""
    run = queries.load_run_plans(session, scope, run_id, now)
    if run is None:
        raise HTTPException(404, f"no plans for run {run_id}")
    ready, skipped = split_run_plans(
        request.app.state.actions, request.state.principal, run, action
    )
    return (run, *_batch_preview(request, run.plans, ready, skipped, action, now))


def split_run_plans(
    actions: Optional[Actions],
    principal: Optional[Principal],
    run: queries.RunPlans,
    action: str,
) -> Tuple[List[queries.RunPlan], List[Tuple[object, str]]]:
    """A run's plans a bulk trigger would check and send, and the rest with why not."""
    return _candidates(actions, principal, run.plans, action, once=False)


def set_candidates(
    actions: Optional[Actions],
    principal: Optional[Principal],
    plans: queries.PlanSet,
    action: str,
) -> Tuple[List[queries.RunPlan], List[Tuple[object, str]]]:
    """
    The plans of a filtered set a bulk trigger would check and send, and the
    rest with why not. Each definition gets one message, from its newest
    plan that can be sent.
    """
    ready, skipped = _candidates(actions, principal, plans.plans, action, once=True)
    skipped.extend((h, "it has no pending plan") for h in plans.without_plan)
    return ready, skipped


def _candidates(actions, principal, items, action, once):
    ready, skipped, sent = [], [], {}
    for item in items:
        key = (item.plan.store, item.plan.deployment, item.plan.definition)
        why = trigger_blocked_reason(actions, principal, item.plan, action, item.newer)
        if not why and once and key in sent:
            why = f"a newer plan of it is {sent[key]} instead"
        if why:
            skipped.append((item.plan, why))
        else:
            sent[key] = "re-planned" if action == "plan" else "applied"
            ready.append(item)
    return ready, skipped


def set_preview(request: Request, plans: queries.PlanSet, action: str, now):
    """The batch a bulk trigger over a filtered set would send, and every skipped item with why."""
    ready, skipped = set_candidates(
        request.app.state.actions, request.state.principal, plans, action
    )
    return _batch_preview(request, plans.plans, ready, skipped, action, now)


def _batch_preview(request, items, ready, skipped, action, now):
    batch = request.app.state.actions.trigger_batch_preview(
        request.state.principal,
        [(i.plan.store, i.plan.plan_id) for i in ready],
        action,
        now,
        lambda store, plan_id: _plan_url(request, store, plan_id),
    )
    by_plan = {(i.plan.store, i.plan.plan_id): i.plan for i in items}
    return batch, skipped + [
        (by_plan[(c.target.store, c.target.target)], c.refused) for c in batch.skipped
    ]


def _filter_text(scope: Optional[Scope] = None, **filters) -> str:
    """The filters and scope a bulk trigger used, for its audit entries."""
    shown = [
        k if v is True else f"{k}={v}"
        for k, v in filters.items()
        if v not in (None, "", False)
    ]
    if "status" in filters and filters["status"] is None:
        shown.insert(0, "status=all")
    if scope is not None:
        for name, values in (
            ("store", scope.stores),
            ("deployment", scope.deployments),
            ("group", scope.groups),
        ):
            shown.extend(f"{name}={v}" for v in values)
        if scope.definition_pattern:
            shown.append(f"definitions={scope.definition_pattern}")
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
    digest: Optional[str] = Field(
        None,
        max_length=64,
        description="The preview's digest; nothing is sent when the plans "
        "that would be sent are not the ones previewed",
    )
    new_run_id: Optional[str] = Field(
        None, max_length=64, description="Re-plan: the preview's new run id"
    )


class PlanRef(BaseModel):
    store: str
    plan_id: str
    deployment: str
    definition: str


class SkippedPlan(BaseModel):
    store: str
    # empty for a definition skipped because it has no pending plan
    plan_id: Optional[str] = None
    deployment: str
    definition: str
    reason: str


class RunTriggerPreview(BaseModel):
    action: str
    expected: int
    digest: str
    new_run_id: Optional[str] = None
    send: List[PlanRef]
    skipped: List[SkippedPlan]
    broken: List[SkippedPlan]


@router.get(
    "/runs/{run_id}/{action}/preview",
    response_model=RunTriggerPreview,
    tags=["actions"],
)
def run_trigger_preview(
    run_id: str,
    action: str,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    actions: Actions = Depends(get_actions),
    now: datetime = Depends(get_now),
):
    """
    What `POST` would send for the run, without sending: the plans it would
    send, the ones it would skip with why, and the `expected` count,
    `digest` and re-plan `new_run_id` to send back. Messages that can't be
    rendered are in `broken`; any of them blocks the batch.
    """
    trigger = triggers.BY_VERB.get(action)
    if trigger is None:
        raise HTTPException(404, f"no run action {action}")
    _, batch, skipped = run_preview(
        request, session, unfiltered_scope(scope), run_id, trigger, now
    )
    return _preview_model(action, batch, skipped)


def _preview_model(action: str, batch, skipped) -> RunTriggerPreview:
    """A bulk trigger's preview, as the API returns it."""
    broken = {(c.target.store, c.target.target) for c in batch.broken}

    def ref(target):
        return dict(
            store=target.store,
            plan_id=target.target,
            deployment=target.deployment,
            definition=target.definition,
        )

    return RunTriggerPreview(
        action=action,
        expected=len(batch.ready),
        digest=batch.digest,
        new_run_id=batch.new_run_id,
        send=[PlanRef(**ref(c.target)) for c in batch.ready],
        skipped=[
            SkippedPlan(
                store=p.store,
                plan_id=getattr(p, "plan_id", None),
                deployment=p.deployment,
                definition=p.definition,
                reason=why,
            )
            for p, why in skipped
            if (p.store, getattr(p, "plan_id", None)) not in broken
        ],
        broken=[SkippedPlan(**ref(c.target), reason=c.refused) for c in batch.broken],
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
    all. Scope filters are ignored: a run is acted on whole, within the
    groups the caller sees. Each plan is checked against its store first and
    sent on its own; plans that fail their checks are skipped. Nothing is
    sent when a message can't be rendered, the number to send is not
    `expected`, or the plans differ from the preview's `digest`. The outcome
    is `done`, or `partial` when some sends failed. Every send is audited.
    """
    trigger = triggers.BY_VERB.get(action)
    if trigger is None:
        raise HTTPException(404, f"no run action {action}")
    run = queries.load_run_plans(session, unfiltered_scope(scope), run_id, now)
    if run is None:
        raise HTTPException(404, f"no plans for run {run_id}")
    ready, _ = split_run_plans(actions, principal, run, trigger)
    # the sends write the audit log, which a reader left open would block
    session.close()
    return _send_batch(
        request, actions, principal, ready, trigger, body, now, f"for run {run_id}"
    )


def _send_batch(request, actions, principal, ready, action, body, now, what):
    try:
        result = actions.trigger_batch(
            principal,
            [(i.plan.store, i.plan.plan_id) for i in ready],
            action,
            now,
            lambda store, plan_id: _plan_url(request, store, plan_id),
            body.expected,
            f"{triggers.LABELS[action].lower()} all {what}",
            digest=body.digest,
            new_run_id=body.new_run_id,
        )
    except ActionError as e:
        raise HTTPException(e.status, str(e))
    return asdict(result)


def _send_set(request, actions, principal, plans, verb, body, now, what):
    if verb not in triggers.BY_VERB:
        raise HTTPException(404, f"no bulk action {verb}")
    action = triggers.BY_VERB[verb]
    if plans.truncated:
        raise HTTPException(
            422, f"more than {queries.BULK_LIMIT} matches; narrow the filters"
        )
    ready, _ = set_candidates(actions, principal, plans, action)
    return _send_batch(request, actions, principal, ready, action, body, now, what)


def _preview_set(request, plans, verb, now) -> RunTriggerPreview:
    action = triggers.BY_VERB.get(verb)
    if action is None:
        raise HTTPException(404, f"no bulk action {verb}")
    if plans.truncated:
        raise HTTPException(
            422, f"more than {queries.BULK_LIMIT} matches; narrow the filters"
        )
    batch, skipped = set_preview(request, plans, action, now)
    return _preview_model(verb, batch, skipped)


def plan_filters(
    status: Optional[str] = "pending",
    q: str = Query("", max_length=200),
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
    definition: Optional[str] = Query(None, max_length=255),
) -> dict:
    """The plans list's filters, as the list and its bulk triggers take them."""
    return dict(
        status=None if status in ("", "all") else status,
        q=q.strip(),
        siblings=siblings,
        deletes=deletes,
        over_ttl=over_ttl,
        local_modules=local_modules,
        outputs_only=outputs_only,
        definition=definition or None,
    )


def fleet_filters(
    health: Optional[str] = None,
    changes: Optional[str] = None,
    q: str = Query("", max_length=200),
    unreported: bool = False,
) -> dict:
    """Fleet's filters, as the screen and its bulk triggers take them."""
    health = health or None
    changes = changes or None
    if health is not None and health not in queries.HEALTH_ORDER:
        raise HTTPException(422, f"unknown health {health}")
    if changes is not None and changes not in ("outputs", "resources"):
        raise HTTPException(422, f"unknown changes {changes}")
    if health != "changes":
        changes = None
    return dict(health=health, changes=changes, q=q.strip(), unreported=unreported)


def _fleet_text(scope: Scope, filters: dict) -> str:
    """Fleet's filters for an audit entry; no health filter means those needing attention."""
    shown = dict(filters, health=filters["health"] or "needs-attention")
    return _filter_text(scope, **shown)


def fleet_set(session, scope, now, filters) -> queries.PlanSet:
    matched = queries.fleet_matches(
        queries.definition_healths(session, scope, now), **filters
    )
    return queries.fleet_set(session, scope, now, matched)


@router.get(
    "/bulk/plans/{verb}/preview", response_model=RunTriggerPreview, tags=["actions"]
)
def plans_trigger_preview(
    verb: str,
    request: Request,
    filters: dict = Depends(plan_filters),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    actions: Actions = Depends(get_actions),
    now: datetime = Depends(get_now),
):
    """What `POST` would send for these plans list filters, without sending."""
    plans = queries.plan_set(session, scope, now, **filters)
    return _preview_set(request, plans, verb, now)


@router.get(
    "/bulk/fleet/{verb}/preview", response_model=RunTriggerPreview, tags=["actions"]
)
def fleet_trigger_preview(
    verb: str,
    request: Request,
    filters: dict = Depends(fleet_filters),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    actions: Actions = Depends(get_actions),
    now: datetime = Depends(get_now),
):
    """What `POST` would send for these Fleet filters, without sending."""
    return _preview_set(request, fleet_set(session, scope, now, filters), verb, now)


@router.post("/bulk/plans/{verb}", tags=["actions"])
def plans_trigger(
    verb: str,
    body: RunTrigger,
    request: Request,
    filters: dict = Depends(plan_filters),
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
    plans = queries.plan_set(session, scope, now, **filters)
    session.close()
    return _send_set(
        request,
        actions,
        principal,
        plans,
        verb,
        body,
        now,
        f"matching plans ({_filter_text(scope, **filters)})",
    )


@router.post("/bulk/fleet/{verb}", tags=["actions"])
def fleet_trigger(
    verb: str,
    body: RunTrigger,
    request: Request,
    filters: dict = Depends(fleet_filters),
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
    plans = fleet_set(session, scope, now, filters)
    session.close()
    return _send_set(
        request,
        actions,
        principal,
        plans,
        verb,
        body,
        now,
        f"matching definitions ({_fleet_text(scope, filters)})",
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
