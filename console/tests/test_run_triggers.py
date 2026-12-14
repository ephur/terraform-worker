import json
import re

import pytest
from test_actions import (
    BUCKET,
    EAST_DNS,
    EAST_NET,
    HOUR,
    NOW,
    OPERATOR,
    VIEWER,
    WEST_2,
    WEST_NET,
    manifest,
)
from test_actions import plan_id as ulid_at_now
from test_actions import refused
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from test_reconcile import put, record
from test_triggers import (  # noqa: F401
    PLAN_QUEUE,
    PROVENANCE,
    TRIGGER,
    Triggers,
    client,
    received,
    spec,
    store_with,
)

from tfworker_console import queries, triggers
from tfworker_console.actions import ActionError
from tfworker_console.queries import Scope


def planned(deployment, definition, plan_id, run_id="run-1", **fields):
    return manifest(
        deployment=deployment,
        definition=definition,
        plan_id=plan_id,
        run_id=run_id,
        plan_key=f"tf/{deployment}/{run_id}/{definition}/terraform.tfplan",
        provenance=PROVENANCE,
        **fields,
    )


def state(world, deployment, definition, serial=3):
    put(
        world.s3,
        BUCKET,
        f"tf/{deployment}/{definition}/terraform.tfstate",
        json.dumps({"lineage": "lineage-1", "serial": serial}),
    )


class Run(Triggers):
    """run-1 planned network and dns in east and network in west; dns is stale."""

    def seed(self):
        for deployment, definition, plan_id in (
            ("east", "network", EAST_NET),
            ("east", "dns", EAST_DNS),
            ("west", "network", WEST_NET),
        ):
            self.add_plan(planned(deployment, definition, plan_id))
            state(self, deployment, definition, 8 if definition == "dns" else 3)
        self.reconcile()
        return self

    def run(self):
        return self.run_of("run-1")

    def run_of(self, run_id):
        with self.sessions() as session:
            return queries.load_run_plans(
                session, Scope(resolver=_resolver()), run_id, NOW
            )

    def batch(
        self,
        action="apply",
        who=OPERATOR,
        expected=None,
        plans=None,
        digest=None,
        new_run_id=None,
        **kw,
    ):
        plans = plans or [(i.plan.store, i.plan.plan_id) for i in self.run().plans]
        actions = self.actions(**kw)
        if expected is None:
            preview = actions.trigger_batch_preview(
                who, plans, action, NOW, lambda s, p: None
            )
            expected = len(preview.ready)
        return actions.trigger_batch(
            who,
            plans,
            action,
            NOW,
            lambda s, p: f"https://c/{p}",
            expected,
            "bulk",
            digest=digest,
            new_run_id=new_run_id,
        )


def new_runs(world):
    """Re-plans that start a new run instead of re-planning in the source run."""
    message = {"id": "{{ event_id }}", "data": {"run_id": "{{ new_run_id }}"}}
    plan = spec(queue_url=PLAN_QUEUE, message=message)
    world.store = store_with({**TRIGGER, "plan": plan})


def _resolver():
    from test_actions import GROUPS

    return GROUPS


@pytest.fixture
def world(aws, sessions):  # noqa: F811
    return Run(sessions).seed()


class TestRunPlans:
    def test_groups_the_run_and_reads_its_provenance(self, world):
        run = world.run()
        assert [(i.plan.deployment, i.plan.definition) for i in run.plans] == [
            ("east", "dns"),
            ("east", "network"),
            ("west", "network"),
        ]
        assert run.deployments == ["east", "west"] and run.stores == ["prod"]
        assert run.commit == "4be1c09" and run.branch == "main"
        assert run.labels == {"origin": "ci"}
        assert run.metadata == {"pipeline": "4821", "attempt": 2}
        assert not any(i.newer for i in run.plans)

    def test_a_newer_plan_marks_the_older_superseded(self, world):
        world.add_plan(
            planned("west", "network", WEST_2, run_id="run-2", created=NOW - HOUR / 2)
        )
        world.reconcile()
        newer = {i.plan.plan_id: i.newer for i in world.run().plans}
        assert newer[WEST_NET] and not newer[EAST_NET]

    def test_unknown_and_planless_runs(self, world, client):  # noqa: F811
        with world.sessions() as session:
            assert (
                queries.load_run_plans(
                    session, Scope(resolver=_resolver()), "nope", NOW
                )
                is None
            )
        put(
            world.s3,
            BUCKET,
            "tf/east/_tfworker/history/2026/11/runs/R9.json",
            record("east", "tf/east", "R9").model_dump_json(),
        )
        world.reconcile()
        run = world.run_of("run-R9")
        assert run.plans == [] and run.deployments == ["east"]
        page = client.get("/runs/run-R9").text
        assert "<b>0</b>definitions planned" in page
        assert "Apply all current" not in page


