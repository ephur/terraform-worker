import datetime
import json

import boto3
import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_actions import (
    BUCKET,
    GROUPS,
    HOUR,
    NOW,
    OPERATOR,
    PLAN_1,
    PLAN_2,
    PLAN_3,
    QUIET,
    SANDBOX_OPERATOR,
    STALE_AFTER,
    VIEWER,
    World,
    manifest,
    refused,
)
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from test_reconcile import bucket, put, status
from tfworker.report import Provenance
from tfworker.report.models import RepositoryState
from tfworker.util.plan_manifest import S3ManifestStore

from tfworker_console import triggers
from tfworker_console.actions import Actions, build_message_variables
from tfworker_console.app import create_app
from tfworker_console.reconcile import Reconciler
from tfworker_console.settings import ConfigError, ConsoleSettings
from tfworker_console.stores import StoreConfig, StoresFile, load_stores

QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/apply"
PLAN_QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/plan"
URL = f"https://console.example.com/plans/prod/{PLAN_1}"
PROVENANCE = Provenance(
    labels={"origin": "ci"},
    metadata={"pipeline": "4821", "attempt": 2},
    repository=RepositoryState(sha="4be1c09", branch="main"),
)


def spec(**fields):
    return {"queue_url": QUEUE, "region": "us-east-1", **fields}


class TestMerge:
    def test_mappings_merge_scalars_and_lists_replace(self):
        base = {"a": {"x": 1, "y": [1, 2]}, "b": 1}
        assert triggers.merge(base, {"a": {"y": [3]}, "c": 2}) == {
            "a": {"x": 1, "y": [3]},
            "b": 1,
            "c": 2,
        }
        assert triggers.merge(base, {"a": 5}) == {"a": 5, "b": 1}

    def test_none_removes_an_inherited_key(self):
        assert triggers.merge(
            {"a": 1, "b": {"c": 1, "d": 2}}, {"a": None, "b": {"c": None}}
        ) == {"b": {"d": 2}}

    def test_store_over_global(self):
        config = triggers.build(
            {"apply": spec(credentials={"role_arn": "arn:aws:iam::1:role/send"})},
            {"apply": {"queue_url": PLAN_QUEUE, "credentials": None}, "plan": spec()},
        )
        assert config.apply.queue_url == PLAN_QUEUE
        assert config.apply.credentials.kind == "ambient"
        assert config.plan.queue_url == QUEUE

    def test_a_store_can_remove_an_action(self):
        config = triggers.build({"apply": spec(), "plan": spec()}, {"plan": None})
        assert config.spec("plan") is None and config.spec("apply") is not None

    def test_disabled_and_unknown_actions(self):
        config = triggers.build({"apply": spec(enabled=False)}, None)
        assert config.spec("apply") is None
        assert config.spec("destroy") is None

    def test_a_store_message_replaces_the_global_one(self):
        config = triggers.build(
            {"apply": spec(message={"kind": "apply", "who": "{{ user }}"})},
            {"apply": {"message": {"where": "{{ store }}"}}},
        )
        assert config.apply.message == {"where": "{{ store }}"}
        inherited = triggers.build({"apply": spec(message={"kind": "x"})}, {})
        assert inherited.apply.message == {"kind": "x"}

    def test_a_user_message_replaces_the_default(self):
        mine = triggers.TriggerSpec(**spec(message={"only": "{{ definition }}"}))
        assert triggers.resolve("apply", mine) == {"only": "{{ definition }}"}
        default = triggers.TriggerSpec(**spec())
        assert triggers.resolve("plan", default) is triggers.DEFAULT_MESSAGES["plan"]

    @pytest.mark.parametrize(
        "fields, match",
        [
            ({"queue_url": "http://x"}, "https://"),
            ({"message": {"a": "{{ oops"}}, "oops"),
            ({"message_group_id": "{% if %}"}, "message_group_id|if"),
            ({"bogus": 1}, "bogus|extra"),
            ({"message": {"n": float("nan")}}, "is not JSON"),
            ({"credentials": {"role_arn": "a", "profile": "b"}}, "not both"),
        ],
    )
    def test_invalid_specs(self, fields, match):
        with pytest.raises(ValidationError, match=match):
            triggers.build({"apply": spec(**fields)}, None)


