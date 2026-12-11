"""
Backend stores the console reads, and how it reaches them.

A store is one bucket and a prefix template, such as
``terraform/state/{deployment}``, with the credentials to read it. Stores are
listed in a YAML file:

.. code-block:: yaml

    stores:
      - name: prod
        region: us-east-1
        bucket: prod-terraform-state
        prefix: terraform/state/{deployment}
        credentials:
          role_arn: arn:aws:iam::123456789012:role/tfworker-console-read
      - name: dev
        region: us-west-2
        bucket: dev-terraform-state
        credentials:
          profile: dev

``prefix`` defaults to the worker's own ``--backend-prefix`` default,
``terraform/state/{deployment}``.

Sessions come from :mod:`.aws`, so with a base role, stores assume their
``role_arn`` from it, and stores without credentials use it.
"""

import re
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional, Tuple

import boto3
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)
from tfworker.constants import DEFAULT_BACKEND_PREFIX
from tfworker.util.duration import parse_duration

from .aws import sessions
from .settings import load_config_file

PLACEHOLDER = "{deployment}"
SIZE_UNITS = {"": 1, "B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
MAX_PLAN_JSON = 16 * 1024**2
MAX_UNPACKED_PLAN_JSON = 1024**3


def _size(value) -> int:
    match = re.fullmatch(r"\s*([0-9]+)\s*([KMG]iB|B)?\s*", str(value))
    if not match:
        raise ValueError("must be bytes or a size in B, KiB, MiB or GiB, such as 5MiB")
    size = int(match.group(1)) * SIZE_UNITS[match.group(2) or ""]
    if size <= 0:
        raise ValueError("must be larger than zero")
    return size


class Credentials(BaseModel):
    """An assumed role, a named profile, or the ambient credentials when both are unset."""

    model_config = ConfigDict(extra="forbid")

    role_arn: Optional[str] = Field(
        None,
        description="Role to assume, from the base role when one is set, "
        "the ambient credentials otherwise.",
    )
    external_id: Optional[str] = Field(
        None, description="External id for the assumed role; needs `role_arn`."
    )
    session_name: str = Field(
        "tfworker-console", description="Session name for the assumed role."
    )
    profile: Optional[str] = Field(
        None,
        description="Named AWS profile; not with `role_arn`. Never uses the base role.",
    )

    @model_validator(mode="after")
    def _one_source(self) -> "Credentials":
        if self.role_arn and self.profile:
            raise ValueError("set role_arn or profile, not both")
        if self.external_id and not self.role_arn:
            raise ValueError("external_id needs role_arn")
        return self

    @property
    def kind(self) -> str:
        if self.role_arn:
            return "role"
        if self.profile:
            return "profile"
        return "ambient"

    def session(self, region: Optional[str]) -> boto3.Session:
        """A boto3 session with these credentials."""
        if self.profile:
            return boto3.Session(profile_name=self.profile, region_name=region)
        if self.role_arn:
            params = {"RoleArn": self.role_arn, "RoleSessionName": self.session_name}
            if self.external_id:
                params["ExternalId"] = self.external_id
            return sessions().assume_role(region, **params)
        return sessions().session(region)


class FullPlans(BaseModel):
    """How the console keeps the plan JSON of deployments that show full plans."""

    model_config = ConfigDict(extra="forbid")

    max_size: int = Field(
        5 * 1024**2,
        le=MAX_PLAN_JSON,
        description="The largest gzipped plan JSON kept, at most 16MiB; bytes or a "
        "size such as `5MiB`. A larger plan shows only its summary. On MySQL, "
        "`max_allowed_packet` must be larger, and InnoDB refuses a value over a "
        "tenth of its redo log (about 10MiB by default).",
    )
    max_json_size: int = Field(
        100 * 1024**2,
        le=MAX_UNPACKED_PLAN_JSON,
        description="The largest plan JSON kept once unpacked, at most 1GiB and at "
        "least `max_size`; bytes or a size such as `100MiB`. A larger plan shows "
        "only its summary.",
    )
    fetch_limit: int = Field(
        500,
        gt=0,
        description="The most plan JSON objects read from a store on one "
        "reconcile, newest first in each deployment; the rest are read on later "
        "reconciles.",
    )
    keep: Optional[float] = Field(
        None,
        description="How long a plan's JSON is kept, from when the worker wrote "
        "it; seconds or a duration such as `400d`. Kept for good when unset.",
    )

    @field_validator("max_size", "max_json_size", mode="before")
    @classmethod
    def _sizes(cls, value):
        return _size(value)

    @model_validator(mode="after")
    def _ordered(self) -> "FullPlans":
        if self.max_json_size < self.max_size:
            raise ValueError("max_json_size must be at least max_size")
        return self

    @field_validator("keep", mode="before")
    @classmethod
    def _duration(cls, value):
        if value is None:
            return None
        seconds = parse_duration(value)
        if seconds <= 0:
            raise ValueError("keep must be longer than zero")
        return seconds


class StoreConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        pattern=r"^[A-Za-z0-9_.-]+$",
        description="The store's name in the console; letters, digits, `_`, `.` and `-`.",
    )
    region: str = Field(description="The bucket's region.")
    bucket: str = Field(description="The worker's `--backend-bucket`.")
    prefix: str = Field(
        default=DEFAULT_BACKEND_PREFIX,
        description="The worker's `--backend-prefix`, with `{deployment}` as one whole "
        "path segment. The default is the worker's own.",
    )
    credentials: Credentials = Field(
        default_factory=Credentials,
        description="How to reach the bucket; boto3's usual chain when left out.",
    )
    trigger: Optional[Dict[str, Any]] = Field(
        None,
        description="This store's apply and re-plan triggers, deep-merged over the "
        "top-level `trigger`; `~` removes an inherited key.",
    )
    full_plans: bool = Field(
        False,
        description="Keep and show full plans, output values included, for this "
        "store's deployments; a group's `full_plans` wins when set.",
    )
    _triggers: Any = PrivateAttr(default=None)
    _full_plans: FullPlans = PrivateAttr(default_factory=FullPlans)

    @field_validator("prefix")
    @classmethod
    def _template(cls, value: str) -> str:
        value = value.strip("/")
        if value.count(PLACEHOLDER) != 1:
            raise ValueError(f"must contain {PLACEHOLDER} exactly once")
        head, tail = value.split(PLACEHOLDER)
        if head and not head.endswith("/") or tail and not tail.startswith("/"):
            raise ValueError(f"{PLACEHOLDER} must be a whole path segment")
        return value

    @property
    def listing_prefix(self) -> str:
        """The part of the template before the deployment segment."""
        return self.prefix.split(PLACEHOLDER)[0]

    def render(self, deployment: str) -> str:
        return self.prefix.replace(PLACEHOLDER, deployment)

    def segment_of(self, key: str) -> Optional[str]:
        """The deployment segment of a key under this store's template, if it is one."""
        head = self.listing_prefix
        if not key.startswith(head):
            return None
        segment = key[len(head) :].split("/", 1)[0]
        if not segment or not key.startswith(self.render(segment) + "/"):
            return None
        return segment

    def session(self) -> boto3.Session:
        """A boto3 session with this store's credentials."""
        return self.credentials.session(self.region)

    @property
    def plan_json(self) -> FullPlans:
        """The top-level `full_plans` options this store was loaded with."""
        return self._full_plans

    @property
    def triggers(self):
        """The merged, validated triggers; a store loaded on its own merges with nothing."""
        if self._triggers is None:
            from .triggers import build

            self._triggers = build(None, self.trigger)
        return self._triggers


class StoresFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stores: List[StoreConfig] = Field(
        default_factory=list, description="The stores; names must be unique."
    )
    trigger: Optional[Dict[str, Any]] = Field(
        None,
        description="Apply and re-plan triggers for every store; see "
        "[Triggers](#triggers).",
    )
    full_plans: FullPlans = Field(
        default_factory=FullPlans,
        description="How plan JSON is kept for deployments that show full plans.",
    )

    @field_validator("full_plans", mode="before")
    @classmethod
    def _empty_full_plans(cls, value):
        return {} if value is None else value

    @model_validator(mode="after")
    def _triggers(self) -> "StoresFile":
        from pydantic import ValidationError

        from .settings import problems
        from .triggers import build

        for store in self.stores:
            store._full_plans = self.full_plans
            try:
                store._triggers = build(self.trigger, store.trigger)
            except ValidationError as e:
                raise ValueError(f"trigger for store {store.name}: {problems(e)}")
        return self

    @field_validator("stores")
    @classmethod
    def _unique(cls, stores: List[StoreConfig]) -> List[StoreConfig]:
        names = [store.name for store in stores]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate store names: {', '.join(duplicates)}")
        return stores


def load_stores(path: Optional[str]) -> List[StoreConfig]:
    if not path:
        return []
    return load_config_file(path, "STORES_FILE", StoresFile).stores


def list_keys(
    client, bucket: str, prefix: str
) -> Iterator[Tuple[str, str, int, datetime]]:
    """Yield (key, etag, size, last modified) for every object under a prefix."""
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            yield (
                item["Key"],
                item["ETag"].strip('"'),
                item["Size"],
                item["LastModified"],
            )


def list_segments(client, bucket: str, prefix: str) -> Iterator[str]:
    """Yield the next path segment of every key under a prefix."""
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        for item in page.get("CommonPrefixes", []):
            segment = item["Prefix"][len(prefix) :].rstrip("/")
            if segment:
                yield segment