class TestBatch:
    def test_preview_skips_what_fails_its_checks(self, world):
        plans = [(i.plan.store, i.plan.plan_id) for i in world.run().plans]
        batch = world.actions().trigger_batch_preview(
            OPERATOR, plans, "apply", NOW, lambda s, p: None
        )
        assert [c.target.target for c in batch.ready] == [EAST_NET, WEST_NET]
        assert [c.target.target for c in batch.skipped] == [EAST_DNS]
        assert "stale" in batch.skipped[0].refused
        assert batch.new_run_id is None
        assert received(world.sqs, world.apply_url) == []

    def test_apply_all_sends_each_and_audits_each(self, world):
        result = world.batch()
        assert result.action == "apply-all"
        assert "apply requested for 2 of 2 plans; 1 skipped" == result.message
        bodies = received(world.sqs, world.apply_url)
        assert sorted(b["data"]["plan_id"] for b in bodies) == [
            EAST_NET,
            WEST_NET,
        ]
        assert {b["source"] for b in bodies} == {
            f"https://c/{EAST_NET}",
            f"https://c/{WEST_NET}",
        }
        with world.sessions() as session:
            from tfworker_console import db

            rows = session.query(db.AuditEntry).filter_by(action="plan.apply").all()
        assert sorted(r.target for r in rows) == [EAST_NET, WEST_NET]
        assert {r.outcome for r in rows} == {"done"} and {r.reason for r in rows} == {
            "bulk"
        }

    def test_replan_all_keeps_each_run_id(self, world):
        world.batch("plan")
        bodies = received(world.sqs, world.plan_url)
        assert {b["data"]["run_id"] for b in bodies} == {"run-1"}
        assert len({b["id"] for b in bodies}) == 3

    def test_replan_all_shares_one_new_run_id(self, world):
        new_runs(world)
        world.batch("plan")
        bodies = received(world.sqs, world.plan_url)
        run_ids = {b["data"]["run_id"] for b in bodies}
        assert len(bodies) == 3 and len(run_ids) == 1 and "run-1" not in run_ids

    def test_a_count_that_changed_sends_nothing(self, world):
        e = refused(lambda: world.batch(expected=3), 409, "not the 3 confirmed")
        assert "nothing was sent" in str(e)
        assert received(world.sqs, world.apply_url) == []

    def test_nothing_to_send(self, world):
        refused(
            lambda: world.batch(plans=[("prod", EAST_DNS)], expected=1),
            409,
            "none of these plans",
        )

    def test_one_render_error_blocks_the_batch(self, world):
        world.store = world.store.model_copy()
        bad = triggers.build(
            None,
            {
                "apply": {
                    "queue_url": world.apply_url,
                    "region": "us-east-1",
                    "message": {
                        "n": "{{ metadata.attempt / 0 if deployment == 'west' else 1 }}"
                    },
                }
            },
        )
        world.store._triggers = bad
        refused(lambda: world.batch(expected=2), 409, "can't be rendered")
        assert received(world.sqs, world.apply_url) == []

    def test_failed_sends_are_reported(self, world):
        class Flaky:
            calls = 0

            def send_message(self, **kw):
                import botocore.exceptions

                Flaky.calls += 1
                if Flaky.calls == 1:
                    raise botocore.exceptions.ClientError(
                        {"Error": {"Code": "AccessDenied", "Message": "no"}},
                        "SendMessage",
                    )
                return {"MessageId": "m-2"}

        result = world.batch(queue_client_for=lambda spec: Flaky())
        assert "1 of 2" in result.message and "AccessDenied" in result.message

    def test_all_sends_failing_is_a_failure(self, world):
        class Down:
            def send_message(self, **kw):
                import botocore.exceptions

                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": "no"}}, "SendMessage"
                )

        refused(
            lambda: world.batch(queue_client_for=lambda spec: Down()),
            502,
            "0 of 2",
        )

    def test_plans_out_of_sight_are_skipped(self, world):
        batch = world.actions().trigger_batch_preview(
            OPERATOR, [("prod", "nope")], "apply", NOW, lambda s, p: None
        )
        assert batch.skipped[0].refused == "no plan nope in prod"

    def test_unknown_action(self, world):
        with pytest.raises(ActionError):
            world.actions().trigger_batch_preview(
                OPERATOR, [], "destroy", NOW, lambda s, p: None
            )