class TestRender:
    context = dict(triggers.SAMPLE_CONTEXT, branch=None)

    def test_one_expression_keeps_its_type(self):
        out = triggers.render(
            {
                "labels": "{{ labels }}",
                "n": "{{ metadata.pipeline | int }}",
                "sum": "{{ 1 + 1 }}",
                "flag": "{{ true }}",
                "text": "{{ deployment }}/{{ definition }}",
                "fixed": 3,
            },
            self.context,
        )
        assert out == {
            "labels": {"origin": "ci"},
            "n": 4821,
            "sum": 2,
            "flag": True,
            "text": "prod/network",
            "fixed": 3,
        }

    def test_values_become_json(self):
        out = triggers.render(
            {"pair": "{{ (1, 2) }}", "keys": "{{ {1: 'a'} }}", "r": "{{ range(2) }}"},
            self.context,
        )
        assert out == {"pair": [1, 2], "keys": {"1": "a"}, "r": "range(0, 2)"}
        for bad in (float("inf"), float("nan")):
            with pytest.raises(triggers.TemplateError, match="is not JSON"):
                triggers.render({"v": bad}, self.context)

    def test_unquoted_yaml_dates_and_timestamps_are_sent_as_iso_strings(self):
        message = yaml.safe_load(
            "day: 2026-12-05\n"
            "at: 2026-12-05T10:30:00Z\n"
            "local: 2026-12-05 10:30:00\n"
            "list: [2026-01-02]\n"
            "nested: {since: 2026-01-03}\n"
        )
        out = triggers.render(message, self.context)
        assert out == {
            "day": "2026-12-05",
            "at": "2026-12-05T10:30:00+00:00",
            "local": "2026-12-05T10:30:00",
            "list": ["2026-01-02"],
            "nested": {"since": "2026-01-03"},
        }
        built = triggers.build({"apply": spec(message=message)}, None)
        assert built.apply.message == message
        assert triggers.render({"t": datetime.time(9, 5)}, self.context) == {
            "t": "09:05:00"
        }

    def test_nulls_and_undefined_are_left_out(self):
        out = triggers.render(
            {
                "branch": "{{ branch }}",
                "in_text": "on {{ branch }}",
                "missing": "{{ metadata.nope }}",
                "deeper": "{{ metadata.nope.deeper }}",
                "unknown": "x-{{ not_a_variable }}",
                "list": ["{{ branch }}", "{{ store }}", 1],
                "nested": {"gone": "{{ branch }}", "kept": "{{ user }}"},
                "empty": "",
            },
            self.context,
        )
        assert out == {
            "list": ["prod", 1],
            "nested": {"kept": "jdoe"},
            "empty": "",
        }

    def test_values_that_are_not_json_become_strings(self):
        context = dict(self.context, when=NOW)
        assert triggers.render({"when": "{{ when }}"}, context) == {"when": str(NOW)}

    def test_whitespace_control(self):
        out = triggers.render(
            {"a": "{{- labels -}}", "b": "{{ store -}}", "c": " {{- 1 }} "},
            self.context,
        )
        assert out == {"a": {"origin": "ci"}, "b": "prod", "c": 1}

    def test_tuples_and_loops(self):
        context = dict(self.context, pair=("a", 1))
        assert triggers.render({"p": "{{ pair }}"}, context) == {"p": ["a", 1]}
        out = triggers.render({"l": "{% for x in nope %}{{ x }}{% endfor %}"}, context)
        assert out == {}

    def test_the_variables_table(self):
        table = triggers.variables_table()
        assert table[0] == "| Variable | Value |"
        assert len(table) == len(triggers.VARIABLES) + 2

    def test_errors(self):
        with pytest.raises(triggers.TemplateError):
            triggers.render({"a": "{{ oops"}, self.context)
        with pytest.raises(triggers.TemplateError):
            triggers.render({"a": "{{ 1 / 0 }}"}, self.context)

    def test_the_sandbox(self):
        with pytest.raises(triggers.TemplateError):
            triggers.render({"a": "{{ labels.__class__.__mro__ }}"}, self.context)

    @pytest.mark.parametrize("action", triggers.ACTIONS)
    def test_the_defaults_use_every_variable(self, action):
        text = json.dumps(triggers.DEFAULT_MESSAGES[action])
        used = {name for name in triggers.VARIABLES if "{{ " + name + " }}" in text}
        expected = set(triggers.VARIABLES) - {"action", "new_run_id"}
        assert used == expected

    def test_group_id_must_render(self):
        mine = triggers.TriggerSpec(**spec(message_group_id="{{ metadata.nope }}"))
        with pytest.raises(triggers.TemplateError, match="nothing"):
            triggers.render_message("apply", mine, self.context)

    def test_the_documented_variables_are_the_context(self):
        target = type(
            "T", (), {"store": "prod", "deployment": "east", "definition": "network"}
        )
        context = build_message_variables(
            "plan",
            target,
            manifest(provenance=PROVENANCE),
            OPERATOR,
            URL,
            "new-run",
            "event",
        )
        assert list(context) == list(triggers.VARIABLES)
        assert set(triggers.SAMPLE_CONTEXT) == set(triggers.VARIABLES)
        assert context["metadata"] == {"pipeline": "4821", "attempt": 2}
        assert (context["commit"], context["branch"]) == ("4be1c09", "main")

    def test_a_manifest_without_metadata(self):
        target = type(
            "T", (), {"store": "prod", "deployment": "east", "definition": "network"}
        )
        context = build_message_variables(
            "apply", target, manifest(expires_at=None), OPERATOR, URL, "r", "e"
        )
        assert context["metadata"] == {} and context["commit"] is None
        assert context["new_run_id"] is None and context["plan_expires_at"] is None


