"""AWS SQS handler for Terraform worker.

Example basic configuration::

    handlers:
      - name: sqs
        options:
          queues:
            - https://sqs.us-east-1.amazonaws.com/123456789012/my-queue
          include_plan: true

Advanced configuration with per-queue rules::

    handlers:
      - name: sqs
        options:
          queues:
            https://sqs.us-east-1.amazonaws.com/123456789012/plan-queue:
              actions: [plan]
              stages: [post]
            https://sqs.us-east-1.amazonaws.com/123456789012/apply-queue:
              actions: [apply]
              results: [0]

CloudEvents configuration, publishing the report events (run records,
definition status, plan manifests and lock waits) to queues and an
EventBridge bus::

    handlers:
      - name: sqs
        options:
          format: cloudevents
          queues:
            https://sqs.us-east-1.amazonaws.com/123456789012/all-events:
              types: ["*"]
            https://sqs.us-east-1.amazonaws.com/123456789012/plans:
              types: [io.tfworker.plan.*]
          event_bus: tfworker
          types: [io.tfworker.run.v1, io.tfworker.status.v1]

In the `cloudevents` format, `types` filters events by type (shell-style
patterns). The top-level `types` applies to the bus and to every queue
without its own `types`. The per-queue `actions`, `stages` and `results` do
not apply.
"""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Union

import click
from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import BaseModel, Field, model_validator

import tfworker.report.events as events
import tfworker.util.log as log
from tfworker.custom_types.terraform import TerraformAction, TerraformStage
from tfworker.exceptions import HandlerError

from .base import BaseHandler
from .registry import HandlerRegistry

if TYPE_CHECKING:
    from tfworker.commands.terraform import TerraformResult
    from tfworker.definitions.model import Definition


CLOUDEVENTS_CONTENT_TYPE = "application/cloudevents+json"
MISSING_QUEUE_CODES = {
    "AWS.SimpleQueueService.NonExistentQueue",
    "QueueDoesNotExist",
}
DENIED_CODES = {
    "AccessDenied",
    "AccessDeniedException",
    "AWS.SimpleQueueService.AccessDenied",
}
REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d+$")


class QueueRule(BaseModel):
    actions: List[TerraformAction] | None = Field(
        default=None,
        description="Actions sent to this queue; the handler's actions when unset.",
    )
    stages: List[TerraformStage] | None = Field(
        default=None,
        description="Stages sent to this queue; the handler's stages when unset.",
    )
    results: List[int] | None = Field(
        default=None,
        description="Terraform exit codes sent to this queue; the handler's results when unset.",
    )
    types: List[str] | None = Field(
        default=None,
        min_length=1,
        description="CloudEvents types sent to this queue (shell-style patterns); the handler's types when unset.",
    )


class SQSConfig(BaseModel):
    queues: List[str] | Dict[str, QueueRule] = Field(
        default_factory=list,
        description="Queue URLs, or a map of queue URL to rules for that queue.",
    )
    actions: List[TerraformAction] | None = Field(
        default=None, description="Legacy format: actions to send; all when unset."
    )
    stages: List[TerraformStage] | None = Field(
        default=None,
        description="Legacy format: stages to send; pre and post when unset.",
    )
    results: List[int] | None = Field(
        default=None,
        description="Legacy format: terraform exit codes to send; when set, messages without a result, such as pre stages, are not sent.",
    )
    include_plan: bool = Field(
        default=False,
        description="Include plan file content when sending post plan messages",
    )
    format: Literal["legacy", "cloudevents"] = Field(
        default="legacy",
        description="legacy sends one message per terraform stage; cloudevents publishes the report events",
    )
    types: List[str] | None = Field(
        default=None,
        min_length=1,
        description="CloudEvents types to publish (shell-style patterns); all when unset",
    )
    event_bus: Optional[str] = Field(
        default=None, description="An EventBridge bus to publish CloudEvents to"
    )
    event_source: str = Field(
        default="tfworker", description="The EventBridge Source of published events"
    )

    @model_validator(mode="after")
    def _targets(self) -> "SQSConfig":
        if self.format == "legacy":
            if self.event_bus is not None or self.types is not None:
                raise ValueError("event_bus and types need format: cloudevents")
        elif not self.queues and not self.event_bus:
            raise ValueError("cloudevents needs queues, an event_bus, or both")
        return self


