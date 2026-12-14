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


def _digest(http, path, query):
    return http.get(f"/api/v1/bulk/{path}/preview?{query}").json()["digest"]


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

    def test_fleet_set_takes_the_newest_plan(self, world):  # noqa: F811
        seed_outputs(world)
        state(world, "east", "logs")
        world.reconcile()
        scope = Scope(resolver=_resolver())
        with world.sessions() as session:
            healths = queries.definition_healths(session, scope, NOW)
            matched = queries.fleet_matches(healths, unreported=True)
            found = queries.fleet_set(session, scope, NOW, matched)
            only = queries.fleet_set(
                session,
                scope,
                NOW,
                queries.fleet_matches(healths, "changes", "outputs"),
            )
        assert sorted(i.plan.plan_id for i in found.plans) == [
            "p-east-cache",
            "p-east-dns",
            "p-east-net",
            "p-west-out",
        ]
        assert [h.definition for h in found.without_plan] == ["logs"]
        # west/network also has an older plan that changes resources
        assert [i.plan.plan_id for i in only.plans] == ["p-east-cache"]
        ready, skipped = api.set_candidates(world.actions(), OPERATOR, found, "plan")
        assert ("logs", "it has no pending plan") in [
            (p.definition, why) for p, why in skipped
        ]

    def test_fleet_matches_search(self, world):  # noqa: F811
        with world.sessions() as session:
            healths = queries.definition_healths(
                session, Scope(resolver=_resolver()), NOW
            )
        found = queries.fleet_matches(healths, q="DNS")
        assert [h.definition for h in found] == ["dns"]
        assert queries.fleet_matches(healths, "ok") == []

    def test_fleet_set_is_capped(self, world, monkeypatch):  # noqa: F811
        monkeypatch.setattr(queries, "BULK_LIMIT", 1)
        scope = Scope(resolver=_resolver())
        with world.sessions() as session:
            healths = queries.definition_healths(session, scope, NOW)
            found = queries.fleet_set(
                session, scope, NOW, queries.fleet_matches(healths, "changes")
            )
        assert len(found.plans) == 1 and found.total == 3 and found.truncated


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
        assert 'name="digest"' in confirm
        assert '<script type="module" src="/static/sort.js"></script>' in confirm
        assert '<script type="module" src="/static/columns.js"></script>' in confirm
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

    def test_fleet_confirm_and_send(self, world, client):  # noqa: F811
        seed_outputs(world)
        page = client.get("/?health=changes&changes=outputs").text
        assert 'href="/bulk/fleet/replan?health=changes&amp;changes=outputs"' in page
        confirm = client.get("/bulk/fleet/replan?health=changes&changes=outputs").text
        assert "Re-plan 1 definition for the definitions Fleet matches?" in confirm
        assert "health=changes, changes=outputs" in confirm
        done = client.post(
            "/bulk/fleet/replan?health=changes&changes=outputs",
            data={
                "expected": "1",
                "confirm": "replan 1",
                "digest": _digest(
                    client, "fleet/replan", "health=changes&changes=outputs"
                ),
            },
        )
        assert done.url.path == "/"
        assert "re-plan requested for 1 of 1 plan" in done.text
        assert len(received(world.sqs, world.plan_url)) == 1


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

    def test_fleet_preview_lists_definitions_without_a_plan(
        self, world, client  # noqa: F811
    ):
        state(world, "east", "logs")
        world.reconcile()
        preview = client.get("/api/v1/bulk/fleet/replan/preview?unreported=true")
        assert preview.status_code == 200, preview.text
        assert {
            "store": "prod",
            "plan_id": None,
            "deployment": "east",
            "definition": "logs",
            "reason": "it has no pending plan",
        } in preview.json()["skipped"]

    def test_unknown_fleet_filters_are_refused(self, world, client):  # noqa: F811
        assert (
            client.get("/api/v1/bulk/fleet/apply/preview?health=chnges").status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/bulk/fleet/apply/preview?health=changes&changes=x"
            ).status_code
            == 422
        )
        assert client.get("/bulk/fleet/apply?health=nope").status_code == 422


class TestFleetApi:
    def test_preview_and_send(self, world, client):  # noqa: F811
        seed_outputs(world)
        fleet = client.get(
            "/api/v1/bulk/fleet/replan/preview?health=changes&changes=outputs"
        ).json()
        assert [p["plan_id"] for p in fleet["send"]] == ["p-east-cache"]
        assert fleet["new_run_id"]
        assert client.get("/api/v1/bulk/fleet/destroy/preview").status_code == 404
        sent = client.post(
            "/api/v1/bulk/fleet/replan?health=changes&changes=outputs",
            json={
                "expected": 1,
                "digest": fleet["digest"],
                "new_run_id": fleet["new_run_id"],
            },
        )
        assert sent.status_code == 200, sent.text
        wrong = client.post("/api/v1/bulk/fleet/replan", json={"expected": 9})
        assert wrong.status_code == 409
        audit = client.get("/api/v1/audit").json()
        assert any("health=changes, changes=outputs" in a["reason"] for a in audit)
        assert api._fleet_text(Scope(), {"health": None, "q": ""}) == (
            "health=needs-attention"
        )
