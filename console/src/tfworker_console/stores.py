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
"""

from typing import Iterator, List, Optional, Tuple

import boto3
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from tfworker.constants import DEFAULT_BACKEND_PREFIX

from .settings import load_config_file

PLACEHOLDER = "{deployment}"


class Credentials(BaseModel):
    """An assumed role, a named profile, or the ambient credentials when both are unset."""

    model_config = ConfigDict(extra="forbid")

    role_arn: Optional[str] = Field(
        None, description="Role to assume, from the ambient credentials."
    )
    external_id: Optional[str] = Field(
        None, description="External id for the assumed role; needs `role_arn`."
    )
    session_name: str = Field(
        "tfworker-console", description="Session name for the assumed role."
    )
    profile: Optional[str] = Field(
        None, description="Named AWS profile; not with `role_arn`."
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
            sts = boto3.client("sts", region_name=region)
            assumed = sts.assume_role(**params)["Credentials"]
            return boto3.Session(
                aws_access_key_id=assumed["AccessKeyId"],
                aws_secret_access_key=assumed["SecretAccessKey"],
                aws_session_token=assumed["SessionToken"],
                region_name=region,
            )
        return boto3.Session(region_name=region)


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


class StoresFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stores: List[StoreConfig] = Field(
        default_factory=list, description="The stores; names must be unique."
    )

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


def list_keys(client, bucket: str, prefix: str) -> Iterator[Tuple[str, str]]:
    """Yield (key, etag) for every object under a prefix."""
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            yield item["Key"], item["ETag"].strip('"')


def list_segments(client, bucket: str, prefix: str) -> Iterator[str]:
    """Yield the next path segment of every key under a prefix."""
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        for item in page.get("CommonPrefixes", []):
            segment = item["Prefix"][len(prefix) :].rstrip("/")
            if segment:
                yield segment
