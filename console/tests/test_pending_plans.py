import pytest
from sqlalchemy import func, select, text
from test_actions import client  # noqa: F401
from test_actions import world  # noqa: F401
from test_actions import (
    ADMIN,
    COUNTED_OUTPUTS,
    GROUPS,
    HOUR,
    NOW,
    PLAN_0,
    PLAN_1,
    PLAN_2,
    PLAN_3,
    PLAN_8,
    PLAN_9,
    PLAN_LAPSED,
    PLAN_OLD,
    UNRECORDED_OUTPUTS,
    manifest,
)
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from tfworker.report import (
    ChangeSummary,
    DefinitionResult,
    PhaseResult,
    PlanManifest,
    RunRecord,
)
from tfworker.report.models import (
    LOCAL_MODULE_TAG,
    BackendLocation,
    ModuleSource,
    OutputChange,
    ResourceChange,
)

from tfworker_console import db, plans, queries
from tfworker_console.migrate import upgrade
from tfworker_console.queries import Scope

RESOURCES = [
    ("aws_nat_gateway.b", ["delete", "create"], False),
    ("aws_route.legacy", ["delete"], False),
    ("aws_route_table.private", ["update"], False),
    ("aws_flow_log.vpc", ["create"], False),
    ("aws_route53_zone.internal", ["no-op"], True),
    ("aws_s3_bucket.logs", ["update"], True),
]


def changes(resources=RESOURCES) -> ChangeSummary:
    summary = ChangeSummary(
        resources=[
            ResourceChange(address=a, actions=actions, importing=importing)
            for a, actions, importing in resources
        ]
    )
    for rc in summary.resources:
        summary.add += "create" in rc.actions
        summary.change += "update" in rc.actions
        summary.destroy += "delete" in rc.actions
        summary.import_ += rc.importing
    return summary


def planned(plan_id=PLAN_1, created=NOW - HOUR, resources=RESOURCES, **fields):
    return manifest(
        plan_id=plan_id,
        run_id=f"run-{plan_id}",
        created=created,
        changes=changes(resources),
        **fields,
    )


def resource_rows(sessions, plan_id=None):  # noqa: F811
    with sessions() as session:
        query = select(db.PlanResource).order_by(
            db.PlanResource.plan_id, db.PlanResource.position
        )
        if plan_id:
            query = query.where(db.PlanResource.plan_id == plan_id)
        return [(r.plan_id, r.address, r.action) for r in session.scalars(query)]


def record(run_id, definition="network", local=False, apply=None, deployment="east"):
    phases = {"plan": PhaseResult(action="plan", status="succeeded")}
    if apply:
        phases["apply"] = PhaseResult(action="apply", status=apply[0], reason=apply[1])
    return RunRecord(
        record_id=f"rec-{deployment}-{run_id}",
        run_id=run_id,
        deployment=deployment,
        status="succeeded",
        started_at=NOW - 2 * HOUR,
        finished_at=NOW - HOUR,
        actions=["plan"],
        definitions=[
            DefinitionResult(
                definition=definition,
                state=BackendLocation(
                    backend="s3",
                    state_key=f"tf/{deployment}/{definition}/terraform.tfstate",
                ),
                phases=phases,
                module_sources=(
                    [ModuleSource(key="dev", source="../../dev", kind="local")]
                    if local
                    else []
                ),
                tags=[LOCAL_MODULE_TAG] if local else [],
            )
        ],
    )


def put_record(world, run):  # noqa: F811
    from test_reconcile import put

    put(
        world.s3,
        "state",
        f"tf/{run.deployment}/_tfworker/history/2026/11/runs/{run.record_id}.json",
        run.model_dump_json(by_alias=True),
    )


@pytest.mark.parametrize(
    "actions, importing, expected",
    [
        (["delete", "create"], False, "replace"),
        (["create", "delete"], False, "replace"),
        (["delete"], False, "delete"),
        (["update"], True, "update"),
        (["create"], False, "create"),
        (["no-op"], True, "import"),
        (["read"], False, "read"),
        ([], False, "no-op"),
    ],
)
def test_action_of(actions, importing, expected):
    assert plans.action_of(actions, importing) == expected