class TestStoresFile:
    def test_global_and_store_triggers(self, tmp_path):
        path = tmp_path / "stores.yaml"
        path.write_text(
            "trigger:\n"
            "  apply:\n"
            f"    queue_url: {QUEUE}\n"
            "    region: us-east-1\n"
            "stores:\n"
            "  - name: prod\n    region: us-east-1\n    bucket: a\n"
            "  - name: sandbox\n    region: us-west-2\n    bucket: b\n"
            "    trigger:\n      apply: ~\n"
            f"      plan:\n        queue_url: {PLAN_QUEUE}\n        region: us-west-2\n"
        )
        prod, sandbox = load_stores(str(path))
        assert prod.triggers.spec("apply").queue_url == QUEUE
        assert prod.triggers.spec("plan") is None
        assert sandbox.triggers.spec("apply") is None
        assert sandbox.triggers.spec("plan").region == "us-west-2"

    def test_an_invalid_merge_names_the_store(self, tmp_path):
        path = tmp_path / "stores.yaml"
        path.write_text(
            "trigger:\n  apply:\n    region: us-east-1\n"
            "stores:\n  - name: prod\n    region: us-east-1\n    bucket: a\n"
        )
        with pytest.raises(ConfigError, match="trigger for store prod.*queue_url"):
            load_stores(str(path))

    def test_a_store_on_its_own(self):
        assert (
            StoreConfig(name="x", region="r", bucket="b").triggers.spec("apply") is None
        )
        assert StoresFile().stores == []


TRIGGER = {
    "apply": spec(),
    "plan": spec(queue_url=PLAN_QUEUE),
}
STORE = StoreConfig(
    name="prod",
    region="us-east-1",
    bucket=BUCKET,
    prefix="tf/{deployment}",
    trigger=TRIGGER,
)