class TestShared:
    def test_marks_what_differs(self):
        common, varying = triggers.shared(
            [{"a": 1, "d": {"x": 1, "y": 2}}, {"a": 1, "d": {"x": 2, "y": 2}, "z": 3}]
        )
        assert common == {"a": 1, "d": {"x": triggers.PER_MESSAGE, "y": 2}}
        assert varying == ["d.x", "z"]
        assert triggers.shared([]) == (None, [])

    def test_columns_leave_out_event_ids_and_links(self):
        messages = [
            triggers.Rendered(
                {"id": f"e{i}", "source": f"https://c/{i}", "data": {"d": i}},
                None,
                f"e{i}",
            )
            for i in range(2)
        ]
        _, varying = triggers.shared([m.body for m in messages])
        assert triggers.columns(messages, varying) == ["data.d"]


class TestScreens:
    def test_run_page(self, world, client):  # noqa: F811
        page = client.get("/runs/run-1").text
        # the projection has not seen dns go stale; the confirm page checks the store
        assert "Apply all current (3)" in page and "Re-plan all (3)" in page
        assert 'href="/runs/run-1/apply"' in page
        assert "pipeline=4821" in page and 'commit <span class="mono">4be1c09' in page
        assert client.get("/runs/nope").status_code == 404

    def test_confirm_sort_and_send(self, world, client):  # noqa: F811
        confirm = client.get("/runs/run-1/apply").text
        assert "Apply 2 current plans from this run?" in confirm
        assert triggers.PER_MESSAGE in confirm
        assert 'Type <span class="mono">apply 2</span> to confirm' in confirm
        assert '<span class="mono">dns</span> in east: the plan is stale' in confirm
        assert "data-colpick hidden" in confirm
        assert 'type="checkbox" value="data.deployment" checked data-default' in confirm
        # each message's own event id differs but is left to the picker
        assert 'data-col="id" hidden' in confirm
        assert '<script type="module" src="/static/sort.js"></script>' in confirm
        assert '<script type="module" src="/static/columns.js"></script>' in confirm
        assert "data-sort>deployment</button>" in confirm
        assert "data-v='\"west\"'" in confirm
        sort = client.get("/static/sort.js")
        assert sort.headers["content-type"].startswith("text/javascript")
        assert "data-sort" in sort.text
        columns = client.get("/static/columns.js")
        assert columns.headers["content-type"].startswith("text/javascript")
        assert "tfworker.bulk.columns" in columns.text
        assert client.get("/static/nope.js").status_code == 404
        digest = re.search(r'name="digest" value="(\w+)"', confirm).group(1)
        wrong = client.post(
            "/runs/run-1/apply",
            data={"expected": "2", "confirm": "apply 3", "digest": digest},
        )
        assert "type apply 2 to confirm" in wrong.text
        bare = client.post(
            "/runs/run-1/apply", data={"expected": "2", "confirm": "apply 2"}
        )
        assert "review the run again" in bare.text
        assert received(world.sqs, world.apply_url) == []
        done = client.post(
            "/runs/run-1/apply",
            data={"expected": "2", "confirm": " apply  2 ", "digest": digest},
        )
        assert done.url.path == "/runs/run-1"
        assert "apply requested for 2 of 2 plans" in done.text
        assert len(received(world.sqs, world.apply_url)) == 2

    def test_replan_confirm(self, world, client):  # noqa: F811
        confirm = client.get("/runs/run-1/replan").text
        assert "Re-plan 3 definitions from this run?" in confirm
        assert "replan 3" in confirm

    def test_unknown_confirm_pages(self, world, client):  # noqa: F811
        assert client.get("/runs/run-1/destroy").status_code == 404
        assert client.get("/runs/nope/apply").status_code == 404
        assert client.post("/runs/run-1/destroy", data={}).status_code == 404
        assert client.post("/runs/nope/apply", data={}).status_code == 404

    def test_nothing_to_send_page(self, world, client, monkeypatch):  # noqa: F811
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", VIEWER)
        page = client.get("/runs/run-1").text
        assert "Apply all current (0)" in page
        confirm = client.get("/runs/run-1/apply").text
        assert "No plan in this run can be sent" in confirm
        assert "needs the operator role" in confirm


