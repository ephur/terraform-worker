import json

import pytest
from pydantic import ValidationError
from test_actions import BUCKET, NOW
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from tfworker.report import Provenance
from tfworker.report.models import RepositoryState

from tfworker_console import triggers
from tfworker_console.settings import ConfigError
from tfworker_console.stores import StoreConfig, StoresFile, load_stores

QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/apply"
PLAN_QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/plan"
URL = "https://console.example.com/plans/prod/plan-1"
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
            ({"message": {"when": __import__("datetime").date(2026, 1, 1)}}, "JSON"),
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
        expected = set(triggers.VARIABLES) - {"action"}
        if action == "apply":
            expected -= {"new_run_id"}
        assert used == expected

    def test_group_id_must_render(self):
        mine = triggers.TriggerSpec(**spec(message_group_id="{{ metadata.nope }}"))
        with pytest.raises(triggers.TemplateError, match="nothing"):
            triggers.render_message("apply", mine, self.context)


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