def store_with(trigger):
    return StoreConfig(
        name="prod",
        region="us-east-1",
        bucket=BUCKET,
        prefix="tf/{deployment}",
        trigger=trigger,
    )


def queue(name):
    sqs = boto3.client("sqs", region_name="us-east-1")
    return sqs.create_queue(QueueName=name)["QueueUrl"], sqs


def received(sqs, url):
    messages = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get(
        "Messages", []
    )
    return [json.loads(m["Body"]) for m in messages]


class Triggers(World):
    def __init__(self, sessions, store=STORE):  # noqa: F811
        super().__init__(sessions)
        self.store = store
        self.apply_url, self.sqs = queue("apply")
        self.plan_url, _ = queue("plan")

    def reconcile(self):
        Reconciler([self.store], self.sessions, lambda: NOW, GROUPS).reconcile_all()

    def actions(self, **kw) -> Actions:
        return Actions({"prod": self.store}, self.sessions, GROUPS, STALE_AFTER, **kw)

    def send(
        self, action="apply", who=OPERATOR, plan_id=PLAN_1, now=NOW, url=URL, **kw
    ):
        return self.actions(**kw).trigger(who, "prod", plan_id, action, now, url)


@pytest.fixture
def world(aws, sessions):  # noqa: F811
    return Triggers(sessions)


