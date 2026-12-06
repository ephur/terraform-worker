"""Server-rendered screens, one per API view, refreshed in place with htmx."""

import json
from dataclasses import replace
from datetime import datetime
from importlib import resources
from typing import Optional
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from tfworker.util.duration import format_duration

from . import db, queries, triggers
from .actions import ActionError
from .api import (
    _filter_text,
    _plan_url,
    get_now,
    get_scope,
    get_session,
    run_candidates,
    set_candidates,
    stale_after,
    trigger_why,
)
from .queries import Scope

templates = Jinja2Templates(
    directory=str(resources.files("tfworker_console") / "templates")
)
templates.env.globals["format_duration"] = format_duration
router = APIRouter(include_in_schema=False)

FLEET_PAGE_SIZE = 48
# how Fleet splits the definitions with changes
CHANGE_KINDS = ("outputs", "resources")
# activity entries sent per deployment on a definition page
ACTIVITY_ROWS = 50
PLANS_PAGE_SIZE = 50
# resources a plan page lists per action before offering the rest
PLAN_GROUP_ROWS = 200


def _scope_pairs(scope: Scope) -> list:
    return (
        [("store", s) for s in scope.stores]
        + [("deployment", d) for d in scope.deployments]
        + [("group", g) for g in scope.groups]
        + (
            [("definitions", scope.definition_pattern)]
            if scope.definition_pattern
            else []
        )
    )


def _link(scope: Scope):
    """Builds a link that keeps the scope and adds a page's own parameters."""

    def link(path: str, **params) -> str:
        pairs = _scope_pairs(scope) + [
            (key, value) for key, value in params.items() if value not in (None, "")
        ]
        return path + (f"?{urlencode(pairs)}" if pairs else "")

    return link


def _filters(request: Request, scope: Scope) -> list:
    """
    Each active filter with a link to this screen without it, so a filter
    carried along by the nav links is always visible and easy to drop.
    """
    active = (
        [("group", g) for g in scope.groups]
        + [("store", s) for s in scope.stores]
        + [("deployment", d) for d in scope.deployments]
        + (
            [("definitions", scope.definition_pattern)]
            if scope.definition_pattern
            else []
        )
    )
    path = request.url.path
    # whatever else the screen was asked for, such as a status, stays
    others = _unscoped(request)
    return [
        {
            "kind": kind,
            "value": value,
            "error": scope.definition_error if kind == "definitions" else None,
            "without": path
            + (
                "?" + urlencode(rest)
                if (rest := [f for f in active if f != (kind, value)] + others)
                else ""
            ),
        }
        for kind, value in active
    ]


def _unscoped(request: Request) -> list:
    """The query's parameters other than the scope filters, such as a status."""
    return [
        (k, v)
        for k, v in request.query_params.multi_items()
        if k not in ("group", "store", "deployment", "definitions")
    ]


def _render(request: Request, name: str, session: Session, scope: Scope, **context):
    visible = Scope(resolver=scope.resolver, allowed=scope.allowed)
    deployments = session.execute(
        select(db.Deployment.store, db.Deployment.name)
        .where(*visible.where(db.Deployment, db.Deployment.name))
        .order_by(db.Deployment.store, db.Deployment.name)
    ).all()
    # htmx swaps the page below <body> when a picker changes, but a history
    # restore needs the whole document back
    partial = (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    )
    response = templates.TemplateResponse(
        request,
        name,
        {
            "partial": partial,
            "principal": getattr(request.state, "principal", None),
            "dev_mode": request.app.state.settings.auth == "none",
            "no_stores": request.app.state.no_stores,
            "actions_enabled": request.app.state.actions is not None,
            "scope": scope,
            "stores": sorted({store for store, _ in deployments}),
            "groups": [
                name
                for name in scope.resolver.names
                if scope.allowed is None or name in scope.allowed
            ],
            "all_deployments": sorted({name for _, name in deployments}),
            "filters": _filters(request, scope),
            "unscoped_query": urlencode(_unscoped(request)),
            # a scope change keeps the screen's own filters, from the first page
            "picker_keeps": [(k, v) for k, v in _unscoped(request) if k != "page"],
            # appended to links so the scope follows navigation
            "scope_query": urlencode(_scope_pairs(scope)),
            "scope_pairs": _scope_pairs(scope),
            "link": _link(scope),
            "trigger_states": _trigger_states(request),
            **context,
        },
    )
    response.headers["Vary"] = "HX-Request"
    return response