class TestProjection:
    def test_columns_come_from_the_manifest(self, world):  # noqa: F811
        world.add_plan(planned(destroy=True))
        world.reconcile()
        row = world.row()
        assert (row.run_id, row.storage, row.destroy, row.base_serial) == (
            f"run-{PLAN_1}",
            "backend",
            True,
            3,
        )
        assert (row.add_count, row.change_count, row.destroy_count) == (2, 2, 2)
        assert (row.import_count, row.resource_count) == (2, 6)
        assert row.expires_at == NOW + 7 * 24 * HOUR

    def test_only_pending_plans_keep_resource_rows(self, world, sessions):  # noqa: F811
        world.add_plan(planned())
        world.add_plan(planned(PLAN_2, plan_key="tf/east/network/b.tfplan"))
        world.reconcile()
        rows = resource_rows(sessions, PLAN_1)
        assert rows[0] == (PLAN_1, "aws_nat_gateway.b", "replace")
        assert [action for _, _, action in rows] == [
            "replace",
            "delete",
            "update",
            "create",
            "import",
            "update",
        ]
        world.actions().plan(ADMIN, "prod", PLAN_1, "discard", NOW, "no")
        assert resource_rows(sessions, PLAN_1) == []
        assert len(resource_rows(sessions, PLAN_2)) == 6

    def test_previews_keep_no_resource_rows(self, world, sessions):  # noqa: F811
        world.add_plan(planned(storage="preview"))
        world.reconcile()
        assert resource_rows(sessions) == []

    def test_a_vanished_plan_takes_its_resources(self, world, sessions):  # noqa: F811
        key = world.add_plan(planned())
        world.reconcile()
        assert resource_rows(sessions)
        world.s3.delete_object(Bucket="state", Key=key)
        world.reconcile()
        assert world.row() is None
        assert resource_rows(sessions) == []

    def test_rebuild_and_forgetting_a_deployment(self, world, sessions):  # noqa: F811
        from test_actions import GROUPS, STORE

        from tfworker_console.reconcile import Reconciler

        world.add_plan(planned())
        world.reconcile()
        Reconciler([STORE], sessions, lambda: NOW, GROUPS).rebuild()
        assert len(resource_rows(sessions)) == 6
        Reconciler([], sessions, lambda: NOW, GROUPS).reconcile_all()
        assert resource_rows(sessions) == []


def test_the_migration_fills_existing_plans(tmp_path):
    engine = db.engine_for(f"sqlite:///{tmp_path}/old.db")  # noqa: F811
    upgrade(engine, "0006")
    pending = planned()
    applied = planned(PLAN_2).moved("applying").moved("applied")
    with engine.begin() as connection:
        for m in (pending, applied):
            connection.execute(
                text(
                    "INSERT INTO plans (store, plan_id, deployment, definition, "
                    "status, created_at, body) VALUES (:s, :p, 'east', 'network', "
                    ":st, :c, :b)"
                ),
                {
                    "s": "prod",
                    "p": m.plan_id,
                    "st": m.status,
                    "c": m.created_at.isoformat(),
                    "b": m.model_dump_json(by_alias=True),
                },
            )
    upgrade(engine)
    sessions = db.session_factory(engine)  # noqa: F811
    with sessions() as session:
        row = session.get(db.Plan, ("prod", PLAN_1))
        assert (row.run_id, row.add_count, row.resource_count) == (
            f"run-{PLAN_1}",
            2,
            6,
        )
        assert row.expires_at == NOW + 7 * 24 * HOUR
        assert session.get(db.Plan, ("prod", PLAN_2)).destroy_count == 2
        counts = dict(
            session.execute(
                select(db.PlanResource.plan_id, func.count()).group_by(
                    db.PlanResource.plan_id
                )
            ).all()
        )
    assert counts == {PLAN_1: 6}


@pytest.fixture
def three(world):  # noqa: F811
    """Two sibling plans for network in east, one for dns, and an applied one."""
    world.add_plan(planned(PLAN_1, created=NOW - 2 * HOUR))
    world.add_plan(
        planned(
            PLAN_2,
            created=NOW - HOUR,
            plan_key="tf/east/network/b.tfplan",
            resources=RESOURCES[2:4],
            base_serial=3,
        )
    )
    world.add_plan(
        planned(
            PLAN_3,
            definition="dns",
            plan_key="tf/east/dns/terraform.tfplan",
            resources=[("aws_route53_record.www", ["update"], False)],
        )
    )
    world.add_plan(
        planned(PLAN_0, created=NOW - 9 * HOUR, plan_key="tf/east/network/c.tfplan")
        .moved("applying", run_id="run-apply")
        .moved("failed", run_id="run-apply", reason="terraform failed")
    )
    put_record(world, record(f"run-{PLAN_2}", local=True))
    put_record(world, record("run-apply", apply=("failed", "Error: limit exceeded")))
    world.reconcile()
    return world


