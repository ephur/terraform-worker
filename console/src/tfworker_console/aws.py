"""
The console's AWS sessions.

Every AWS call starts from one place: the ambient credentials, or with a base
role (``TFWORKER_CONSOLE_AWS_ROLE_ARN``), that role assumed from them. Stores
assume their ``role_arn`` from it, and stores without credentials and the
event queue reader use it directly. Secrets Manager values are read with the
same sessions.
"""

import json
from typing import Optional

import boto3
import botocore.session
from botocore.credentials import (
    AssumeRoleCredentialFetcher,
    CredentialProvider,
    CredentialResolver,
    DeferredRefreshableCredentials,
)
from botocore.exceptions import BotoCoreError, ClientError

from .settings import ENV_PREFIX, ConfigError, ConsoleSettings


class AwsSessions:
    """Makes boto3 sessions from the ambient credentials, or from a base role assumed from them."""

    def __init__(
        self, role_arn: Optional[str] = None, session_name: str = "tfworker-console"
    ):
        self.role_arn = role_arn
        self.session_name = session_name
        self._credentials: Optional[DeferredRefreshableCredentials] = None
        if role_arn:
            # shared by every session; botocore assumes it again before it expires
            self._credentials = DeferredRefreshableCredentials(
                refresh_using=self._fetch, method="assume-role"
            )

    def _fetch(self) -> dict:
        source = botocore.session.Session()
        return AssumeRoleCredentialFetcher(
            client_creator=source.create_client,
            source_credentials=source.get_credentials(),
            role_arn=self.role_arn,
            extra_args={"RoleSessionName": self.session_name},
        ).fetch_credentials()

    def session(self, region: Optional[str]) -> boto3.Session:
        """A session as the base role when one is set, the ambient credentials otherwise."""
        if self._credentials is None:
            return boto3.Session(region_name=region)
        core = botocore.session.Session()
        core.register_component(
            "credential_provider", CredentialResolver([_Fixed(self._credentials)])
        )
        return boto3.Session(botocore_session=core, region_name=region)

    def assume_role(self, region: Optional[str], **params) -> boto3.Session:
        """A session as another role, assumed from :meth:`session`; ``params`` go to ``sts:AssumeRole``."""
        sts = self.session(region).client("sts")
        credentials = sts.assume_role(**params)["Credentials"]
        return boto3.Session(
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            region_name=region,
        )


class _Fixed(CredentialProvider):
    METHOD = "assume-role"

    def __init__(self, credentials):
        super().__init__()
        self._credentials = credentials

    def load(self):
        return self._credentials


_sessions = AwsSessions()


def configure(role_arn: Optional[str]) -> None:
    """Set the process's base role, or clear it with None."""
    global _sessions
    _sessions = AwsSessions(role_arn)


def sessions() -> AwsSessions:
    """The process's sessions, as :func:`configure` last set them."""
    return _sessions


def read_secret(
    variable: str, secret_id: str, region: Optional[str], key: Optional[str] = None
) -> str:
    """
    A Secrets Manager secret's string, or with ``key`` that field of a JSON
    secret. A failure is a ConfigError naming the setting, never the value.
    """
    where = f"{ENV_PREFIX}{variable} ({secret_id})"
    if secret_id.startswith("arn:"):
        # arn:partition:secretsmanager:region:account:secret:name
        parts = secret_id.split(":")
        if len(parts) < 7 or not parts[3]:
            raise ConfigError(f"{where}: not a Secrets Manager ARN")
        region = parts[3]
    try:
        client = sessions().session(region).client("secretsmanager")
        value = client.get_secret_value(SecretId=secret_id).get("SecretString")
    except ClientError as e:
        error = e.response["Error"]
        raise ConfigError(
            f"{where}: {error['Code']}: {error.get('Message', '')}"
        ) from None
    except BotoCoreError as e:
        raise ConfigError(f"{where}: {e}") from None
    if value is None:
        raise ConfigError(f"{where}: has no string value")
    if key is None:
        return value
    try:
        field = json.loads(value)[key]
    except (ValueError, TypeError, KeyError):
        raise ConfigError(f"{where}: not a JSON object with a {key!r} field") from None
    if not isinstance(field, str):
        raise ConfigError(f"{where}: {key!r} is not a string")
    return field


def with_secrets(settings: ConsoleSettings) -> ConsoleSettings:
    """The settings with values named by its ``*_secret`` settings read from Secrets Manager."""
    update = {}
    for name in ("secret_key", "oidc_client_secret"):
        secret_id = getattr(settings, f"{name}_secret")
        if secret_id:
            update[name] = read_secret(
                f"{name}_secret".upper(),
                secret_id,
                settings.secrets_region,
                getattr(settings, f"{name}_field"),
            )
    return settings.model_copy(update=update) if update else settings