class TestApi:
    def test_apply_all(self, world, client):  # noqa: F811
        done = client.post("/api/v1/runs/run-1/apply", json={"expected": 2})
        assert done.status_code == 200, done.text
        assert done.json()["action"] == "apply-all"
        again = client.post("/api/v1/runs/run-1/replan", json={"expected": 2})
        assert again.status_code == 409
        assert (
            client.post("/api/v1/runs/run-1/destroy", json={"expected": 1}).status_code
            == 404
        )
        assert (
            client.post("/api/v1/runs/nope/apply", json={"expected": 1}).status_code
            == 404
        )


def test_trigger_is_blocked_for_an_unconfigured_store(world, client):  # noqa: F811
    from tfworker_console.api import trigger_blocked_reason

    actions = client.app.state.actions
    plan = type("P", (), {"store": "gone"})()
    assert (
        trigger_blocked_reason(None, OPERATOR, plan, "apply")
        == "store gone is not configured"
    )
    plan.store = "quiet"
    assert trigger_blocked_reason(actions, OPERATOR, plan, "plan") == (
        "no re-plan trigger is configured for store quiet"
    )


RUN_ID = "01JF5C2X7HJ0R3T8KQ4M6V9B2D"


class TestExactly:
    def test_a_different_set_of_plans_sends_nothing(self, world):
        refused(lambda: world.batch(digest="0" * 20), 409, "not the ones confirmed")
        assert received(world.sqs, world.apply_url) == []

    def test_the_previewed_set_sends(self, world):
        plans = [(i.plan.store, i.plan.plan_id) for i in world.run().plans]
        preview = world.actions().trigger_batch_preview(
            OPERATOR, plans, "apply", NOW, lambda s, p: None
        )
        assert world.batch(expected=2, digest=preview.digest).outcome == "done"

    def test_replan_uses_the_previewed_run_id(self, world):
        new_runs(world)
        world.batch("plan", new_run_id=RUN_ID)
        bodies = received(world.sqs, world.plan_url)
        assert {b["data"]["run_id"] for b in bodies} == {RUN_ID}

    def test_a_bad_run_id_is_refused(self, world):
        refused(
            lambda: world.batch("plan", new_run_id="nope", expected=3),
            400,
            "not a run id",
        )

    def test_a_second_replan_within_15_minutes_is_refused(self, world):
        world.batch("plan")
        refused(lambda: world.batch("plan", expected=3), 409, "none of these plans")


class TestPartial:
    def failing(self, fail):
        class Queue:
            calls = 0

            def send_message(self, **kw):
                import botocore.exceptions

                Queue.calls += 1
                if Queue.calls in fail:
                    raise botocore.exceptions.ClientError(
                        {"Error": {"Code": "AccessDenied", "Message": "no"}},
                        "SendMessage",
                    )
                return {"MessageId": "m"}

        return lambda spec: Queue()

    def test_failures_are_capped_and_partial(self, world):
        for n in range(5):
            world.add_plan(planned("east", f"svc-{n}", ulid_at_now(60 + n)))
            state(world, "east", f"svc-{n}")
        world.reconcile()
        result = world.batch(queue_client_for=self.failing({1, 2, 3, 4, 5}))
        assert result.outcome == "partial"
        assert "5 failed" in result.message and "and 2 more" in result.message
        assert result.message.endswith("see the audit log")

    def test_a_database_error_is_one_failure(self, world, monkeypatch):
        from sqlalchemy.exc import OperationalError

        from tfworker_console.actions import Actions

        real = Actions._audit_start
        calls = []

        def flaky(self, *args):
            calls.append(1)
            if len(calls) == 1:
                raise OperationalError("insert", {}, Exception("locked"))
            return real(self, *args)

        monkeypatch.setattr(Actions, "_audit_start", flaky)
        result = world.batch()
        assert result.outcome == "partial" and "locked" in result.message
        assert len(received(world.sqs, world.apply_url)) == 1

    def test_partial_is_not_a_success_notice(
        self, world, client, monkeypatch  # noqa: F811
    ):  # noqa: F811
        monkeypatch.setattr(
            client.app.state.actions, "_queue_client_for", self.failing({1})
        )
        confirm = client.get("/runs/run-1/apply").text
        digest = re.search(r'name="digest" value="(\w+)"', confirm).group(1)
        done = client.post(
            "/runs/run-1/apply",
            data={"expected": "2", "confirm": "apply 2", "digest": digest},
        )
        assert 'class="notice bad"' in done.text and "1 failed" in done.text

    def test_long_notices_are_cut(self, world, client, monkeypatch):  # noqa: F811
        from tfworker_console.actions import ActionResult

        monkeypatch.setattr(
            client.app.state.actions,
            "trigger_batch",
            lambda *a, **k: ActionResult("apply-all", "done", "x" * 5000),
        )
        done = client.post(
            "/runs/run-1/apply",
            data={"expected": "2", "confirm": "apply 2", "digest": "d"},
        )
        assert "x" * 1000 in done.text and "x" * 1001 not in done.text