def page(sessions, **kwargs):  # noqa: F811
    with sessions() as session:
        return queries.plan_page(session, Scope(), NOW, **kwargs)


class TestQueries:
    def test_siblings_are_counted(self, three, sessions):  # noqa: F811
        shown = page(sessions)
        by_id = {p.plan_id: p for p in shown.plans}
        assert set(by_id) == {PLAN_1, PLAN_2, PLAN_3}
        assert (by_id[PLAN_1].siblings, by_id[PLAN_2].siblings) == (1, 1)
        assert by_id[PLAN_3].siblings == 0
        assert (shown.pending, shown.with_siblings, shown.with_deletes) == (3, 2, 1)
        assert shown.by_deployment == {"prod/east": 3}
        # grouped by definition, newest first within one
        assert [p.plan_id for p in shown.plans] == [PLAN_3, PLAN_2, PLAN_1]

    def test_filters(self, three, sessions):  # noqa: F811
        def ids(**kwargs):
            return sorted(p.plan_id for p in page(sessions, **kwargs).plans)

        assert ids(siblings=True) == [PLAN_1, PLAN_2]
        assert ids(deletes=True) == [PLAN_1]
        assert ids(local_modules=True) == [PLAN_2]
        assert ids(over_ttl=True) == []
        assert ids(status=None) == [PLAN_0, PLAN_1, PLAN_2, PLAN_3]
        assert ids(status="failed") == [PLAN_0]

    def test_search_by_address_or_definition(self, three, sessions):  # noqa: F811
        shown = page(sessions, q="ROUTE_TABLE")
        assert sorted(p.plan_id for p in shown.plans) == [PLAN_1, PLAN_2]
        assert shown.plans[0].matched == ["aws_route_table.private"]
        assert [p.plan_id for p in page(sessions, q="dns").plans] == [PLAN_3]
        # a like wildcard is a literal
        assert page(sessions, q="%").plans == []

    def test_paging(self, three, sessions):  # noqa: F811
        shown = page(sessions, offset=1, limit=1)
        assert shown.total == 3 and [p.plan_id for p in shown.plans] == [PLAN_2]

    def test_plan_detail(self, three, sessions):  # noqa: F811
        with sessions() as session:
            view = queries.plan(session, Scope(), "prod", PLAN_1, NOW, cap=1)
        assert [(g.action, g.total, len(g.resources)) for g in view.changes] == [
            ("replace", 1, 1),
            ("delete", 1, 1),
            ("update", 2, 1),
            ("create", 1, 1),
            ("import", 1, 1),
        ]
        assert view.truncated
        assert [s.plan_id for s in view.siblings] == [PLAN_2]
        assert view.plan.siblings == 1 and view.apply is None
        assert view.base_lineage == "lineage-1"

    def test_a_failed_apply_shows_the_runs_error(self, three, sessions):  # noqa: F811
        with sessions() as session:
            view = queries.plan(session, Scope(), "prod", PLAN_0, NOW)
        assert view.apply.status == "failed"
        assert view.apply.run_id == "run-apply"
        assert view.apply.error == "Error: limit exceeded"
        assert view.plan.siblings == 0
        assert len(view.siblings) == 2

    def test_local_modules_and_run(self, three, sessions):  # noqa: F811
        with sessions() as session:
            view = queries.plan(session, Scope(), "prod", PLAN_2, NOW)
            assert queries.plan(session, Scope(), "prod", "nope", NOW) is None
            assert queries.plan_changes(session, Scope(), "prod", "nope") is None
            row = session.get(db.Plan, ("prod", PLAN_2))
            assert queries._plan_run(session, Scope(), row, None) == (None, None)
            riskiest = queries.plan_changes(session, Scope(), "prod", PLAN_1, 2)
        assert view.local_modules and view.run.run_id == f"run-{PLAN_2}"
        assert [c.address for c in riskiest] == [
            "aws_nat_gateway.b",
            "aws_route.legacy",
        ]

    def test_scope_hides_plans(self, three, sessions):  # noqa: F811
        sandbox = Scope(resolver=GROUPS, allowed={"Sandbox"})
        with sessions() as session:
            assert (
                queries.plan(session, Scope(stores=["dev"]), "prod", PLAN_1, NOW)
                is None
            )
            assert queries.plan(session, sandbox, "prod", PLAN_1, NOW) is None
            assert queries.plan_changes(session, sandbox, "prod", PLAN_1) is None
            assert queries.plans(session, sandbox, NOW, q="aws") == []
            shown = queries.plan_page(session, sandbox, NOW)
        assert (shown.total, shown.pending, shown.with_siblings) == (0, 0, 0)

    def test_run_ids_reused_in_other_deployments(self, three, sessions):  # noqa: F811
        world = three  # noqa: F811
        # the same run id in another deployment, newer and with local modules
        other = record(f"run-{PLAN_1}", local=True, deployment="west")
        other.started_at = NOW - HOUR / 2
        put_record(world, other)
        put_record(world, record(f"run-{PLAN_1}", definition="dns"))
        world.reconcile()
        with sessions() as session:
            view = queries.plan(session, Scope(), "prod", PLAN_1, NOW)
            rows = queries.plans(session, Scope(), NOW, local_modules=True)
        # the record with a part for this definition, in this deployment
        assert view.run.deployment == "east"
        assert not view.local_modules
        assert [p.plan_id for p in rows] == [PLAN_2]

    def test_over_ttl_and_expired(self, three, sessions):  # noqa: F811
        world = three  # noqa: F811
        world.add_plan(
            planned(
                PLAN_OLD,
                definition="cdn",
                created=NOW - 30 * HOUR,
                plan_key="tf/east/cdn/terraform.tfplan",
            )
        )
        world.add_plan(
            planned(
                PLAN_LAPSED,
                definition="edge",
                expires_at=NOW - HOUR,
                plan_key="tf/east/edge/terraform.tfplan",
            )
        )
        world.reconcile()
        with sessions() as session:
            found = queries.plans(session, Scope(resolver=GROUPS), NOW, over_ttl=True)
            shown = queries.plan_page(
                session, Scope(resolver=GROUPS), NOW, status="applied"
            )
        assert sorted(p.plan_id for p in found) == [PLAN_LAPSED, PLAN_OLD]
        # the counts are over pending plans whatever the status filter
        assert (shown.total, shown.pending, shown.over_ttl) == (0, 5, 2)

    def test_siblings_of_a_plan_not_pending(self, three, sessions):  # noqa: F811
        with sessions() as session:
            view = queries.plan(session, Scope(), "prod", PLAN_0, NOW)
        assert [s.siblings for s in view.siblings] == [1, 1]

    def test_definition_lists_every_pending_plan(self, three, sessions):  # noqa: F811
        world = three  # noqa: F811
        world.state()
        world.reconcile()
        with sessions() as session:
            view = queries.definition(session, Scope(), "network", NOW, 3600.0)
            fleet = queries.definition_healths(session, Scope(), NOW)
        (here,) = view.deployments
        assert [p.plan_id for p in here.pending_plans] == [PLAN_2, PLAN_1]
        assert here.pending_plan.plan_id == PLAN_2
        assert [c.address for c in here.preview] == [
            "aws_route_table.private",
            "aws_flow_log.vpc",
        ]
        (network,) = [h for h in fleet if h.definition == "network"]
        assert network.pending_count == 2


