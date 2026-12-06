import pytest
from test_actions import OPERATOR, VIEWER
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from test_run_triggers import HOUR, NOW, Run, _resolver, planned, state
from test_triggers import client, received  # noqa: F401
from tfworker.report import ChangeSummary
from tfworker.report.models import OutputChange, ResourceChange

from tfworker_console import api, queries
from tfworker_console.auth import Grant, Principal
from tfworker_console.queries import Scope

OUTPUTS = ChangeSummary(
    outputs=[OutputChange(name="zone_id", actions=["update"])], output_changes=1
)


RESOURCES = ChangeSummary(
    change=1, resources=[ResourceChange(address="aws_vpc.main", actions=["update"])]
)


class Bulk(Run):
    """Run's plans, each changing a resource."""

    def seed(self):
        for deployment, definition, plan_id in (
            ("east", "network", "p-east-net"),
            ("east", "dns", "p-east-dns"),
            ("west", "network", "p-west-net"),
        ):
            self.add_plan(planned(deployment, definition, plan_id, changes=RESOURCES))
            state(self, deployment, definition, 8 if definition == "dns" else 3)
        self.reconcile()
        return self


@pytest.fixture
def world(aws, sessions):  # noqa: F811
    return Bulk(sessions).seed()


def seed_outputs(world):  # noqa: F811
    """
    west/network gets a newer plan that only changes outputs, and east/cache
    a plan that only changes outputs.
    """
    world.add_plan(planned("east", "cache", "p-east-cache", changes=OUTPUTS))
    state(world, "east", "cache")
    world.add_plan(
        planned(
            "west",
            "network",
            "p-west-out",
            run_id="run-2",
            created=NOW - HOUR / 2,
            changes=OUTPUTS,
        )
    )
    world.reconcile()


def _digest(client, path, query):
    return client.get(f"/api/v1/bulk/{path}/preview?{query}").json()["digest"]


def plan_set(world, **filters):  # noqa: F811
    with world.sessions() as session:
        return queries.plan_set(session, Scope(resolver=_resolver()), NOW, **filters)


class TestSets:
    def test_plan_set_marks_older_siblings(self, world):  # noqa: F811
        seed_outputs(world)
        found = plan_set(world)
        assert found.total == 5 and not found.truncated
        newer = {i.plan.plan_id: i.newer for i in found.plans}
        assert newer == {
            "p-east-cache": False,
            "p-east-dns": False,
            "p-east-net": False,
            "p-west-out": False,
            "p-west-net": True,
        }
        only = plan_set(world, outputs_only=True)
        assert [i.plan.plan_id for i in only.plans] == ["p-east-cache", "p-west-out"]

    def test_plan_set_matching_nothing(self, world):  # noqa: F811
        found = plan_set(world, q="nothing-matches")
        assert found.plans == [] and found.total == 0 and not found.truncated

    def test_plan_set_is_capped(self, world, monkeypatch):  # noqa: F811
        found = plan_set(world, limit=1)
        assert len(found.plans) == 1 and found.total == 3 and found.truncated

    def test_candidates_replan_each_definition_once(self, world):  # noqa: F811
        seed_outputs(world)
        found = plan_set(world)
        actions = world.actions()
        ready, skipped = api.set_candidates(actions, OPERATOR, found, "plan")
        assert sorted(i.plan.plan_id for i in ready) == [
            "p-east-cache",
            "p-east-dns",
            "p-east-net",
            "p-west-out",
        ]
        assert [(p.plan_id, why) for p, why in skipped] == [
            ("p-west-net", "a newer plan of it is re-planned instead")
        ]
        ready, skipped = api.set_candidates(actions, OPERATOR, found, "apply")
        assert "p-west-net" not in {i.plan.plan_id for i in ready}
        assert ("p-west-net", "superseded by a newer pending plan") in [
            (p.plan_id, why) for p, why in skipped
        ]

    def test_filter_text(self):
        assert api._filter_text(status="pending", outputs_only=True, q="") == (
            "status=pending, outputs_only"
        )
        assert api._filter_text(q="") == "no filters"
        assert api._filter_text(status=None) == "status=all"
        scope = Scope(stores=["prod"], deployments=["east"], definition_pattern="^net")
        assert api._filter_text(scope, q="x") == (
            "q=x, store=prod, deployment=east, definitions=^net"
        )

    def test_apply_once_per_definition_on_a_tie(self, world):  # noqa: F811
        world.add_plan(planned("east", "network", "p-east-net-2", run_id="run-2"))
        world.reconcile()
        found = plan_set(world)
        ready, skipped = api.set_candidates(world.actions(), OPERATOR, found, "apply")
        sent = [i.plan.plan_id for i in ready if i.plan.definition == "network"]
        assert len([p for p in sent if p.startswith("p-east-net")]) == 1
        assert "a newer plan of it is applied instead" in [why for _, why in skipped]