class TestWholeRun:
    def test_filters_are_ignored(self, world, client):  # noqa: F811
        page = client.get("/runs/run-1?deployment=east").text
        assert WEST_NET in page
        confirm = client.get("/runs/run-1/apply?deployment=east").text
        assert "Apply 2 current plans" in confirm
        assert "<option" in confirm and "Sandbox" in confirm

    def test_odd_provenance_does_not_break_the_page(self, world):
        from tfworker_console import db

        with world.sessions() as session:
            for row in session.query(db.Plan).all():
                body = dict(row.body)
                body["provenance"] = {"labels": {"n": 1}, "repository": "x"}
                row.body = body
            session.commit()
        run = world.run()
        assert run.labels == {"n": "1"} and run.commit is None


class TestPreviewApi:
    def test_preview_then_send_exactly_that(self, world, client):  # noqa: F811
        preview = client.get("/api/v1/runs/run-1/replan/preview").json()
        assert preview["expected"] == 3 and preview["skipped"] == []
        assert preview["broken"] == []
        done = client.post(
            "/api/v1/runs/run-1/replan",
            json={
                "expected": preview["expected"],
                "digest": preview["digest"],
                "new_run_id": preview["new_run_id"],
            },
        )
        assert done.status_code == 200, done.text
        bodies = received(world.sqs, world.plan_url)
        assert {b["data"]["run_id"] for b in bodies} == {"run-1"}

    def test_preview_lists_skipped_plans(self, world, client):  # noqa: F811
        preview = client.get("/api/v1/runs/run-1/apply/preview").json()
        assert [p["plan_id"] for p in preview["send"]] == [EAST_NET, WEST_NET]
        (skipped,) = preview["skipped"]
        assert skipped["plan_id"] == EAST_DNS and "stale" in skipped["reason"]
        assert client.get("/api/v1/runs/run-1/destroy/preview").status_code == 404
        assert client.get("/api/v1/runs/nope/apply/preview").status_code == 404


class TestBulkColumns:
    def preview(self, *bodies):
        from types import SimpleNamespace

        from tfworker_console.web import bulk_preview

        ready = [
            SimpleNamespace(message=SimpleNamespace(body=b, event_id=b.get("id")))
            for b in bodies
        ]
        return bulk_preview(SimpleNamespace(ready=ready))

    def test_every_field_is_a_column_and_differing_ones_shown(self):
        found = self.preview(
            {"id": "e1", "data": {"a": 1, "b": "x"}},
            {"id": "e2", "data": {"a": 2, "b": "x", "c": "<b>"}},
        )
        assert found["columns"] == [
            {"path": "id", "differs": True, "shown": False},
            {"path": "data.a", "differs": True, "shown": True},
            {"path": "data.b", "differs": False, "shown": False},
            {"path": "data.c", "differs": True, "shown": True},
        ]
        assert "data.c" not in found["rows"][0]["fields"]
        assert found["rows"][1]["fields"]["data.c"] == "<b>"

    def test_no_messages(self):
        found = self.preview()
        assert found["columns"] == [] and found["rows"] == []
