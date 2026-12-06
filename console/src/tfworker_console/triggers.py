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
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Tuple
from urllib.parse import quote

from jinja2 import TemplateSyntaxError, Undefined, UndefinedError
from jinja2.sandbox import SandboxedEnvironment
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .auth import Principal
from .stores import Credentials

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
    "new_run_id": "Re-plan only: a new ULID run id for the new plan; one id is shared by every message of a Re-plan all.",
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


class TriggerSpec(BaseModel):
    """Where one action's messages go, and what they say."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(True, description="Show and send this action.")
    queue_url: str = Field(description="The SQS queue's URL.")
    region: str = Field(description="The queue's region.")
    credentials: Credentials = Field(
        default_factory=Credentials,
        description="How to reach the queue, the same shapes as a store's; never "
        "taken from the store. The base role or ambient credentials when left out.",
    )
    message: Optional[Dict[str, Any]] = Field(
        None,
        description="The message as a YAML mapping of Jinja string values; "
        "replaces the built-in default when set.",
    )
    message_group_id: Optional[str] = Field(
        None,
        description="FIFO queues: a Jinja string for the message group id. An "
        "apply is deduplicated per plan, a re-plan per message.",
    )

    @field_validator("queue_url")
    @classmethod
    def _url(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("must be an https:// SQS queue URL")
        return value

    @model_validator(mode="after")
    def _templates(self) -> "TriggerSpec":
        try:
            if self.message is not None:
                json.dumps(render(self.message, SAMPLE_CONTEXT), allow_nan=False)
            if self.message_group_id:
                render_value(self.message_group_id, SAMPLE_CONTEXT)
        except _Omit:
            pass
        except (TemplateError, ValueError) as e:
            raise ValueError(str(e)) from None
        return self

    @property
    def fifo(self) -> bool:
        return self.queue_url.endswith(".fifo")


class TriggerConfig(BaseModel):
    """The trigger for each action; an action left out is not offered."""

    model_config = ConfigDict(extra="forbid")

    apply: Optional[TriggerSpec] = Field(
        None, description="Ask for an apply of a pending saved plan."
    )
    plan: Optional[TriggerSpec] = Field(
        None, description="Ask for a new plan made with a saved plan's inputs."
    )

    def spec(self, action: str) -> Optional[TriggerSpec]:
        spec = getattr(self, action, None) if action in ACTIONS else None
        return spec if spec is not None and spec.enabled else None


def resolve(action: str, spec: TriggerSpec) -> Dict[str, Any]:
    """The message template for an action: the spec's own, or the default."""
    return spec.message if spec.message is not None else DEFAULT_MESSAGES[action]


def merge(base: Any, override: Any) -> Any:
    """
    A store's trigger over the global one: mappings merge key by key,
    anything else replaces, and a None (``~``) value removes the key. A
    ``message`` is replaced whole, as it replaces the default.
    """
    if not isinstance(base, Mapping) or not isinstance(override, Mapping):
        return override
    out = dict(base)
    for key, value in override.items():
        if value is None:
            out.pop(key, None)
        elif key in out and key != "message":
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def _drop_nones(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _drop_nones(v) for k, v in value.items() if v is not None}
    return value


def build(
    global_trigger: Optional[dict], store_trigger: Optional[dict]
) -> TriggerConfig:
    """Merge a store's trigger over the global one and validate the result."""
    merged = merge(global_trigger or {}, store_trigger or {})
    return TriggerConfig.model_validate(_drop_nones(merged))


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


@dataclass
class Rendered:
    """A message ready to send."""

    body: Dict[str, Any]
    group_id: Optional[str]
    event_id: str
    # an apply is the same request however often it is sent
    dedup_id: Optional[str] = None

    def text(self) -> str:
        return json.dumps(self.body, separators=(",", ":"), allow_nan=False)


def render_message(
    action: str, spec: TriggerSpec, context: Mapping[str, Any]
) -> Rendered:
    body = render(resolve(action, spec), context)
    group_id = None
    if spec.message_group_id:
        try:
            group = render_value(spec.message_group_id, context)
        except _Omit:
            raise TemplateError("message_group_id rendered to nothing") from None
        group_id = str(group)
    dedup_id = f"apply-{context['plan_id']}"[:128] if action == "apply" else None
    return Rendered(body, group_id, context["event_id"], dedup_id)


def send(
    spec: TriggerSpec, message: Rendered, client_for: Optional[Callable] = None
) -> str:
    """Send a rendered message; returns the SQS message id."""
    client = (client_for or _client)(spec)
    params = {"QueueUrl": spec.queue_url, "MessageBody": message.text()}
    if spec.fifo:
        params["MessageGroupId"] = message.group_id or "tfworker"
        params["MessageDeduplicationId"] = message.dedup_id or message.event_id
    return client.send_message(**params)["MessageId"]


def _client(spec: TriggerSpec):
    return spec.credentials.session(spec.region).client("sqs")


class Policy:
    """
    Who may ask for which action on which definition. Every trigger check
    goes through :meth:`denied`, so a narrower policy can replace this one
    without touching the screens or the API.
    """

    def denied(
        self,
        principal: Optional[Principal],
        action: str,
        store: str,
        deployment: str,
        definition: str,
        group: str,
    ) -> Optional[str]:
        """None when allowed, otherwise why not."""
        if principal is None or not principal.allows("operator", group):
            return f"needs the operator role on {group}"
        return None


PER_MESSAGE = "\u2039per message\u203a"


def _leaves(value: Any, prefix: str = "") -> Dict[str, Any]:
    if isinstance(value, Mapping) and value:
        out: Dict[str, Any] = {}
        for key, item in value.items():
            out.update(_leaves(item, f"{prefix}{key}."))
        return out
    return {prefix[:-1]: json.dumps(value, sort_keys=True)}


def _marked(value: Any, varying: set, prefix: str = "") -> Any:
    if isinstance(value, Mapping) and value:
        return {k: _marked(v, varying, f"{prefix}{k}.") for k, v in value.items()}
    return PER_MESSAGE if prefix[:-1] in varying else value


def fields(body: Any) -> Dict[str, Any]:
    """A message's leaf values by dotted path, such as data.deployment."""
    return {path: json.loads(text) for path, text in _leaves(body).items()}


def columns(messages: List[Rendered], varying: List[str]) -> List[str]:
    """
    The fields a bulk preview shows as columns by default: those that differ
    between messages, apart from each message's own event id and links.
    """
    found = [fields(m.body) for m in messages]

    def quiet(path: str) -> bool:
        values = [f.get(path) for f in found]
        if all(v == m.event_id for v, m in zip(values, messages)):
            return True
        return all(
            isinstance(v, str) and v.startswith(("http://", "https://")) for v in values
        )

    return [p for p in varying if not quiet(p)]


def shared(bodies: List[Any]) -> Tuple[Any, List[str]]:
    """
    What several messages have in common: the first message with each field
    that differs between them shown as PER_MESSAGE, and those fields' paths.
    """
    if not bodies:
        return None, []
    leaves = [_leaves(body) for body in bodies]
    paths = list(dict.fromkeys(p for found in leaves for p in found))
    varying = [p for p in paths if len({found.get(p) for found in leaves}) > 1]
    return _marked(bodies[0], set(varying)), varying


def variables_table() -> List[str]:
    rows = ["| Variable | Value |", "| --- | --- |"]
    rows += [f"| `{name}` | {text} |" for name, text in VARIABLES.items()]
    return rows