class TestApply:
    def test_sends_one_definition_and_audits(self, world):
        world.add_plan(manifest(provenance=PROVENANCE))
        world.state()
        world.reconcile()
        result = world.send()
        assert result.outcome == "done" and "message" in result.message
        (body,) = received(world.sqs, world.apply_url)
        assert body["type"] == "io.tfworker.apply.requested.v1"
        assert body["subject"] == "east/network"
        assert body["source"] == URL
        data = body["data"]
        assert data["definition"] == "network" and data["plan_id"] == PLAN_1
        assert data["run_id"] == "run-1" and data["requested_by"] == "olga"
        assert data["metadata"] == {"pipeline": "4821", "attempt": 2}
        assert "branch" in data and "plan_expires_at" in data
        (entry,) = world.audit()
        assert entry.action == "plan.apply" and entry.outcome == "done"
        assert entry.target == PLAN_1 and "message" in entry.detail
        # the console never moves the plan
        assert world.row().status == "pending"

    def test_a_custom_message(self, world):
        store = store_with(
            {
                "apply": spec(
                    message={
                        "limit": "{{ definition }}",
                        "pr": "{{ metadata.pull_request }}",
                        "attempt": "{{ metadata.attempt }}",
                    }
                )
            }
        )
        world.store = store
        world.add_plan(manifest(provenance=PROVENANCE))
        world.state()
        world.reconcile()
        world.send()
        assert received(world.sqs, world.apply_url) == [
            {"limit": "network", "attempt": 2}
        ]

    @pytest.mark.parametrize(
        "plan, state, match",
        [
            (dict(status="applied"), 3, "applied, not pending"),
            (dict(expires_at=NOW - HOUR), 3, "expired"),
            (dict(created=NOW - 25 * HOUR), 3, "plan TTL"),
            (dict(storage="local"), 3, "kept local"),
            (dict(), 4, "stale: the state moved from serial 3 to 4"),
        ],
    )
    def test_refuses_plans_that_are_not_current(self, world, plan, state, match):
        world.add_plan(manifest(**plan))
        world.state(serial=state)
        world.reconcile()
        refused(lambda: world.send(), 409, match)
        assert received(world.sqs, world.apply_url) == []
        assert world.audit()[-1].outcome == "refused"

    def test_refuses_a_superseded_sibling(self, world):
        world.add_plan(manifest())
        world.add_plan(
            manifest(
                plan_id=PLAN_2,
                run_id="run-2",
                created=NOW - HOUR / 2,
                plan_key="tf/east/run-2/network/terraform.tfplan",
            )
        )
        world.state()
        world.reconcile()
        refused(lambda: world.send(), 409, f"newer pending plan {PLAN_2}")
        world.send(plan_id=PLAN_2)
        assert len(received(world.sqs, world.apply_url)) == 1

    def test_authorization(self, world):
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        refused(lambda: world.send(who=VIEWER), 403, "operator role on Production")
        # a group the caller can't see is not there at all
        refused(lambda: world.send(who=SANDBOX_OPERATOR), 404, "no plan")
        assert [e.outcome for e in world.audit()] == ["forbidden"]

    def test_a_narrower_policy_plugs_in(self, world):
        class OnlyDns(triggers.Policy):
            def denied(self, principal, action, store, deployment, definition, group):
                if definition != "dns":
                    return f"{principal.name} may only {action} dns"
                return None

        world.add_plan(manifest())
        world.state()
        world.reconcile()
        refused(lambda: world.send(policy=OnlyDns()), 403, "olga may only apply dns")

    def test_no_trigger_for_the_store(self, world):
        world.store = store_with({"plan": spec()})
        world.add_plan(manifest())
        world.reconcile()
        refused(lambda: world.send(), 409, "no apply trigger is configured")

    def test_unknown(self, world):
        world.add_plan(manifest())
        world.reconcile()
        refused(lambda: world.send(action="destroy"), 404, "no trigger named")
        refused(lambda: world.send(plan_id="nope"), 404, "no plan nope")

    def test_a_missing_manifest(self, world):
        key = world.add_plan(manifest())
        world.reconcile()
        world.s3.delete_object(Bucket=BUCKET, Key=key)
        refused(lambda: world.send(), 409, "gone or unreadable")

    def test_a_failed_send(self, world):
        class Broken:
            def send_message(self, **kw):
                raise RuntimeError("queue is down")

        world.add_plan(manifest())
        world.state()
        world.reconcile()
        refused(
            lambda: world.send(queue_client_for=lambda spec: Broken()), 502, "failed"
        )
        assert world.audit()[-1].outcome == "failed"

    def test_a_queue_that_refuses(self, world):
        world.store = store_with(
            {"apply": spec(queue_url=QUEUE.replace("apply", "missing"))}
        )
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        refused(lambda: world.send(), 502, "message could not be sent")

    def test_a_second_apply_within_15_minutes_is_refused(self, world):
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        world.send()
        held = refused(lambda: world.send(now=NOW + HOUR / 6), 409, "olga asked")
        assert "15 minutes" in str(held)
        world.send(now=NOW + HOUR / 2)
        assert len(received(world.sqs, world.apply_url)) == 2

    def test_an_apply_still_sending_holds_back_another(self, world, monkeypatch):
        from tfworker_console.actions import Actions

        world.add_plan(manifest())
        world.state()
        world.reconcile()
        monkeypatch.setattr(Actions, "_audit_end", lambda *a: None)
        world.send()
        refused(lambda: world.send(now=NOW + HOUR / 6), 409, "olga asked")

    def test_newer_plans_that_cannot_apply_do_not_supersede(self, world):
        world.add_plan(manifest())
        for plan_id, fields in (
            (PLAN_2, dict(expires_at=NOW - HOUR / 4)),
            (PLAN_3, dict(storage="preview")),
        ):
            world.add_plan(
                manifest(
                    plan_id=plan_id,
                    run_id=plan_id,
                    created=NOW - HOUR / 2,
                    plan_key=f"tf/east/{plan_id}/network/terraform.tfplan",
                    **fields,
                )
            )
        world.state()
        world.reconcile()
        world.send()

    def test_supersession_is_read_from_the_store(self, world):
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        newer = manifest(
            plan_id=PLAN_2,
            run_id="run-2",
            created=NOW - HOUR / 2,
            plan_key="tf/east/run-2/network/terraform.tfplan",
        )
        key = world.add_plan(newer)
        # saved after the last reconcile, and still counted
        refused(lambda: world.send(), 409, f"newer pending plan {PLAN_2}")
        # discarded in the store but still pending in the projection
        world.reconcile()
        world.plans().write(key, newer.moved("discarded", NOW))
        world.send()

    def test_without_a_console_url(self, world):
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        world.send(url=None)
        (body,) = received(world.sqs, world.apply_url)
        assert "source" not in body

    def test_fifo_queues(self, world):
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(
            QueueName="apply.fifo", Attributes={"FifoQueue": "true"}
        )["QueueUrl"]
        world.store = store_with(
            {"apply": spec(queue_url=url, message_group_id="{{ deployment }}")}
        )
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        world.send()
        messages = sqs.receive_message(QueueUrl=url, AttributeNames=["All"])["Messages"]
        assert messages[0]["Attributes"]["MessageGroupId"] == "east"
        assert messages[0]["Attributes"]["MessageDeduplicationId"] == f"apply-{PLAN_1}"

    def test_fifo_defaults(self, world):
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="plan.fifo", Attributes={"FifoQueue": "true"})[
            "QueueUrl"
        ]
        world.store = store_with({"plan": spec(queue_url=url)})
        world.add_plan(manifest())
        world.reconcile()
        world.send(action="plan")
        refused(lambda: world.send(action="plan"), 409, "asked for this re-plan")
        world.send(action="plan", now=NOW + HOUR)
        messages = sqs.receive_message(
            QueueUrl=url, AttributeNames=["All"], MaxNumberOfMessages=10
        )["Messages"]
        assert {m["Attributes"]["MessageGroupId"] for m in messages} == {"tfworker"}
        assert len(messages) == 2


