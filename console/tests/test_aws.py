import json
from datetime import datetime, timedelta, timezone
from unittest import mock

import boto3
import pytest
from botocore.exceptions import NoRegionError
from moto import mock_aws

from tfworker_console import aws
from tfworker_console.aws import AwsSessions
from tfworker_console.settings import ConfigError, ConsoleSettings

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
        assert session.region_name == "us-east-1"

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

    def test_sessions_share_credentials_that_refresh(self, mocker):
        def fetched(minutes):
            expiry = datetime.now(timezone.utc) + timedelta(minutes=minutes)
            return {
                "access_key": f"a{minutes}",
                "secret_key": "b",
                "token": "c",
                "expiry_time": expiry.isoformat(),
            }

        fetch = mocker.patch.object(
            AwsSessions, "_fetch", side_effect=[fetched(12), fetched(60)]
        )
        sessions = AwsSessions(BASE)
        first = sessions.session("us-east-1").get_credentials()
        assert sessions.session("eu-west-1").get_credentials() is first
        fetch.assert_not_called()
        assert first.get_frozen_credentials().access_key == "a12"
        # inside botocore's advisory window, so the next read assumes it again
        assert first.get_frozen_credentials().access_key == "a60"
        assert first.get_frozen_credentials().access_key == "a60"
        assert fetch.call_count == 2

    def test_configure(self):
        assert aws.sessions().role_arn is None
        aws.configure(BASE)
        assert aws.sessions().role_arn == BASE
        aws.configure(None)
        assert aws.sessions().role_arn is None


ARN = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:console-db-AbCdEf"


@pytest.fixture
def secrets(moto):
    client = boto3.client("secretsmanager", region_name="us-east-1")
    client.create_secret(Name="plain", SecretString="s3cret")
    client.create_secret(
        Name="rds", SecretString=json.dumps({"username": "u", "password": "p"})
    )
    client.create_secret(Name="binary", SecretBinary=b"x")
    return client


class TestReadSecret:
    def test_plain(self, secrets):
        assert aws.read_secret("X", "plain", "us-east-1") == "s3cret"

    def test_json_field(self, secrets):
        assert aws.read_secret("X", "rds", "us-east-1", "password") == "p"

    @pytest.mark.parametrize(
        "secret_id, key, message",
        [
            ("plain", "password", "not a JSON object with a 'password' field"),
            ("rds", "missing", "not a JSON object with a 'missing' field"),
            ("binary", None, "has no string value"),
            ("gone", None, "ResourceNotFoundException: "),
        ],
    )
    def test_problems_name_the_setting_not_the_value(
        self, secrets, secret_id, key, message
    ):
        with pytest.raises(ConfigError) as e:
            aws.read_secret("DATABASE_PASSWORD_SECRET", secret_id, "us-east-1", key)
        assert str(e.value).startswith(
            f"TFWORKER_CONSOLE_DATABASE_PASSWORD_SECRET ({secret_id}): {message}"
        )
        assert "s3cret" not in str(e.value)

    def test_field_must_be_a_string(self, secrets):
        secrets.create_secret(Name="number", SecretString=json.dumps({"password": 1}))
        with pytest.raises(ConfigError, match="'password' is not a string"):
            aws.read_secret("X", "number", "us-east-1", "password")

    def test_region_from_the_arn(self, mocker):
        made = mocker.patch.object(aws, "_sessions", mock.Mock(spec=AwsSessions))
        client = made.session.return_value.client.return_value
        client.get_secret_value.return_value = {"SecretString": "v"}
        assert aws.read_secret("X", ARN, None) == "v"
        made.session.assert_called_once_with("eu-west-1")
        made.session.return_value.client.assert_called_once_with("secretsmanager")
        client.get_secret_value.assert_called_once_with(SecretId=ARN)
        aws.read_secret("X", ARN, "us-west-2")
        made.session.assert_called_with("eu-west-1")
        aws.read_secret("X", "named", "us-west-2")
        made.session.assert_called_with("us-west-2")

    @pytest.mark.parametrize(
        "secret_id", ["arn:aws:secretsmanager", "arn:aws:secretsmanager::1:secret:x"]
    )
    def test_malformed_arn(self, secret_id):
        with pytest.raises(ConfigError, match="not a Secrets Manager ARN"):
            aws.read_secret("X", secret_id, None)

    def test_botocore_errors(self, mocker):
        made = mocker.patch.object(aws, "_sessions", mock.Mock(spec=AwsSessions))
        made.session.return_value.client.side_effect = NoRegionError()
        with pytest.raises(
            ConfigError, match=r"^TFWORKER_CONSOLE_X \(plain\): You must"
        ):
            aws.read_secret("X", "plain", None)


class TestWithSecrets:
    def test_reads_the_named_secrets(self, mocker):
        read = mocker.patch.object(aws, "read_secret", side_effect=["key", "client"])
        settings = ConsoleSettings(
            secret_key="ignored",
            secret_key_secret="session",
            oidc_client_secret_secret="okta",
            oidc_client_secret_field="client_secret",
            secrets_region="us-west-2",
        )
        resolved = aws.with_secrets(settings)
        assert (resolved.secret_key, resolved.oidc_client_secret) == ("key", "client")
        assert read.call_args_list == [
            mock.call("SECRET_KEY_SECRET", "session", "us-west-2", None),
            mock.call(
                "OIDC_CLIENT_SECRET_SECRET", "okta", "us-west-2", "client_secret"
            ),
        ]
        assert settings.secret_key == "ignored"

    def test_nothing_named(self, mocker):
        read = mocker.patch.object(aws, "read_secret")
        settings = ConsoleSettings()
        assert aws.with_secrets(settings) is settings
        read.assert_not_called()