class TestScreens:
    def test_plans_list_offers_bulk_actions(self, world, client):  # noqa: F811
        seed_outputs(world)
        page = client.get("/plans?outputs_only=true").text
        assert "2 plans match these filters" in page
        assert 'href="/bulk/plans/apply?outputs_only=true"' in page
        assert "Re-plan all matching (2)" in page

    def test_plans_confirm_sort_and_send(self, world, client):  # noqa: F811
        confirm = client.get("/bulk/plans/apply").text
        assert "Apply 2 plans for the plans the list matches?" in confirm
        assert '<span class="mono">dns</span> in east: the plan is stale' in confirm
        assert 'action="/bulk/plans/apply"' in confirm
        assert 'name="digest"' in confirm and "/static/sort.js" in confirm
        empty = client.get("/bulk/plans/apply?outputs_only=true").text
        assert "Nothing these filters match" in empty
        replan = client.get("/bulk/plans/replan?status=all").text
        assert 'action="/bulk/plans/replan?status=all"' in replan
        assert 'name="new_run_id"' in replan
        wrong = client.post(
            "/bulk/plans/apply", data={"expected": "2", "confirm": "apply 3"}
        )
        assert "type apply 2 to confirm" in wrong.text
        bare = client.post(
            "/bulk/plans/apply", data={"expected": "2", "confirm": "apply 2"}
        )
        assert "review the plans again" in bare.text
        assert received(world.sqs, world.apply_url) == []
        done = client.post(
            "/bulk/plans/apply?siblings=false",
            data={
                "expected": "2",
                "confirm": "apply 2",
                "digest": _digest(client, "plans/apply", "siblings=false"),
            },
        )
        assert done.url.path == "/plans"
        assert "apply requested for 2 of 2 plans" in done.text
        assert len(received(world.sqs, world.apply_url)) == 2

    def test_too_many_matches(self, world, client, monkeypatch):  # noqa: F811
        monkeypatch.setattr("tfworker_console.queries.BULK_LIMIT", 1)
        monkeypatch.setattr(
            queries.plan_set, "__defaults__", queries.plan_set.__defaults__[:-1] + (1,)
        )
        page = client.get("/plans").text
        assert "more than one bulk action can cover" in page
        monkeypatch.setattr(
            "tfworker_console.web.set_preview",
            lambda *a: pytest.fail("previewed a set over the limit"),
        )
        confirm = client.get("/bulk/plans/apply").text
        assert "one bulk action covers at most 1." in confirm
        refused = client.post(
            "/bulk/plans/apply", data={"expected": "1", "confirm": "apply 1"}
        )
        assert "narrow the filters" in refused.text

    def test_viewer_gets_nothing_to_send(
        self, world, client, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", VIEWER)
        assert "Apply all matching (0)" in client.get("/plans").text
        assert "Nothing these filters match" in client.get("/bulk/plans/apply").text

    def test_definition_carries_into_the_send(self, world, client):  # noqa: F811
        confirm = client.get("/bulk/plans/replan?definition=dns").text
        assert 'action="/bulk/plans/replan?definition=dns"' in confirm
        assert "1 plan matches these filters" in client.get("/plans?q=dns").text

    def test_stale_digest_is_refused(self, world, client):  # noqa: F811
        refused = client.post(
            "/bulk/plans/apply",
            data={"expected": "2", "confirm": "apply 2", "digest": "0" * 64},
        )
        assert "are not the ones confirmed" in refused.text
        assert received(world.sqs, world.apply_url) == []

    def test_scope_carries_into_the_send(self, world, client):  # noqa: F811
        confirm = client.get("/bulk/plans/apply?deployment=east").text
        assert 'action="/bulk/plans/apply?deployment=east"' in confirm
        done = client.post(
            "/bulk/plans/apply?deployment=east",
            data={
                "expected": "1",
                "confirm": "apply 1",
                "digest": _digest(client, "plans/apply", "deployment=east"),
            },
        )
        assert "apply requested for 1 of 1 plan" in done.text
        audit = client.get("/api/v1/audit").json()
        assert any("deployment=east" in a["reason"] for a in audit)

    def test_unknown_verbs(self, world, client):  # noqa: F811
        assert client.get("/bulk/plans/destroy").status_code == 404
        assert client.post("/bulk/plans/destroy", data={}).status_code == 404


class TestApi:
    def test_previews(self, world, client):  # noqa: F811
        seed_outputs(world)
        preview = client.get("/api/v1/bulk/plans/apply/preview").json()
        assert preview["expected"] == 3 and preview["digest"]
        assert {p["plan_id"] for p in preview["skipped"]} == {
            "p-east-dns",
            "p-west-net",
        }
        replan = client.get(
            "/api/v1/bulk/plans/replan/preview?outputs_only=true"
        ).json()
        assert [p["plan_id"] for p in replan["send"]] == [
            "p-east-cache",
            "p-west-out",
        ]
        assert replan["new_run_id"]
        assert client.get("/api/v1/bulk/plans/destroy/preview").status_code == 404
        sent = client.post(
            "/api/v1/bulk/plans/replan?outputs_only=true",
            json={
                "expected": 2,
                "digest": replan["digest"],
                "new_run_id": replan["new_run_id"],
            },
        )
        assert sent.status_code == 200, sent.text
        assert len(received(world.sqs, world.plan_url)) == 2
        stale = client.post(
            "/api/v1/bulk/plans/apply",
            json={"expected": 3, "digest": "0" * 64},
        )
        assert stale.status_code == 409

    def test_send(self, world, client):  # noqa: F811
        wrong = client.post("/api/v1/bulk/plans/apply", json={"expected": 9})
        assert wrong.status_code == 409
        done = client.post("/api/v1/bulk/plans/apply", json={"expected": 2})
        assert done.status_code == 200, done.text
        assert done.json()["action"] == "apply-all"
        assert (
            client.post("/api/v1/bulk/plans/destroy", json={"expected": 1}).status_code
            == 404
        )

    def test_definition_narrows_the_set(self, world, client):  # noqa: F811
        preview = client.get("/api/v1/bulk/plans/replan/preview?definition=dns")
        assert [p["plan_id"] for p in preview.json()["send"]] == ["p-east-dns"]

    def test_scope_narrows_the_set(self, world, client):  # noqa: F811
        preview = client.get("/api/v1/bulk/plans/apply/preview?deployment=east")
        assert [p["plan_id"] for p in preview.json()["send"]] == ["p-east-net"]
        done = client.post(
            "/api/v1/bulk/plans/apply?deployment=east", json={"expected": 1}
        )
        assert done.status_code == 200, done.text
        audit = client.get("/api/v1/audit").json()
        assert any("deployment=east" in a["reason"] for a in audit)

    def test_groups_bound_the_set(self, world, client, monkeypatch):  # noqa: F811
        world.add_plan(
            planned("sandbox-ana", "network", "p-sandbox", changes=RESOURCES)
        )
        state(world, "sandbox-ana", "network")
        world.reconcile()
        mixed = Principal(
            "sam", "user", [Grant("viewer"), Grant("operator", frozenset({"Sandbox"}))]
        )
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", mixed)
        preview = client.get("/api/v1/bulk/plans/apply/preview").json()
        assert [p["plan_id"] for p in preview["send"]] == ["p-sandbox"]
        sandbox_only = Principal(
            "sam", "user", [Grant("operator", frozenset({"Sandbox"}))]
        )
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", sandbox_only)
        preview = client.get("/api/v1/bulk/plans/apply/preview").json()
        assert [p["plan_id"] for p in preview["send"]] == ["p-sandbox"]
        assert preview["skipped"] == []
        sent = client.post(
            "/api/v1/bulk/plans/apply",
            json={"expected": 1, "digest": preview["digest"]},
        )
        assert sent.status_code == 200, sent.text
        assert len(received(world.sqs, world.apply_url)) == 1

    def test_too_many(self, world, client, monkeypatch):  # noqa: F811
        monkeypatch.setattr(
            queries.plan_set, "__defaults__", queries.plan_set.__defaults__[:-1] + (1,)
        )
        refused = client.post("/api/v1/bulk/plans/apply", json={"expected": 1})
        assert refused.status_code == 422
        assert client.get("/api/v1/bulk/plans/apply/preview").status_code == 422

    def test_viewer_sends_nothing(self, world, client, monkeypatch):  # noqa: F811
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", VIEWER)
        preview = client.get("/api/v1/bulk/plans/apply/preview").json()
        assert preview["expected"] == 0 and len(preview["skipped"]) == 3