class TestReplan:
    @pytest.mark.parametrize("status", ["pending", "stale", "applied", "superseded"])
    def test_from_any_status(self, world, status):
        world.add_plan(manifest(status=status, provenance=PROVENANCE))
        world.state(serial=9)
        world.reconcile()
        result = world.send(action="plan")
        assert "as run" not in result.message
        (body,) = received(world.sqs, world.plan_url)
        assert body["type"] == "io.tfworker.plan.requested.v1"
        data = body["data"]
        assert data["run_id"] == "run-1"
        assert data["source_plan_id"] == PLAN_1
        assert data["labels"] == {"origin": "ci"}
        assert data["metadata"] == {"pipeline": "4821", "attempt": 2}
        assert data["commit"] == "4be1c09"
        assert world.audit()[-1].action == "plan.replan"

    def test_needs_the_role_too(self, world):
        world.add_plan(manifest())
        world.reconcile()
        refused(lambda: world.send(action="plan", who=VIEWER), 403, "operator")


class TestPreview:
    def test_renders_without_sending_or_auditing(self, world):
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        check = world.actions().trigger_preview(
            OPERATOR, "prod", PLAN_1, "apply", NOW, URL
        )
        assert check.refused is None and check.queue == QUEUE
        assert check.message.body["data"]["plan_id"] == PLAN_1
        assert received(world.sqs, world.apply_url) == [] and world.audit() == []

    def test_says_why_it_would_be_refused(self, world):
        world.add_plan(manifest())
        world.state(serial=5)
        world.reconcile()
        check = world.actions().trigger_preview(
            OPERATOR, "prod", PLAN_1, "apply", NOW, URL
        )
        assert "stale" in check.refused and check.message is None
        denied = world.actions().trigger_preview(
            VIEWER, "prod", PLAN_1, "plan", NOW, URL
        )
        assert "operator" in denied.refused

    def test_a_store_error(self, world):
        world.add_plan(manifest())
        world.reconcile()
        world.state()
        world.s3.put_object(
            Bucket=BUCKET, Key="tf/east/network/terraform.tfstate", Body=b"[1]"
        )
        check = world.actions().trigger_preview(
            OPERATOR, "prod", PLAN_1, "apply", NOW, URL
        )
        assert "could not be read" in check.refused

    def test_previewing_does_not_project(self, world, mocker):
        world.add_plan(manifest())
        world.reconcile()
        world.plans().write(
            world.plans().record_key("network", PLAN_1),
            manifest().moved("discarded", NOW),
        )
        check = world.actions().trigger_preview(
            OPERATOR, "prod", PLAN_1, "apply", NOW, URL
        )
        assert "discarded" in check.refused
        assert world.row().status == "pending"

    def test_a_message_that_does_not_render(self, world):
        world.store = store_with(
            {"plan": spec(message={"x": "{{ metadata.attempt / 0 }}"})}
        )
        world.add_plan(manifest(provenance=PROVENANCE))
        world.reconcile()
        check = world.actions().trigger_preview(
            OPERATOR, "prod", PLAN_1, "plan", NOW, URL
        )
        assert "can't be rendered" in check.refused
        refused(lambda: world.send(action="plan"), 409, "can't be rendered")