class TestScreens:
    def test_plans_page(self, three, client):  # noqa: F811
        page = client.get("/plans").text
        assert "+1 sibling" in page
        assert "with siblings" in page
        assert f'href="/plans/prod/{PLAN_1}"' in page
        assert f'hx-get="/plans/prod/{PLAN_1}/changes"' in page
        assert PLAN_0 not in page
        assert PLAN_0 in client.get("/plans?status=all").text
        searched = client.get("/plans?q=route_table").text
        assert "aws_route_table.private" in searched and PLAN_3 not in searched
        assert 'href="/plans?siblings=true"' in page
        assert PLAN_3 not in client.get("/plans?siblings=true").text

    def test_paging(self, three, client, monkeypatch):  # noqa: F811
        monkeypatch.setattr("tfworker_console.web.PLANS_PAGE_SIZE", 2)
        first = client.get("/plans").text
        assert "Showing 1–2 of 3" in first and 'href="/plans?page=2"' in first
        last = client.get("/plans?page=9").text
        assert "Showing 3–3 of 3" in last

    def test_changes_fragment(self, three, client):  # noqa: F811
        fragment = client.get(f"/plans/prod/{PLAN_1}/changes").text
        assert "aws_nat_gateway.b" in fragment and "<html" not in fragment
        assert client.get("/plans/prod/nope/changes").status_code == 404

    def test_plan_page(self, three, client, monkeypatch):  # noqa: F811
        monkeypatch.setattr("tfworker_console.web.PLAN_GROUP_ROWS", 1)
        page = client.get(f"/plans/prod/{PLAN_1}").text
        assert "What it changes" in page
        assert "aws_nat_gateway.b" in page
        assert "1 more not shown" in page
        assert "aws_s3_bucket.logs" not in page
        assert "aws_s3_bucket.logs" in client.get(f"/plans/prod/{PLAN_1}?show=all").text
        assert "Applying any one of them makes the others stale" in page
        assert 'name="back" value="plan"' in page
        assert client.get("/plans/prod/nope").status_code == 404

    def test_modules_have_their_own_section(self, world, client):  # noqa: F811
        world.add_plan(
            planned(
                module_sources=[
                    {
                        "key": "vpc",
                        "source": "git::https://example.com/vpc.git?ref=main",
                        "kind": "git",
                        "ref": "main",
                        "sha": "abcdef0123456789",
                    },
                    {"key": "dev", "source": "../../modules/dev", "kind": "local"},
                ]
            )
        )
        world.reconcile()
        page = client.get(f"/plans/prod/{PLAN_1}").text
        modules = page[page.index('id="modules-title"') : page.index("siblings-title")]
        assert "<code>git::https://example.com/vpc.git?ref=main</code>" in modules
        assert "abcdef0123" in modules and "local paths" in modules
        assert "aws_nat_gateway.b" not in modules
        assert "From the run" not in modules
        body = client.get(f"/api/v1/plans/prod/{PLAN_1}").json()
        assert body["modules_from"] == "manifest" and body["local_modules"] is True
        assert [m["key"] for m in body["module_sources"]] == ["vpc", "dev"]

    def test_a_manifest_with_no_modules(self, world, client):  # noqa: F811
        world.add_plan(planned(module_sources=[]))
        world.reconcile()
        page = client.get(f"/plans/prod/{PLAN_1}").text
        assert "The plan uses no modules." in page

    def test_older_manifests_take_modules_from_the_run(
        self, three, client  # noqa: F811
    ):
        page = client.get(f"/plans/prod/{PLAN_2}").text
        modules = page[page.index('id="modules-title"') : page.index("siblings-title")]
        assert "From the run that made the plan" in modules
        assert "local paths" in modules
        page = client.get(f"/plans/prod/{PLAN_3}").text
        modules = page[page.index('id="modules-title"') : page.index("siblings-title")]
        assert "Not recorded." in modules

    def test_failed_apply_on_the_plan_page(self, three, client):  # noqa: F811
        page = client.get(f"/plans/prod/{PLAN_0}").text
        assert "apply failed" in page and "Error: limit exceeded" in page
        assert "Only a pending plan can be applied" in page

    def test_an_action_returns_to_the_plan(self, three, client):  # noqa: F811
        three.state()
        done = client.post(f"/plans/prod/{PLAN_1}/recheck", data={"back": "plan"})
        assert done.url.path == f"/plans/prod/{PLAN_1}"
        page = done.text
        assert "still matches its state" in page
        assert "found the state unchanged" in page
        back = client.post(f"/plans/prod/{PLAN_1}/recheck")
        assert back.url.path == "/plans"

    def test_definition_and_fleet(self, three, client):  # noqa: F811
        three.state()
        three.reconcile()
        page = client.get("/definitions/network").text
        assert "2 pending plans" in page
        assert "All were made against serial 3" in page
        assert "Riskiest changes in the newest plan" in page
        assert "+1 sibling" in client.get("/?health=changes").text


