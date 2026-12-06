import json

import pytest
from test_actions import BUCKET, HOUR, NOW, OPERATOR, VIEWER, manifest, refused
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from test_reconcile import put, record
from test_triggers import PROVENANCE, Triggers, client, received  # noqa: F401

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
            ("east", "network", "p-east-net"),
            ("east", "dns", "p-east-dns"),
            ("west", "network", "p-west-net"),
        ):
            self.add_plan(planned(deployment, definition, plan_id))
            state(self, deployment, definition, 8 if definition == "dns" else 3)
        self.reconcile()
        return self

    def run(self):
        return self.run_of("run-1")

    def run_of(self, run_id):
        with self.sessions() as session:
            return queries.run_plans(session, Scope(resolver=_resolver()), run_id, NOW)

    def batch(self, action="apply", who=OPERATOR, expected=None, plans=None, **kw):
        plans = plans or [(i.plan.store, i.plan.plan_id) for i in self.run().plans]
        actions = self.actions(**kw)
        if expected is None:
            preview = actions.batch_preview(who, plans, action, NOW, lambda s, p: None)
            expected = len(preview.ready)
        return actions.trigger_batch(
            who, plans, action, NOW, lambda s, p: f"https://c/{p}", expected, "bulk"
        )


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
            planned(
                "west", "network", "p-west-2", run_id="run-2", created=NOW - HOUR / 2
            )
        )
        world.reconcile()
        newer = {i.plan.plan_id: i.newer for i in world.run().plans}
        assert newer["p-west-net"] and not newer["p-east-net"]

    def test_unknown_and_planless_runs(self, world, client):  # noqa: F811
        with world.sessions() as session:
            assert (
                queries.run_plans(session, Scope(resolver=_resolver()), "nope", NOW)
                is None
            )
        put(
            world.s3,
            BUCKET,
            "tf/east/_tfworker/runs/2026/11/27/R9.json",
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
        batch = world.actions().batch_preview(
            OPERATOR, plans, "apply", NOW, lambda s, p: None
        )
        assert [c.target.target for c in batch.ready] == ["p-east-net", "p-west-net"]
        assert [c.target.target for c in batch.skipped] == ["p-east-dns"]
        assert "stale" in batch.skipped[0].refused
        assert batch.new_run_id is None
        assert received(world.sqs, world.apply_url) == []

    def test_apply_all_sends_each_and_audits_each(self, world):
        result = world.batch()
        assert result.action == "apply-all"
        assert "apply requested for 2 of 2 plans; 1 skipped" == result.message
        bodies = received(world.sqs, world.apply_url)
        assert sorted(b["data"]["plan_id"] for b in bodies) == [
            "p-east-net",
            "p-west-net",
        ]
        assert {b["source"] for b in bodies} == {
            "https://c/p-east-net",
            "https://c/p-west-net",
        }
        with world.sessions() as session:
            from tfworker_console import db

            rows = session.query(db.AuditEntry).filter_by(action="plan.apply").all()
        assert sorted(r.target for r in rows) == ["p-east-net", "p-west-net"]
        assert {r.outcome for r in rows} == {"done"} and {r.reason for r in rows} == {
            "bulk"
        }

    def test_replan_all_shares_one_new_run_id(self, world):
        result = world.batch("plan")
        bodies = received(world.sqs, world.plan_url)
        assert len(bodies) == 3
        run_ids = {b["data"]["run_id"] for b in bodies}
        assert len(run_ids) == 1 and run_ids.pop() in result.message
        assert len({b["id"] for b in bodies}) == 3

    def test_a_count_that_changed_sends_nothing(self, world):
        e = refused(lambda: world.batch(expected=3), 409, "not the 3 confirmed")
        assert "nothing was sent" in str(e)
        assert received(world.sqs, world.apply_url) == []

    def test_nothing_to_send(self, world):
        refused(
            lambda: world.batch(plans=[("prod", "p-east-dns")], expected=1),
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
        batch = world.actions().batch_preview(
            OPERATOR, [("prod", "nope")], "apply", NOW, lambda s, p: None
        )
        assert batch.skipped[0].refused == "no plan nope in prod"

    def test_unknown_action(self, world):
        with pytest.raises(ActionError):
            world.actions().batch_preview(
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
        assert "Also different in each message" in confirm
        ascending = client.get("/runs/run-1/apply?sort=data.deployment&order=asc").text
        descending = client.get(
            "/runs/run-1/apply?sort=data.deployment&order=desc"
        ).text
        assert ascending.index("p-east-net</a>") < ascending.index("p-west-net</a>")
        assert descending.index("p-west-net</a>") < descending.index("p-east-net</a>")
        assert 'aria-sort="descending"' in descending
        wrong = client.post(
            "/runs/run-1/apply", data={"expected": "2", "confirm": "apply 3"}
        )
        assert "type apply 2 to confirm" in wrong.text
        assert received(world.sqs, world.apply_url) == []
        done = client.post(
            "/runs/run-1/apply", data={"expected": "2", "confirm": " apply  2 "}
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


def test_sorted_rows_numbers_text_and_missing():
    from tfworker_console.web import _sorted_rows

    rows = [{"fields": f} for f in ({"n": "b"}, {}, {"n": 10}, {"n": 2}, {"n": "a"})]
    assert [r["fields"].get("n") for r in _sorted_rows(rows, "n", False)] == [
        2,
        10,
        "a",
        "b",
        None,
    ]


def test_trigger_why_for_an_unconfigured_store():
    from tfworker_console.api import trigger_why

    plan = type("P", (), {"store": "gone"})()
    assert trigger_why(None, OPERATOR, plan, "apply") == "store gone is not configured"