@pytest.fixture
def client(world, engine, tmp_path):  # noqa: F811
    stores = tmp_path / "stores.yaml"
    stores.write_text(
        "trigger:\n"
        f"  apply:\n    queue_url: {QUEUE}\n    region: us-east-1\n"
        f"  plan:\n    queue_url: {PLAN_QUEUE}\n    region: us-east-1\n"
        "stores:\n  - name: prod\n    region: us-east-1\n    bucket: state\n"
        "    prefix: tf/{deployment}\n"
        "  - name: quiet\n    region: us-east-1\n    bucket: quiet\n"
        "    trigger:\n      apply: ~\n      plan: ~\n"
    )
    groups = tmp_path / "groups.yaml"
    groups.write_text(
        "groups:\n  - name: Production\n    plan_ttl: 1d\n  - name: Sandbox\n"
        "rules:\n  - match: 'sandbox-*'\n    group: Sandbox\n"
        "  - match: '*'\n    group: Production\n"
    )
    app = create_app(
        ConsoleSettings(
            database_url=engine.url.render_as_string(hide_password=False),
            stores_file=str(stores),
            groups_file=str(groups),
            reconcile_interval=0,
            public_url="https://console.example.com/",
        )
    )
    app.state.sessions = world.sessions
    app.state.actions.sessions = world.sessions
    app.state.clock = lambda: NOW
    return TestClient(app)


