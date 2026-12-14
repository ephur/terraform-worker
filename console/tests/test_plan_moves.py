from test_actions import PLAN_1, PLAN_2, client, manifest, world  # noqa: F401
from test_pending_plans import page
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from tfworker.report.models import ChangeSummary, OutputChange, ResourceChange

from tfworker_console import db, fullplan, plans

MOVES = ChangeSummary(
    change=1,
    move=2,
    resources=[
        ResourceChange(
            address="aws_route_table.private",
            actions=["update"],
            moved_from="aws_route_table.main",
        ),
        ResourceChange(
            address="module.vpc.aws_subnet.a",
            actions=["no-op"],
            moved_from="aws_subnet.a",
        ),
    ],
)


def moved(plan_id=PLAN_1, changes=MOVES):
    return manifest(
        plan_id=plan_id,
        run_id=f"run-{plan_id}",
        changes=changes,
        plan_key=f"tf/east/network/{plan_id}.tfplan",
    )


def test_action_of_a_move():
    assert plans.action_of(["no-op"], moved=True) == "move"
    assert plans.action_of(["update"], moved=True) == "update"
    assert plans.action_of(["no-op"], importing=True, moved=True) == "import"
    assert fullplan.action_of(["no-op"], moved=True) == "move"
    assert fullplan.action_of(["no-op"]) is None


def test_moves_are_projected(world, sessions):  # noqa: F811
    world.add_plan(moved())
    world.reconcile()
    row = world.row()
    assert (row.move_count, row.change_count, row.resource_count) == (2, 1, 2)
    with sessions() as session:
        rows = session.query(db.PlanResource).order_by(db.PlanResource.position)
        assert [(r.address, r.action, r.moved_from) for r in rows] == [
            ("aws_route_table.private", "update", "aws_route_table.main"),
            ("module.vpc.aws_subnet.a", "move", "aws_subnet.a"),
        ]


def test_search_finds_the_old_address(world, sessions):  # noqa: F811
    world.add_plan(moved())
    world.reconcile()
    shown = page(sessions, q="aws_subnet.a")
    assert [p.plan_id for p in shown.plans] == [PLAN_1]
    assert shown.plans[0].matched == ["module.vpc.aws_subnet.a"]


def test_a_move_is_not_outputs_only(world, sessions):  # noqa: F811
    only = ChangeSummary(
        move=1,
        resources=[MOVES.resources[1]],
        output_changes=1,
        outputs=[OutputChange(name="zone_id", actions=["update"])],
    )
    world.add_plan(moved(changes=only))
    world.add_plan(moved(PLAN_2, changes=only.counts_only()))
    world.reconcile()
    assert page(sessions, outputs_only=True).plans == []


def test_the_summary_shows_moves(world, client):  # noqa: F811
    world.add_plan(moved())
    world.reconcile()
    html = client.get(f"/plans/prod/{PLAN_1}?mode=summary").text
    assert "Move · 1" in html
    assert '<span class="sym a-move" aria-hidden="true">⇢</span>' in html
    assert '<span class="act">moved from aws_subnet.a</span>' in html
    assert '<span class="act">update · moved from aws_route_table.main</span>' in html


def test_the_full_plan_shows_moves():
    plan = fullplan.build(
        {
            "resource_changes": [
                {
                    "address": "module.vpc.aws_subnet.a",
                    "previous_address": "aws_subnet.a",
                    "change": {"actions": ["no-op"], "before": {"id": "s-1"}},
                },
                {
                    "address": "aws_route_table.private",
                    "previous_address": "aws_route_table.main",
                    "change": {
                        "actions": ["update"],
                        "before": {"x": 1},
                        "after": {"x": 2},
                    },
                },
                {"address": "a.same", "change": {"actions": ["no-op"]}},
            ]
        }
    )
    groups = dict(plan.groups())
    assert list(groups) == ["update", "move"]
    move = groups["move"][0]
    assert (move.why, move.lines, move.moved_from) == (
        "moved from aws_subnet.a · no changes",
        [],
        "aws_subnet.a",
    )
    assert groups["update"][0].why.endswith(" · moved from aws_route_table.main")


def test_search_shows_where_a_hit_moved_from(world, sessions):  # noqa: F811
    world.add_plan(moved())
    world.reconcile()
    shown = page(sessions, q="route_table.main")
    assert shown.plans[0].matched == [
        "aws_route_table.private (moved from aws_route_table.main)"
    ]


def test_an_imported_resource_that_moves():
    assert plans.action_of(["no-op"], importing=True, moved=True) == "import"
    plan = fullplan.build(
        {
            "resource_changes": [
                {
                    "address": "aws_subnet.b",
                    "previous_address": "aws_subnet.old",
                    "change": {
                        "actions": ["no-op"],
                        "importing": {"id": "s-2"},
                        "before": {"id": "s-2"},
                    },
                }
            ]
        }
    )
    (change,) = dict(plan.groups())["import"]
    assert change.moved_from == "aws_subnet.old"
    assert change.why.endswith(" · moved from aws_subnet.old")


def test_a_counts_only_move(world, client):  # noqa: F811
    world.add_plan(moved(changes=ChangeSummary(move=3)))
    world.reconcile()
    html = client.get(f"/plans/prod/{PLAN_1}?mode=summary").text
    assert "The plan moves 3 resources to new addresses." in html
    assert "changes no resources" not in html