class TestApi:
    def test_plan(self, three, client):  # noqa: F811
        body = client.get(f"/api/v1/plans/prod/{PLAN_1}").json()
        assert body["plan"]["siblings"] == 1
        assert [g["action"] for g in body["changes"]] == [
            "replace",
            "delete",
            "update",
            "create",
            "import",
        ]
        assert not body["truncated"]
        assert client.get("/api/v1/plans/prod/nope").status_code == 404

    def test_list_filters(self, three, client):  # noqa: F811
        rows = client.get("/api/v1/plans?q=nat_gateway&status=pending").json()
        assert [r["plan_id"] for r in rows] == [PLAN_1]
        assert rows[0]["matched"] == ["aws_nat_gateway.b"]
        rows = client.get("/api/v1/plans?siblings=true&deletes=true").json()
        assert [r["plan_id"] for r in rows] == [PLAN_1]
        rows = client.get("/api/v1/plans?local_modules=true&over_ttl=true").json()
        assert rows == []


def output_only(plan_id=PLAN_9, definition="dns", **fields):
    summary = ChangeSummary(
        outputs=[
            OutputChange(name="zone_id", actions=["update"]),
            OutputChange(name="old_name", actions=["delete"]),
        ],
        output_changes=2,
    )
    return manifest(
        plan_id=plan_id,
        run_id=f"run-{plan_id}",
        created=NOW - HOUR,
        changes=summary,
        definition=definition,
        plan_key=f"tf/east/{definition}/{plan_id}.tfplan",
        **fields,
    )


