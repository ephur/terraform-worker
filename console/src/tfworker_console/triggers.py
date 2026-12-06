"""
Apply and re-plan triggers: messages the console sends to the queue that
starts worker runs.

The console never runs terraform. An operator asks for an apply of a saved
plan, or a re-plan made with the same inputs, and the console renders a
message and sends it to SQS; the worker's apply gate stays the check on
every apply. Both actions share one path, parameterized by the action.

A ``trigger:`` block at the top of the stores file is the default for every
store, and a store's own ``trigger:`` is deep-merged over it when the file
loads: mappings merge key by key, scalars and lists replace, and ``~``
removes an inherited key. The merged result is validated per store.

A message is a YAML mapping whose string values are Jinja templates. Each
is rendered against the variables in :data:`VARIABLES`; a value that is
exactly one ``{{ expression }}`` keeps the expression's type, and a value
that renders to null or uses an undefined variable is left out. The result
is sent as JSON.
"""

import datetime
import math
import re
from typing import Any, Dict, List, Literal, Mapping
from urllib.parse import quote

from jinja2 import TemplateSyntaxError, Undefined, UndefinedError
from jinja2.sandbox import SandboxedEnvironment

Action = Literal["apply", "plan"]
ACTIONS = ("apply", "plan")

# what each action is called in URLs, buttons and the audit log
VERBS = {"apply": "apply", "plan": "replan"}
LABELS = {"apply": "Apply", "plan": "Re-plan"}
# a URL's or API call's name for a trigger, to the action it sends
BY_VERB = {verb: action for action, verb in VERBS.items()}


def plan_url(base: str, store: str, plan_id: str) -> str:
    """The console page of a plan, under the console's public URL."""
    return f"{base.rstrip('/')}/plans/{quote(store, safe='')}/{quote(plan_id, safe='')}"


VARIABLES: Dict[str, str] = {
    "action": "`apply` or `plan`.",
    "deployment": "The plan's deployment.",
    "definition": "The plan's definition; each message is for this one definition.",
    "store": "The console store the plan is in.",
    "run_id": "The run id of the source plan.",
    "plan_id": "The source plan's id.",
    "new_run_id": "Re-plan only: a new ULID run id for the new plan.",
    "event_id": "A new ULID for this message.",
    "console_url": "Link to the source plan's page; needs `TFWORKER_CONSOLE_PUBLIC_URL`.",
    "user": "The console user who asked.",
    "commit": "The commit of the configuration checkout recorded on the plan.",
    "branch": "The branch of that checkout.",
    "labels": "The run's `--run-label` values, a map.",
    "metadata": "The run's `reporting.metadata`, a map.",
    "plan_created_at": "When the source plan was made (ISO 8601).",
    "plan_expires_at": "When the source plan expires (ISO 8601), if it does.",
}

_DATA = {
    "deployment": "{{ deployment }}",
    "definition": "{{ definition }}",
    "store": "{{ store }}",
    "requested_by": "{{ user }}",
    "commit": "{{ commit }}",
    "branch": "{{ branch }}",
    "labels": "{{ labels }}",
    "metadata": "{{ metadata }}",
    "plan_created_at": "{{ plan_created_at }}",
    "plan_expires_at": "{{ plan_expires_at }}",
}

DEFAULT_MESSAGES: Dict[str, Dict[str, Any]] = {
    "apply": {
        "specversion": "1.0",
        "id": "{{ event_id }}",
        "type": "io.tfworker.apply.requested.v1",
        "source": "{{ console_url }}",
        "subject": "{{ deployment }}/{{ definition }}",
        "datacontenttype": "application/json",
        "data": {"run_id": "{{ run_id }}", "plan_id": "{{ plan_id }}", **_DATA},
    },
    "plan": {
        "specversion": "1.0",
        "id": "{{ event_id }}",
        "type": "io.tfworker.plan.requested.v1",
        "source": "{{ console_url }}",
        "subject": "{{ deployment }}/{{ definition }}",
        "datacontenttype": "application/json",
        "data": {
            "run_id": "{{ new_run_id }}",
            "source_run_id": "{{ run_id }}",
            "source_plan_id": "{{ plan_id }}",
            **_DATA,
        },
    },
}

SAMPLE_CONTEXT: Dict[str, Any] = {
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

_ONE_EXPRESSION = re.compile(
    r"^\s*\{\{-?(?P<expr>(?:(?!-?\}\}|\{\{).)*)-?\}\}\s*$", re.S
)


class _Missing(Undefined):
    """Undefined that stops a render instead of printing nothing."""

    def __str__(self) -> str:
        self._fail_with_undefined_error()
        return ""  # pragma: no cover

    def __iter__(self):
        self._fail_with_undefined_error()
        return iter(())  # pragma: no cover


_ENV = SandboxedEnvironment(undefined=_Missing, autoescape=False)


class _Omit(Exception):
    """A value that renders to nothing is left out of the message."""


class TemplateError(ValueError):
    """A message template that can't be rendered."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise TemplateError(f"{value!r} is not a JSON number")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)


def render_value(value: Any, context: Mapping[str, Any]) -> Any:
    """Render one template value; raises _Omit when it renders to nothing."""
    if isinstance(value, Mapping):
        return render(value, context)
    if isinstance(value, list):
        out = []
        for item in value:
            try:
                out.append(render_value(item, context))
            except _Omit:
                continue
        return out
    if isinstance(value, (datetime.date, datetime.time)):
        raise TemplateError(f"{value!r} is not JSON; quote dates and times")
    if not isinstance(value, str):
        return _jsonable(value)
    names = _strict(context)
    try:
        match = _ONE_EXPRESSION.match(value)
        if match:
            result = _ENV.compile_expression(match["expr"], undefined_to_none=False)(
                **names
            )
            if result is None or isinstance(result, Undefined):
                raise _Omit()
            return _jsonable(result)
        rendered = _ENV.from_string(value).render(**names)
    except _Omit:
        raise
    except UndefinedError:
        raise _Omit() from None
    except TemplateSyntaxError as e:
        raise TemplateError(f"{value!r}: {e.message}") from None
    except Exception as e:
        raise TemplateError(f"{value!r}: {e}") from None
    return rendered


def render(template: Mapping[str, Any], context: Mapping[str, Any]) -> Dict[str, Any]:
    """Render a message template into the message to send."""
    out = {}
    for key, value in template.items():
        try:
            out[str(key)] = render_value(value, context)
        except _Omit:
            continue
    return out


def _strict(context: Mapping[str, Any]) -> Dict[str, Any]:
    """The context with None values as undefined, so they leave their value out."""
    return {k: (_Missing(name=k) if v is None else v) for k, v in context.items()}


def variables_table() -> List[str]:
    rows = ["| Variable | Value |", "| --- | --- |"]
    rows += [f"| `{name}` | {text} |" for name, text in VARIABLES.items()]
    return rows
