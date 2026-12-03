from datetime import datetime, timedelta, timezone

import pytest
from moto import mock_aws

from tfworker_console import aws
from tfworker_console.aws import AwsSessions

BASE = "arn:aws:iam::123456789012:role/console-base"
READ = "arn:aws:iam::123456789012:role/console-read"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def moto(monkeypatch):
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        yield


def identity(session) -> str:
    return session.client("sts").get_caller_identity()["Arn"]


def credentials(expires: datetime) -> dict:
    return {
        "AccessKeyId": "a",
        "SecretAccessKey": "b",
        "SessionToken": "c",
        "Expiration": expires,
    }


class TestAwsSessions:
    def test_ambient_without_a_base_role(self, moto):
        session = AwsSessions().session("eu-west-1")
        assert identity(session).endswith(":user/moto")
        assert session.region_name == "eu-west-1"

    def test_base_role(self, moto):
        session = AwsSessions(BASE).session("us-east-1")
        assert identity(session).endswith(":assumed-role/console-base/tfworker-console")

    def test_assume_role_without_a_base_role(self, moto):
        session = AwsSessions().assume_role(
            "us-east-1", RoleArn=READ, RoleSessionName="read"
        )
        assert identity(session).endswith(":assumed-role/console-read/read")

    def test_assume_role_from_the_base_role(self, mocker):
        sessions = AwsSessions(BASE)
        base = mocker.patch.object(sessions, "session")
        sts = base.return_value.client.return_value
        sts.assume_role.return_value = {"Credentials": credentials(NOW)}
        session = sessions.assume_role("eu-west-1", RoleArn=READ, ExternalId="x")
        base.assert_called_once_with("eu-west-1")
        base.return_value.client.assert_called_once_with("sts")
        sts.assume_role.assert_called_once_with(RoleArn=READ, ExternalId="x")
        assert session.region_name == "eu-west-1"

    def test_base_role_assumed_again_only_near_expiry(self, mocker):
        now = [NOW]
        sts = mocker.patch("tfworker_console.aws.boto3.client").return_value
        sts.assume_role.side_effect = lambda **_: {
            "Credentials": credentials(now[0] + timedelta(hours=1))
        }
        sessions = AwsSessions(BASE, clock=lambda: now[0])
        sessions.session("us-east-1")
        now[0] += timedelta(minutes=49)
        sessions.session("us-east-1")
        assert sts.assume_role.call_count == 1
        now[0] += timedelta(minutes=1)
        sessions.session("us-east-1")
        assert sts.assume_role.call_count == 2
        sts.assume_role.assert_called_with(
            RoleArn=BASE, RoleSessionName="tfworker-console"
        )

    def test_configure(self):
        assert aws.sessions().role_arn is None
        aws.configure(BASE)
        assert aws.sessions().role_arn == BASE
        aws.configure(None)
        assert aws.sessions().role_arn is None