def _trigger_states(request: Request):
    """
    Which trigger buttons a plan gets: none when its store has no triggers,
    otherwise each action with why it is disabled.
    """
    actions = request.app.state.actions
    principal = getattr(request.state, "principal", None)

    def states(plan, newer: bool = False) -> list:
        if actions is None or plan.store not in actions.stores:
            return []
        config = actions.stores[plan.store].triggers
        if config.spec("apply") is None and config.spec("plan") is None:
            return []
        return [
            {
                "action": action,
                "verb": triggers.VERBS[action],
                "label": triggers.LABELS[action],
                "why": trigger_why(actions, principal, plan, action, newer),
            }
            for action in triggers.ACTIONS
        ]

    return states


def _matches(item: queries.DefinitionHealth, needle: str) -> bool:
    return any(
        needle in value.lower()
        for value in (item.definition, item.deployment, item.group, item.store)
    )


@router.get("/", response_class=HTMLResponse)
def fleet_page(
    request: Request,
    health: Optional[str] = None,
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
    unreported: bool = False,
    changes: Optional[str] = None,
):
    if health not in queries.HEALTH_ORDER:
        health = None
    if health != "changes" or changes not in CHANGE_KINDS:
        changes = None
    scoped = queries.definition_healths(session, scope, now)
    needle = q.strip().lower()
    everything = [h for h in scoped if _matches(h, needle)] if needle else scoped
    items = queries.fleet_matches(everything, health, changes, unreported=unreported)
    change_counts = {}
    if health == "changes":
        split = queries.fleet_matches(everything, health)
        change_counts = {
            "outputs": sum(h.outputs_only for h in split),
            "resources": sum(not h.outputs_only for h in split),
        }
    pages = max(1, -(-len(items) // FLEET_PAGE_SIZE))
    page = min(page, pages)
    start = (page - 1) * FLEET_PAGE_SIZE
    return _render(
        request,
        "fleet.html",
        session,
        scope,
        counts=queries.count_healths(everything),
        total=len(everything),
        health=health,
        q=q.strip(),
        items=items[start : start + FLEET_PAGE_SIZE],
        matched=len(items),
        first=start + 1,
        page=page,
        pages=pages,
        unreported=unreported,
        changes=changes,
        change_counts=change_counts,
        bulk_counts=_bulk_counts(
            request, lambda: queries.fleet_set(session, scope, now, items)
        ),
        bulk_args=_fleet_args(
            dict(health=health, changes=changes, q=q.strip(), unreported=unreported)
        ),
        notice=request.session.pop("notice", None),
        **_deployment_section(session, scope, now, scoped, everything, health, needle),
    )


def _deployment_section(session, scope, now, scoped, matched, health, needle) -> dict:
    """
    Deployments by group, narrowed by the screen's health filter and search.
    A deployment scope still lists its siblings, so another can be picked.
    """
    if scope.deployments:
        summaries = queries.deployments(session, replace(scope, deployments=[]), now)
    else:
        summaries = queries.deployments(session, scope, now, scoped)
    owners = {(h.store, h.deployment) for h in matched}
    sections: dict = {}
    for d in summaries:
        if health and not d.counts.get(health):
            continue
        if (
            needle
            and (d.store, d.deployment) not in owners
            and not any(
                needle in (value or "").lower()
                for value in (d.deployment, d.record_name, d.group, d.store)
            )
        ):
            continue
        sections.setdefault(d.group, []).append(d)
    return {
        "deployment_total": len(summaries),
        "deployment_groups": _sections(sections, scope),
    }


def _sections(sections: dict, scope: Scope) -> list:
    return [
        {
            "group": name,
            "policy": scope.resolver.group(name),
            "deployments": members,
            "definitions": sum(d.definitions for d in members),
            "counts": {
                h: sum(d.counts.get(h, 0) for d in members)
                for h in queries.HEALTH_ORDER
            },
        }
        for name, members in sections.items()
    ]


@router.get("/definitions/{name:path}", response_class=HTMLResponse)
def definition_page(
    name: str,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
    stale: float = Depends(stale_after),
):
    view = queries.definition(session, scope, name, now, stale)
    if view is None:
        raise HTTPException(404, f"no definition named {name}")
    return _render(
        request,
        "definition.html",
        session,
        scope,
        view=view,
        **_definition_rows(session, scope, view),
    )


def _definition_rows(session: Session, scope: Scope, view) -> dict:
    """Each deployment's newest activity."""
    timeline_by = {}
    for d in view.deployments:
        here = replace(
            scope, stores=[d.health.store], deployments=[d.health.deployment]
        )
        timeline_by[(d.health.store, d.health.deployment)] = queries.timeline(
            session, here, view.definition, ACTIVITY_ROWS
        )
    return {"timeline_by": timeline_by}


@router.get("/plans", response_class=HTMLResponse)
def plans_page(
    request: Request,
    status: Optional[str] = "pending",
    q: str = Query("", max_length=200),
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
    page: int = Query(1, ge=1),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    status = None if status in ("", "all") else status

    def shown_page(number: int) -> queries.PlanPage:
        return queries.plan_page(
            session,
            scope,
            now,
            status,
            q,
            siblings,
            deletes,
            over_ttl,
            local_modules,
            offset=(number - 1) * PLANS_PAGE_SIZE,
            limit=PLANS_PAGE_SIZE,
            outputs_only=outputs_only,
        )

    shown = shown_page(page)
    pages = max(1, -(-shown.total // PLANS_PAGE_SIZE))
    if page > pages:
        page = pages
        shown = shown_page(page)
    start = (page - 1) * PLANS_PAGE_SIZE
    return _render(
        request,
        "plans.html",
        session,
        scope,
        status=status or "all",
        q=q.strip(),
        flags={
            "siblings": siblings,
            "deletes": deletes,
            "over_ttl": over_ttl,
            "local_modules": local_modules,
            "outputs_only": outputs_only,
        },
        notice=request.session.pop("notice", None),
        bulk_counts=_bulk_counts(
            request,
            lambda: queries.plan_set(
                session,
                scope,
                now,
                status,
                q.strip(),
                siblings,
                deletes,
                over_ttl,
                local_modules,
                outputs_only,
            ),
        ),
        bulk_args=_plan_args(
            _plan_filters(
                status or "all",
                q,
                siblings,
                deletes,
                over_ttl,
                local_modules,
                outputs_only,
            )
        ),
        shown=shown,
        plans=shown.plans,
        first=start + 1,
        page=page,
        pages=pages,
    )


@router.get("/plans/{plan_store}/{plan_id}/changes", response_class=HTMLResponse)
def plan_changes_fragment(
    plan_store: str,
    plan_id: str,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    preview = queries.plan_preview(session, scope, plan_store, plan_id)
    if preview is None:
        raise HTTPException(404, f"no plan {plan_id} in {plan_store}")
    return templates.TemplateResponse(
        request,
        "_plan_changes.html",
        {
            "changes": preview.resources,
            "outputs": preview.outputs,
            "store": plan_store,
            "plan_id": plan_id,
            "link": _link(scope),
        },
    )


@router.get("/plans/{plan_store}/{plan_id}", response_class=HTMLResponse)
def plan_page(
    plan_store: str,
    plan_id: str,
    request: Request,
    show: str = Query("", pattern="^(all)?$"),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    view = queries.plan(
        session,
        scope,
        plan_store,
        plan_id,
        now,
        cap=None if show == "all" else PLAN_GROUP_ROWS,
    )
    if view is None:
        raise HTTPException(404, f"no plan {plan_id} in {plan_store}")
    return _render(
        request,
        "plan.html",
        session,
        scope,
        view=view,
        newer=any(s.created_at > view.plan.created_at for s in view.siblings),
        notice=request.session.pop("notice", None),
    )


@router.get("/plans/{plan_store}/{plan_id}/{verb}", response_class=HTMLResponse)
def trigger_page(
    plan_store: str,
    plan_id: str,
    verb: str,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """Confirm an apply or re-plan, with the message it would send."""
    action = triggers.BY_VERB.get(verb)
    actions = request.app.state.actions
    if action is None or actions is None:
        raise HTTPException(404, f"no page {verb} for plan {plan_id}")
    view = queries.plan(session, scope, plan_store, plan_id, now, cap=1)
    if view is None:
        raise HTTPException(404, f"no plan {plan_id} in {plan_store}")
    check = actions.trigger_preview(
        request.state.principal,
        plan_store,
        plan_id,
        action,
        now,
        _plan_url(request, plan_store, plan_id),
    )
    return _render(
        request,
        "trigger.html",
        session,
        scope,
        view=view,
        check=check,
        label=triggers.LABELS[action],
        verb=verb,
        message_text=check.message
        and json.dumps(check.message.body, indent=2, ensure_ascii=False),
    )


def _act(request: Request, page: str, act) -> RedirectResponse:
    """
    Run an action for a screen, then send the browser back to the screen
    with the outcome, so a reload doesn't repeat the action.
    """
    actions = request.app.state.actions
    if actions is None:
        notice = {"ok": False, "text": "the console is not connected to any stores"}
    else:
        try:
            notice = {"ok": True, "text": act(actions).message}
        except ActionError as e:
            notice = {"ok": False, "text": str(e)}
    request.session["notice"] = notice
    target = page + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(target, status_code=303)


# the scope's query parameters are named store and deployment, so the path's
# are named apart from them
@router.post("/plans/{plan_store}/{plan_id}/{action}", response_class=HTMLResponse)
def plan_action(
    plan_store: str,
    plan_id: str,
    action: str,
    request: Request,
    reason: str = Form(""),
    back: str = Form(""),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    page = "/plans"
    if back == "plan":
        page = f"/plans/{quote(plan_store, safe='')}/{quote(plan_id, safe='')}"
    if action in triggers.BY_VERB:
        return _act(
            request,
            page,
            lambda actions: actions.trigger(
                request.state.principal,
                plan_store,
                plan_id,
                triggers.BY_VERB[action],
                now,
                _plan_url(request, plan_store, plan_id),
            ),
        )
    return _act(
        request,
        page,
        lambda actions: actions.plan(
            request.state.principal, plan_store, plan_id, action, now, reason[:1000]
        ),
    )


@router.get("/locks", response_class=HTMLResponse)
def locks_page(
    request: Request,
    state: Optional[str] = Query(None, pattern="^(live|stale)?$"),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
    stale: float = Depends(stale_after),
):
    return _render(
        request,
        "locks.html",
        session,
        scope,
        state=state,
        notice=request.session.pop("notice", None),
        locks=queries.locks(session, scope, now, stale, state or None),
    )


@router.post(
    "/locks/{lock_store}/{lock_deployment}/{definition:path}/force-unlock",
    response_class=HTMLResponse,
)
def force_unlock(
    lock_store: str,
    lock_deployment: str,
    definition: str,
    request: Request,
    lock_id: str = Form(..., max_length=255),
    confirm: str = Form(""),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    return _act(
        request,
        "/locks",
        lambda actions: actions.force_unlock(
            request.state.principal,
            lock_store,
            lock_deployment,
            definition,
            lock_id,
            confirm,
            now,
        ),
    )


@router.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    return _render(
        request, "audit.html", session, scope, entries=queries.audit(session, scope)
    )


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(
    run_id: str,
    request: Request,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """The plans a run id made, with Apply all current and Re-plan all."""
    run = queries.run_plans(session, scope, run_id, now)
    if run is None:
        raise HTTPException(404, f"no plans for run {run_id}")
    actions = request.app.state.actions
    principal = getattr(request.state, "principal", None)
    bulk = {
        action: run_candidates(actions, principal, run, action)
        for action in triggers.ACTIONS
    }
    return _render(
        request,
        "run.html",
        session,
        scope,
        run=run,
        apply_why={(i.plan.store, i.plan.plan_id): why for i, why in bulk["apply"][1]},
        counts={action: len(ready) for action, (ready, _) in bulk.items()},
        statuses=_count_by(run.plans),
        triggers_on=any(_trigger_states(request)(i.plan, i.newer) for i in run.plans),
        notice=request.session.pop("notice", None),
    )


def _count_by(items) -> dict:
    counts: dict = {}
    for item in items:
        status = (
            "superseded"
            if item.newer and item.plan.status == "pending"
            else item.plan.status
        )
        counts[status] = counts.get(status, 0) + 1
    return counts


def bulk_preview(batch, sort: str = "", order: str = "asc") -> dict:
    """
    What a bulk confirm page shows of a batch's messages: the fields they
    share, one row per message with the fields that differ as columns, and
    the rows sorted by one of those columns.
    """
    sendable = batch.ready
    common, varying = triggers.shared([c.message.body for c in sendable])
    cols = triggers.columns([c.message for c in sendable], varying)
    rows = [
        {
            "check": c,
            "fields": triggers.fields(c.message.body),
            "text": json.dumps(c.message.body, indent=2, ensure_ascii=False),
        }
        for c in sendable
    ]
    if sort in cols:
        rows = _sorted_rows(rows, sort, order == "desc")
    else:
        sort = ""
    return {
        "rows": rows,
        "columns": cols,
        "hidden": [p for p in varying if p not in cols],
        "sort": sort,
        "order": order,
        "common_text": common is not None
        and json.dumps(common, indent=2, ensure_ascii=False),
    }


def _sorted_rows(rows: list, sort: str, desc: bool) -> list:
    """Rows by one field, numbers before text; rows without it last."""

    def key(row):
        value = row["fields"][sort]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return (0, value, "")
        return (1, 0, str(value))

    present = [r for r in rows if r["fields"].get(sort) is not None]
    missing = [r for r in rows if r["fields"].get(sort) is None]
    return sorted(present, key=key, reverse=desc) + missing


@router.get("/runs/{run_id}/{verb}", response_class=HTMLResponse)
def run_trigger_page(
    run_id: str,
    verb: str,
    request: Request,
    sort: str = Query("", max_length=255),
    order: str = Query("asc", pattern="^(asc|desc)$"),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """Confirm Apply all current or Re-plan all, with every message to be sent."""
    action = triggers.BY_VERB.get(verb)
    actions = request.app.state.actions
    if action is None or actions is None:
        raise HTTPException(404, f"no page {verb} for run {run_id}")
    run = queries.run_plans(session, scope, run_id, now)
    if run is None:
        raise HTTPException(404, f"no plans for run {run_id}")
    principal = request.state.principal
    ready, skipped = run_candidates(actions, principal, run, action)
    batch = actions.batch_preview(
        principal,
        [(i.plan.store, i.plan.plan_id) for i in ready],
        action,
        now,
        lambda store, plan_id: _plan_url(request, store, plan_id),
    )
    bulk = bulk_preview(batch, sort, order)
    by_plan = {(i.plan.store, i.plan.plan_id): i.plan for i in run.plans}
    return _render(
        request,
        "run_trigger.html",
        session,
        scope,
        run=run,
        batch=batch,
        bulk=bulk,
        skipped=[(i.plan, why) for i, why in skipped]
        + [
            (by_plan[(c.target.store, c.target.target)], c.refused)
            for c in batch.skipped
        ],
        groups=sorted({c.target.group for c in batch.ready}),
        label=triggers.LABELS[action],
        verb=verb,
        action=action,
        phrase=f"{verb} {len(batch.ready)}",
    )


@router.post("/runs/{run_id}/{verb}", response_class=HTMLResponse)
def run_trigger(
    run_id: str,
    verb: str,
    request: Request,
    expected: int = Form(0),
    confirm: str = Form(""),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    page = f"/runs/{quote(run_id, safe='')}"
    action = triggers.BY_VERB.get(verb)
    if action is None:
        raise HTTPException(404, f"no run action {verb}")
    run = queries.run_plans(session, scope, run_id, now)
    if run is None:
        raise HTTPException(404, f"no plans for run {run_id}")
    # the sends write the audit log, which a reader left open would block
    session.close()

    def act(actions):
        if " ".join(confirm.split()) != f"{verb} {expected}":
            raise ActionError(f"type {verb} {expected} to confirm")
        ready, _ = run_candidates(actions, request.state.principal, run, action)
        return actions.trigger_batch(
            request.state.principal,
            [(i.plan.store, i.plan.plan_id) for i in ready],
            action,
            now,
            lambda store, plan_id: _plan_url(request, store, plan_id),
            expected,
            f"{triggers.LABELS[action].lower()} all for run {run_id}",
        )

    return _act(request, page, act)


def _plan_filters(
    status: Optional[str] = "pending",
    q: str = Query("", max_length=200),
    siblings: bool = False,
    deletes: bool = False,
    over_ttl: bool = False,
    local_modules: bool = False,
    outputs_only: bool = False,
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
    )


def _plan_args(filters: dict) -> dict:
    """The plans list's query string for these filters."""
    status = filters["status"]
    args = {"status": "all" if status is None else status}
    if args["status"] == "pending":
        args = {}
    args.update({k: "true" for k, v in filters.items() if v is True})
    if filters["q"]:
        args["q"] = filters["q"]
    return args


def _fleet_filters(
    health: Optional[str] = None,
    changes: Optional[str] = None,
    q: str = Query("", max_length=200),
    unreported: bool = False,
) -> dict:
    if health not in queries.HEALTH_ORDER:
        health = None
    if health != "changes" or changes not in CHANGE_KINDS:
        changes = None
    return dict(health=health, changes=changes, q=q.strip(), unreported=unreported)


def _fleet_args(filters: dict) -> dict:
    args = {k: v for k, v in filters.items() if v and v is not True}
    if filters["unreported"]:
        args["unreported"] = "true"
    return args


def _fleet_set(session, scope, now, filters) -> queries.PlanSet:
    matched = queries.fleet_matches(
        queries.definition_healths(session, scope, now), **filters
    )
    return queries.fleet_set(session, scope, now, matched)


def _bulk_counts(request: Request, matches) -> Optional[dict]:
    """
    How many of a filtered screen's matches each bulk trigger would send,
    or None when no store has triggers.
    """
    actions = request.app.state.actions
    if actions is None or not any(
        store.triggers.spec(action) is not None
        for store in actions.stores.values()
        for action in triggers.ACTIONS
    ):
        return None
    principal = getattr(request.state, "principal", None)
    plans = matches()
    counts = {
        action: len(set_candidates(actions, principal, plans, action)[0])
        for action in triggers.ACTIONS
    }
    counts["total"] = plans.total
    counts["truncated"] = plans.truncated
    return counts


def _bulk_page(request, session, scope, now, plans, verb, sort, order, **page):
    """The confirm page of a bulk trigger over a filtered screen's matches."""
    action = triggers.BY_VERB.get(verb)
    actions = request.app.state.actions
    if action is None or actions is None:
        raise HTTPException(404, f"no bulk action {verb}")
    principal = request.state.principal
    ready, skipped = set_candidates(actions, principal, plans, action)
    batch = actions.batch_preview(
        principal,
        [(i.plan.store, i.plan.plan_id) for i in ready],
        action,
        now,
        lambda store, plan_id: _plan_url(request, store, plan_id),
    )
    by_plan = {(i.plan.store, i.plan.plan_id): i.plan for i in plans.plans}
    return _render(
        request,
        "bulk_trigger.html",
        session,
        scope,
        plans=plans,
        limit=queries.BULK_LIMIT,
        batch=batch,
        bulk=bulk_preview(batch, sort, order),
        skipped=skipped
        + [
            (by_plan[(c.target.store, c.target.target)], c.refused)
            for c in batch.skipped
        ],
        groups=sorted({c.target.group for c in batch.ready}),
        label=triggers.LABELS[action],
        verb=verb,
        action=action,
        phrase=f"{verb} {len(batch.ready)}",
        **page,
    )


def _bulk_send(request, plans, verb, expected, confirm, now, back, what):
    action = triggers.BY_VERB.get(verb)
    if action is None:
        raise HTTPException(404, f"no bulk action {verb}")

    def act(actions):
        if " ".join(confirm.split()) != f"{verb} {expected}":
            raise ActionError(f"type {verb} {expected} to confirm")
        if plans.truncated:
            raise ActionError(
                f"more than {queries.BULK_LIMIT} matches; narrow the filters"
            )
        ready, _ = set_candidates(actions, request.state.principal, plans, action)
        return actions.trigger_batch(
            request.state.principal,
            [(i.plan.store, i.plan.plan_id) for i in ready],
            action,
            now,
            lambda store, plan_id: _plan_url(request, store, plan_id),
            expected,
            f"{triggers.LABELS[action].lower()} all {what}",
        )

    return _act(request, back, act)


@router.get("/bulk/plans/{verb}", response_class=HTMLResponse)
def plans_trigger_page(
    verb: str,
    request: Request,
    filters: dict = Depends(_plan_filters),
    sort: str = Query("", max_length=255),
    order: str = Query("asc", pattern="^(asc|desc)$"),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """Confirm Apply all or Re-plan all over every plan the plans list matches."""
    args = _plan_args(filters)
    return _bulk_page(
        request,
        session,
        scope,
        now,
        queries.plan_set(session, scope, now, **filters),
        verb,
        sort,
        order,
        source="plans",
        back="/plans",
        args=args,
        filter_text=_filter_text(**filters),
    )


@router.post("/bulk/plans/{verb}", response_class=HTMLResponse)
def plans_trigger(
    verb: str,
    request: Request,
    filters: dict = Depends(_plan_filters),
    expected: int = Form(0),
    confirm: str = Form(""),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    plans = queries.plan_set(session, scope, now, **filters)
    # the sends write the audit log, which a reader left open would block
    session.close()
    return _bulk_send(
        request,
        plans,
        verb,
        expected,
        confirm,
        now,
        "/plans",
        f"matching plans ({_filter_text(**filters)})",
    )


@router.get("/bulk/fleet/{verb}", response_class=HTMLResponse)
def fleet_trigger_page(
    verb: str,
    request: Request,
    filters: dict = Depends(_fleet_filters),
    sort: str = Query("", max_length=255),
    order: str = Query("asc", pattern="^(asc|desc)$"),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    """Confirm Apply all or Re-plan all over every definition Fleet matches."""
    return _bulk_page(
        request,
        session,
        scope,
        now,
        _fleet_set(session, scope, now, filters),
        verb,
        sort,
        order,
        source="fleet",
        back="/",
        args=_fleet_args(filters),
        filter_text=_filter_text(**filters),
    )


@router.post("/bulk/fleet/{verb}", response_class=HTMLResponse)
def fleet_trigger(
    verb: str,
    request: Request,
    filters: dict = Depends(_fleet_filters),
    expected: int = Form(0),
    confirm: str = Form(""),
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
    now: datetime = Depends(get_now),
):
    plans = _fleet_set(session, scope, now, filters)
    session.close()
    return _bulk_send(
        request,
        plans,
        verb,
        expected,
        confirm,
        now,
        "/",
        f"matching definitions ({_filter_text(**filters)})",
    )


@router.get("/runs", response_class=HTMLResponse)
def runs_page(
    request: Request,
    status: Optional[str] = None,
    session: Session = Depends(get_session),
    scope: Scope = Depends(get_scope),
):
    return _render(
        request,
        "runs.html",
        session,
        scope,
        status=status,
        runs=queries.runs(session, scope, status or None),
    )