@pytest.fixture
def outputs(three):  # noqa: F811
    """`three`, plus a dns plan that only changes outputs and one for cache."""
    from test_actions import BUCKET
    from test_reconcile import put

    three.add_plan(output_only())
    three.add_plan(output_only(PLAN_8, definition="cache"))
    for definition in ("cache", "dns"):
        put(three.s3, BUCKET, f"tf/east/{definition}/terraform.tfstate", "{}")
    three.reconcile()
    return three


class TestOutputsOnly:
    def test_filter_and_count(self, outputs, sessions):  # noqa: F811
        shown = page(sessions, outputs_only=True)
        assert sorted(p.plan_id for p in shown.plans) == [PLAN_8, PLAN_9]
        assert all(p.outputs_only for p in shown.plans)
        assert shown.outputs_only == 2
        assert not any(p.outputs_only for p in page(sessions, deletes=True).plans)

    def test_plan_detail_lists_outputs(self, outputs, sessions):  # noqa: F811
        with sessions() as session:
            view = queries.plan(session, Scope(), "prod", PLAN_9, NOW)
            preview = queries.plan_preview(session, Scope(), "prod", PLAN_9)
            assert queries.plan_preview(session, Scope(), "prod", "nope") is None
            mixed = queries.plan(session, Scope(), "prod", PLAN_1, NOW)
        assert view.plan.outputs_only and view.changes == []
        assert [(o.name, o.actions) for o in view.outputs] == [
            ("zone_id", ["update"]),
            ("old_name", ["delete"]),
        ]
        assert preview.resources == [] and len(preview.outputs) == 2
        assert not mixed.plan.outputs_only and mixed.outputs == []

    def test_a_destroy_plan_is_not_outputs_only(self, world, sessions):  # noqa: F811
        world.add_plan(output_only(destroy=True))
        world.reconcile()
        assert page(sessions, outputs_only=True).plans == []

    def test_fleet_health(self, outputs, sessions):  # noqa: F811
        with sessions() as session:
            fleet = queries.definition_healths(session, Scope(), NOW)
        by_name = {h.definition: h for h in fleet}
        assert by_name["cache"].outputs_only
        # dns also has PLAN_3, which changes a resource
        assert not by_name["dns"].outputs_only
        assert not by_name["network"].outputs_only

    def test_screens(self, outputs, client):  # noqa: F811
        listed = client.get("/plans?outputs_only=true").text
        assert PLAN_9 in listed and PLAN_1 not in listed
        assert "outputs only" in listed
        assert 'href="/plans?outputs_only=true"' in client.get("/plans").text
        plan = client.get(f"/plans/prod/{PLAN_9}").text
        assert "Outputs · 2" in plan and "output.zone_id" in plan
        assert "2 outputs" in plan
        assert "output.old_name" in client.get(f"/plans/prod/{PLAN_9}/changes").text
        rows = client.get("/api/v1/plans?outputs_only=true").json()
        assert sorted(r["plan_id"] for r in rows) == [PLAN_8, PLAN_9]
        detail = client.get(f"/api/v1/plans/prod/{PLAN_9}").json()
        assert [o["name"] for o in detail["outputs"]] == ["zone_id", "old_name"]

    def test_fleet_split(self, outputs, client):  # noqa: F811
        changes = client.get("/?health=changes").text
        assert "Outputs only (1)" in changes and "Resource changes (2)" in changes
        only = client.get("/?health=changes&changes=outputs").text
        assert ">cache<" in only and ">network<" not in only
        rest = client.get("/?health=changes&changes=resources").text
        assert ">network<" in rest and ">cache<" not in rest
        # the split only applies to changes
        assert "Outputs only (" not in client.get("/?health=ok&changes=outputs").text

    def test_status_event_shows_output_count(self, world, sessions):  # noqa: F811
        event = queries._event(
            {
                "run_id": "r",
                "at": NOW,
                "changes": {"add": 0, "change": 0, "destroy": 0, "output_changes": 3},
            }
        )
        assert event.outputs == 3


