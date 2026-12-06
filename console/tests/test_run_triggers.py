import json

import pytest
from test_actions import BUCKET, HOUR, NOW, OPERATOR, manifest
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from test_reconcile import put, record
from test_triggers import PROVENANCE, Triggers, client, received  # noqa: F401

from tfworker_console import queries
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


class TestScreens:
    def test_run_page(self, world, client):  # noqa: F811
        page = client.get("/runs/run-1").text
        assert "pipeline=4821" in page and 'commit <span class="mono">4be1c09' in page
        assert "p-west-net" in page
        assert client.get("/runs/nope").status_code == 404


def test_trigger_why_for_an_unconfigured_store(world, client):  # noqa: F811
    from tfworker_console.api import trigger_why

    actions = client.app.state.actions
    plan = type("P", (), {"store": "gone"})()
    assert trigger_why(None, OPERATOR, plan, "apply") == "store gone is not configured"
    plan.store = "quiet"
    assert trigger_why(actions, OPERATOR, plan, "plan") == (
        "no re-plan trigger is configured for store quiet"
    )


class TestWholeRun:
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
