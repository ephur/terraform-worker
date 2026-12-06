import json

import pytest
from test_actions import NOW
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from tfworker.report import Provenance
from tfworker.report.models import RepositoryState

from tfworker_console import triggers

QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/apply"
PLAN_QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/plan"
URL = "https://console.example.com/plans/prod/plan-1"
PROVENANCE = Provenance(
    labels={"origin": "ci"},
    metadata={"pipeline": "4821", "attempt": 2},
    repository=RepositoryState(sha="4be1c09", branch="main"),
)
CONTEXT = {
    "action": "apply",
    "deployment": "prod",
    "definition": "network",
    "store": "prod",
    "run_id": "01JF3KQ8ZC4V6W2N9D7XRT5M1A",
    "plan_id": "01JF3KR1A2B3C4D5E6F7G8H9JK",
    "new_run_id": "01JF5C2X7HJ0R3T8KQ4M6V9B2D",
    "event_id": "01JF5C2W0000000000000000Q8",
    "console_url": "https://console.example.com/plans/prod/01JF3KR1A2B3C4D5E6F7G8H9JK",
    "user": "jdoe",
    "commit": "4be1c09",
    "branch": "main",
    "labels": {"origin": "ci"},
    "metadata": {"pipeline": "4821"},
    "plan_created_at": "2026-12-05T14:03:00+00:00",
    "plan_expires_at": "2026-12-12T14:03:00+00:00",
}


def spec(**fields):
    return {"queue_url": QUEUE, "region": "us-east-1", **fields}


class TestRender:
    context = dict(CONTEXT, branch=None)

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
