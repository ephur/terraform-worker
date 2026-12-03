"""
The console's AWS sessions.

Every AWS call starts from one place: the ambient credentials, or with a base
role (``TFWORKER_CONSOLE_AWS_ROLE_ARN``), that role assumed from them. Stores
assume their ``role_arn`` from it, and stores without credentials and the
event queue reader use it directly.
"""

from typing import Optional

import boto3
import botocore.session
from botocore.credentials import (
    AssumeRoleCredentialFetcher,
    CredentialProvider,
    CredentialResolver,
    DeferredRefreshableCredentials,
)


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