@HandlerRegistry.register("sqs")
class SQSHandler(BaseHandler):
    """Send execution details to AWS SQS."""

    actions = [
        TerraformAction.PLAN,
        TerraformAction.APPLY,
        TerraformAction.DESTROY,
        TerraformAction.INIT,
    ]
    config_model = SQSConfig
    _ready = False

    def __init__(self, config: SQSConfig) -> None:
        self.config = config
        self._app_state = None
        self._sqs_client = None
        self._sqs_clients: Dict[str, Any] = {}
        self._events_client = None
        self._events_clients: Dict[str, Any] = {}
        self._ready = False
        if self._queue_urls():
            self._validate_queues()
        if config.event_bus:
            self._validate_event_bus()
        if config.format == "cloudevents":
            events.subscribe(self)

    @property
    def app_state(self):
        if self._app_state is None:
            self._app_state = click.get_current_context().obj
        return self._app_state

    @property
    def sqs_client(self):
        if self._sqs_client is None:
            aws = self.app_state.authenticators.get("aws")
            if aws is None:
                raise ValueError("AWS authenticator not available")
            self._sqs_client = aws.session.client("sqs", config=self._client_config())
        return self._sqs_client

    @property
    def events_client(self):
        if self._events_client is None:
            aws = self.app_state.authenticators.get("aws")
            if aws is None:
                raise ValueError("AWS authenticator not available")
            self._events_client = aws.session.client(
                "events", config=self._client_config()
            )
        return self._events_client

    def _regional_client(self, service: str, region: Optional[str]):
        """The session's client, or one with the same credentials in another region."""
        default = self.sqs_client if service == "sqs" else self.events_client
        if region is None or region == default.meta.region_name:
            return default
        cache = self._sqs_clients if service == "sqs" else self._events_clients
        if region not in cache:
            aws = self.app_state.authenticators.get("aws")
            cache[region] = aws.session.client(
                service, region_name=region, config=self._client_config()
            )
        return cache[region]

    def _queue_client(self, queue_url: str):
        return self._regional_client("sqs", queue_region(queue_url))

    def _bus_client(self):
        return self._regional_client("events", bus_region(self.config.event_bus))

    def _client_config(self) -> Optional[Config]:
        """Events are sent inline with the run, so a slow endpoint must give up quickly."""
        if self.config.format != "cloudevents":
            return None
        return Config(
            connect_timeout=5,
            read_timeout=10,
            retries={"total_max_attempts": 2, "mode": "standard"},
        )

    def is_ready(self) -> bool:
        if not self._ready:
            _ = self.sqs_client
            self._ready = True
        return self._ready

    def execute(
        self,
        action: "TerraformAction",
        stage: "TerraformStage",
        deployment: str,
        definition: "Definition",
        working_dir: str,
        result: Union["TerraformResult", None] = None,
    ) -> None:  # pragma: no cover
        if self.config.format == "cloudevents":
            return
        queues = self._target_queues(action, stage, result)
        if not queues:
            return
        message = self._build_message(
            action, stage, deployment, definition, working_dir, result
        )
        for queue in queues:
            try:
                self._queue_client(queue).send_message(
                    QueueUrl=queue, MessageBody=message
                )
            except Exception as e:  # pragma: no cover - boto3 errors not easy in tests
                log.error(f"Failed to send SQS message to {queue}: {e}")

    def send(self, event: Dict[str, Any]) -> None:
        """Publish one CloudEvent to every queue and bus whose types match it."""
        body = json.dumps(event)
        for queue in self._event_queues(event["type"]):
            try:
                self._queue_client(queue).send_message(
                    QueueUrl=queue,
                    MessageBody=body,
                    MessageAttributes={
                        "content-type": {
                            "DataType": "String",
                            "StringValue": CLOUDEVENTS_CONTENT_TYPE,
                        }
                    },
                )
            except Exception as e:
                log.error(f"Failed to send {event['type']} event to {queue}: {e}")
        if self.config.event_bus and _matches(event["type"], self.config.types):
            self._put_event(event, body)

    def _event_queues(self, event_type: str) -> List[str]:
        if isinstance(self.config.queues, list):
            if _matches(event_type, self.config.types):
                return list(self.config.queues)
            return []
        return [
            queue
            for queue, rule in self.config.queues.items()
            if _matches(
                event_type, rule.types if rule.types is not None else self.config.types
            )
        ]

    def _put_event(self, event: Dict[str, Any], body: str) -> None:
        bus = self.config.event_bus
        try:
            response = self._bus_client().put_events(
                Entries=[
                    {
                        "Source": self.config.event_source,
                        "DetailType": event["type"],
                        "Detail": body,
                        "EventBusName": bus,
                    }
                ]
            )
        except Exception as e:
            log.error(f"Failed to put {event['type']} event on {bus}: {e}")
            return
        if response.get("FailedEntryCount"):
            entry = (response.get("Entries") or [{}])[0]
            log.error(
                f"EventBridge rejected the {event['type']} event on {bus}: "
                f"{entry.get('ErrorCode')} {entry.get('ErrorMessage')}"
            )

    def _target_queues(
        self,
        action: TerraformAction,
        stage: TerraformStage,
        result: Union["TerraformResult", None],
    ) -> List[str]:
        queues: List[str] = []
        if isinstance(self.config.queues, list):
            actions = self.config.actions or list(TerraformAction)
            stages = self.config.stages or [TerraformStage.PRE, TerraformStage.POST]
            res_filter = self.config.results
            if action in actions and stage in stages:
                if result is None:
                    if res_filter is None:
                        queues.extend(self.config.queues)
                else:
                    if res_filter is None or result.exit_code in res_filter:
                        queues.extend(self.config.queues)
            return queues

        for q, rule in self.config.queues.items():
            acts = rule.actions or self.config.actions or list(TerraformAction)
            stgs = (
                rule.stages
                or self.config.stages
                or [TerraformStage.PRE, TerraformStage.POST]
            )
            res_filter = (
                rule.results if rule.results is not None else self.config.results
            )
            if action in acts and stage in stgs:
                if result is None:
                    if res_filter is None:
                        queues.append(q)
                else:
                    if res_filter is None or result.exit_code in res_filter:
                        queues.append(q)
        return queues

    def _build_message(
        self,
        action: TerraformAction,
        stage: TerraformStage,
        deployment: str,
        definition: "Definition",
        working_dir: str,
        result: Union["TerraformResult", None],
    ) -> str:
        payload = {
            "deployment": deployment,
            "definition": definition.name,
            "action": str(action),
            "phase": str(stage),
        }
        if result is not None:
            payload.update(
                {
                    "exit_code": result.exit_code,
                    "stdout": result.stdout.decode(),
                    "stderr": result.stderr.decode(),
                }
            )
        if (
            self.config.include_plan
            and action == TerraformAction.PLAN
            and stage == TerraformStage.POST
            and definition.plan_file
            and Path(definition.plan_file).exists()
        ):
            try:
                with open(definition.plan_file) as f:
                    payload["plan"] = f.read()
            except OSError as e:  # pragma: no cover
                log.error(f"Unable to read plan file {definition.plan_file}: {e}")

        # attach handler results if available
        try:
            handlers = self.app_state.handlers
            if handlers:
                res = handlers.get_results(action=action, stage=stage)
                if res:
                    payload["handler_results"] = [r.model_dump() for r in res]
        except Exception:
            pass
        return json.dumps(payload)

    def _queue_urls(self) -> List[str]:
        if isinstance(self.config.queues, list):
            return self.config.queues
        return list(self.config.queues.keys())

    def _validate_event_bus(self) -> None:
        bus = self.config.event_bus
        try:
            self._bus_client().describe_event_bus(Name=bus)
        except ClientError as e:
            # a bus in another account can allow PutEvents but not
            # DescribeEventBus, so its policy is left to the first publish
            if bus.startswith("arn:") and _error_code(e) in DENIED_CODES:
                log.warn(
                    f"unable to check EventBridge bus {bus}, publishing anyway: {e}"
                )
                return
            raise HandlerError(f"EventBridge bus {bus} not available: {e}")
        except Exception as e:
            raise HandlerError(f"EventBridge bus {bus} not available: {e}")

    def _validate_queues(self) -> None:
        """
        Each queue is checked on its own, so it may be in any account or
        region. A queue that does not exist stops the run. A queue the worker
        may not describe is only warned about, since its owner may grant
        SendMessage alone.
        """
        problems = []
        for queue in self._queue_urls():
            try:
                self._queue_client(queue).get_queue_attributes(
                    QueueUrl=queue, AttributeNames=["QueueArn"]
                )
            except ClientError as e:
                code = _error_code(e)
                if code in MISSING_QUEUE_CODES:
                    problems.append(f"{queue} (not found)")
                elif code in DENIED_CODES:
                    log.warn(f"unable to check SQS queue {queue}, sending anyway: {e}")
                else:
                    problems.append(f"{queue} ({e})")
            except Exception as e:
                problems.append(f"{queue} ({e})")
        if problems:
            raise HandlerError(f"SQS queues not available: {', '.join(problems)}")


def queue_region(queue_url: str) -> Optional[str]:
    """
    The region an SQS queue URL names, such as us-east-1 in
    https://sqs.us-east-1.amazonaws.com/123456789012/queue.
    """
    host = queue_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    labels = host.split(".")
    if host == "queue.amazonaws.com":
        return "us-east-1"
    for at, label in enumerate(labels[:-1]):
        if label in ("sqs", "sqs-fips") and REGION.match(labels[at + 1]):
            return labels[at + 1]
    if len(labels) >= 4 and labels[1] == "queue" and REGION.match(labels[0]):
        return labels[0]  # the legacy <region>.queue.amazonaws.com form
    return None


def bus_region(bus: Optional[str]) -> Optional[str]:
    """The region of an EventBridge bus ARN; None for a bus name."""
    if not bus or not bus.startswith("arn:"):
        return None
    parts = bus.split(":")
    if len(parts) < 6:
        return None
    return parts[3] or None


def _error_code(error: ClientError) -> str:
    return error.response.get("Error", {}).get("Code", "")


def _matches(event_type: str, patterns: Optional[List[str]]) -> bool:
    return patterns is None or any(fnmatchcase(event_type, p) for p in patterns)