class TestOutputsOnlyEdges:
    def test_scope_hides_them(self, outputs, sessions):  # noqa: F811
        sandbox = Scope(resolver=GROUPS, allowed={"Sandbox"})
        with sessions() as session:
            assert queries.plan_preview(session, sandbox, "prod", PLAN_9) is None
            shown = queries.plan_page(session, sandbox, NOW, outputs_only=True)
            healths = queries.definition_healths(session, sandbox, NOW)
        assert (shown.total, shown.outputs_only) == (0, 0)
        assert not any(h.outputs_only for h in healths)

    def test_expired_plans_leave_fleet(self, world, sessions):  # noqa: F811
        from test_actions import BUCKET
        from test_reconcile import put

        world.add_plan(output_only(expires_at=NOW - HOUR))
        put(world.s3, BUCKET, "tf/east/dns/terraform.tfstate", "{}")
        world.reconcile()
        with sessions() as session:
            (dns,) = [
                h
                for h in queries.definition_healths(session, Scope(), NOW)
                if h.definition == "dns"
            ]
        assert not dns.outputs_only
        assert page(sessions, outputs_only=True).outputs_only == 1

    def test_names_not_recorded(self, world, client):  # noqa: F811
        world.add_plan(
            manifest(
                plan_id=UNRECORDED_OUTPUTS,
                created=NOW - HOUR,
                changes=ChangeSummary(),
                plan_key=f"tf/east/network/{UNRECORDED_OUTPUTS}.tfplan",
            )
        )
        world.add_plan(
            manifest(
                plan_id=COUNTED_OUTPUTS,
                created=NOW - HOUR,
                changes=ChangeSummary(output_changes=2),
                plan_key=f"tf/east/network/{COUNTED_OUTPUTS}.tfplan",
            )
        )
        world.reconcile()
        old = client.get(f"/plans/prod/{UNRECORDED_OUTPUTS}").text
        assert "outputs only" in old and "did not record output changes" in old
        counted = client.get(f"/plans/prod/{COUNTED_OUTPUTS}").text
        assert "2 changed outputs; the worker" in counted

    def test_values_are_never_shown(self, world, client):  # noqa: F811
        plan = output_only()
        body = plan.model_dump(mode="json", by_alias=True)
        body["changes"]["outputs"][0]["after"] = "s3cr3t-value"
        world.add_plan(PlanManifest.model_validate(body))
        world.reconcile()
        page_text = client.get(f"/plans/prod/{PLAN_9}").text
        assert "output.zone_id" in page_text and "s3cr3t-value" not in page_text
        assert "s3cr3t-value" not in client.get(f"/plans/prod/{PLAN_9}/changes").text

    def test_fleet_paging_keeps_the_split(
        self, outputs, client, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr("tfworker_console.web.FLEET_PAGE_SIZE", 1)
        first = client.get("/?health=changes&changes=resources").text
        assert "changes=resources" in first and "page=2" in first

    def test_unsaved_output_changes_are_changes(self):
        plan = {"run_id": "r", "at": NOW, "status": "succeeded"}
        body = {"last_plan": {**plan, "changes": {"output_changes": 1}}}
        assert queries._health(body, False, False) == "changes"
        assert queries._outputs_only_health(body, [])
        body["last_plan"]["changes"]["add"] = 1
        assert not queries._outputs_only_health(body, [])