class TestScreens:
    def test_plan_page_confirm_and_send(self, world, client):
        world.add_plan(manifest(provenance=PROVENANCE))
        world.state()
        world.reconcile()
        page = client.get(f"/plans/prod/{PLAN_1}").text
        assert f'href="/plans/prod/{PLAN_1}/apply"' in page
        assert f'href="/plans/prod/{PLAN_1}/replan"' in page
        confirm = client.get(f"/plans/prod/{PLAN_1}/apply").text
        assert 'Apply <span class="mono">network</span> in east?' in confirm
        assert "io.tfworker.apply.requested.v1" in confirm
        assert f"https://console.example.com/plans/prod/{PLAN_1}" in confirm
        assert f'action="/plans/prod/{PLAN_1}/apply"' in confirm
        done = client.post(f"/plans/prod/{PLAN_1}/apply", data={"back": "plan"})
        assert done.url.path == f"/plans/prod/{PLAN_1}"
        assert 'class="notice ok"' in done.text and "apply requested" in done.text
        assert len(received(world.sqs, world.apply_url)) == 1
        assert "plan.apply" in client.get("/audit").text

    def test_a_refused_confirm_page(self, world, client):
        world.add_plan(manifest())
        world.state(serial=8)
        world.reconcile()
        confirm = client.get(f"/plans/prod/{PLAN_1}/apply").text
        assert "can't be sent" in confirm and "stale" in confirm
        assert "Send apply" not in confirm

    def test_unknown_pages(self, world, client):
        world.add_plan(manifest())
        world.reconcile()
        assert client.get(f"/plans/prod/{PLAN_1}/destroy").status_code == 404
        assert client.get("/plans/prod/nope/replan").status_code == 404

    def test_definition_page_buttons_and_reasons(self, world, client):
        world.add_plan(manifest())
        world.add_plan(
            manifest(
                plan_id=PLAN_2,
                run_id="run-2",
                created=NOW - HOUR / 2,
                plan_key="tf/east/run-2/network/terraform.tfplan",
            )
        )
        world.add_plan(manifest(deployment="west", plan_id=PLAN_3, status="applied"))
        for deployment in ("east", "west"):
            put(
                world.s3,
                BUCKET,
                f"tf/{deployment}/_tfworker/live/status/network.json",
                status(deployment, f"tf/{deployment}", "network"),
            )
        world.reconcile()
        page = client.get("/definitions/network").text
        assert f'href="/plans/prod/{PLAN_2}/apply"' in page
        assert f'href="/plans/prod/{PLAN_1}/apply"' not in page
        assert "superseded by a newer pending plan" in page
        assert f'href="/plans/prod/{PLAN_1}/replan"' in page
        # west has no pending plan: re-plan from its newest, no apply
        assert "No plan is pending" in page
        assert f'href="/plans/prod/{PLAN_3}/replan"' in page
        assert "the plan is applied" not in page

    def test_no_buttons_for_a_viewer(self, world, client, monkeypatch):
        world.add_plan(manifest())
        world.reconcile()
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", VIEWER)
        page = client.get(f"/plans/prod/{PLAN_1}").text
        assert f'href="/plans/prod/{PLAN_1}/apply"' not in page
        assert "needs the operator role on Production" in page

    def test_a_store_without_triggers_has_no_buttons(self, world, client):
        quiet = bucket("quiet")
        plans = S3ManifestStore(quiet, "quiet", "terraform/state/east")
        plan = manifest(
            plan_id=QUIET, plan_key="terraform/state/east/network/terraform.tfplan"
        )
        plans.write(plans.record_key("network", QUIET), plan)
        Reconciler(
            load_stores(client.app.state.settings.stores_file),
            world.sessions,
            lambda: NOW,
            GROUPS,
        ).reconcile_all()
        page = client.get(f"/plans/quiet/{QUIET}").text
        assert f"/{QUIET}/apply" not in page and "Re-plan" not in page

    @pytest.mark.parametrize(
        "fields, why",
        [
            (dict(status="applied"), "the plan is applied"),
            (dict(storage="local"), "kept local"),
            (dict(expired=True), "expired"),
            (dict(over_ttl=True), "plan TTL"),
        ],
    )
    def test_apply_blocked_reasons(self, fields, why):
        from tfworker_console.api import _apply_blocked_reason
        from tfworker_console.queries import PlanView

        values = dict(
            store="prod",
            deployment="east",
            group="Production",
            definition="network",
            plan_id="p",
            run_id="r",
            status="pending",
            storage="backend",
            destroy=False,
            created_at=NOW,
        )
        plan = PlanView(**{**values, **fields})
        assert why in _apply_blocked_reason(plan, False)
        assert _apply_blocked_reason(PlanView(**values), False) is None

    def test_viewers_are_refused_on_screens_and_api(self, world, client, monkeypatch):
        world.add_plan(manifest())
        world.reconcile()
        monkeypatch.setattr("tfworker_console.security.DEV_PRINCIPAL", VIEWER)
        page = client.post(f"/plans/prod/{PLAN_1}/apply", data={"back": "plan"})
        assert 'class="notice bad"' in page.text and "operator role" in page.text
        api = client.post(f"/api/v1/plans/prod/{PLAN_1}/replan")
        assert api.status_code == 403
        assert received(world.sqs, world.plan_url) == []

    def test_api(self, world, client):
        world.add_plan(manifest())
        world.state()
        world.reconcile()
        response = client.post(f"/api/v1/plans/prod/{PLAN_1}/replan")
        assert response.status_code == 200, response.text
        assert response.json()["action"] == "replan"
        (body,) = received(world.sqs, world.plan_url)
        assert body["source"] == f"https://console.example.com/plans/prod/{PLAN_1}"
        again = client.post(f"/api/v1/plans/prod/{PLAN_1}/apply")
        assert again.status_code == 200
