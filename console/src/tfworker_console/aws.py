"""
The console's AWS sessions.

Every AWS call starts from one place: the ambient credentials, or with a base
role (``TFWORKER_CONSOLE_AWS_ROLE_ARN``), that role assumed from them. Stores
assume their ``role_arn`` from it, and stores without credentials and the
event queue reader use it directly.
"""

import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import boto3


class AwsSessions:
    """Makes boto3 sessions from the ambient credentials, or from a base role assumed from them."""

    # the base role is assumed again this long before its credentials expire
    REFRESH = timedelta(minutes=10)

    def __init__(
        self,
        role_arn: Optional[str] = None,
        session_name: str = "tfworker-console",
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.role_arn = role_arn
        self.session_name = session_name
        self._clock = clock
        self._lock = threading.Lock()
        self._credentials: Optional[dict] = None

    def session(self, region: Optional[str]) -> boto3.Session:
        """A session as the base role when one is set, the ambient credentials otherwise."""
        if not self.role_arn:
            return boto3.Session(region_name=region)
        with self._lock:
            if (
                self._credentials is None
                or self._credentials["Expiration"] - self._clock() <= self.REFRESH
            ):
                sts = boto3.client("sts", region_name=region)
                self._credentials = sts.assume_role(
                    RoleArn=self.role_arn, RoleSessionName=self.session_name
                )["Credentials"]
            credentials = self._credentials
        return _session(credentials, region)

    def assume_role(self, region: Optional[str], **params) -> boto3.Session:
        """A session as another role, assumed from :meth:`session`; ``params`` go to ``sts:AssumeRole``."""
        sts = (
            self.session(region).client("sts")
            if self.role_arn
            else boto3.client("sts", region_name=region)
        )
        return _session(sts.assume_role(**params)["Credentials"], region)


def _session(credentials: dict, region: Optional[str]) -> boto3.Session:
    return boto3.Session(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        region_name=region,
    )


_sessions = AwsSessions()


def configure(role_arn: Optional[str]) -> None:
    """Set the process's base role, or clear it with None."""
    global _sessions
    _sessions = AwsSessions(role_arn)


def sessions() -> AwsSessions:
    """The process's sessions, as :func:`configure` last set them."""
    return _sessions
