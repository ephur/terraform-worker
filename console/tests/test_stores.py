from unittest import mock

import pytest

from tfworker_console import aws
from tfworker_console.ingest import EventConsumer
from tfworker_console.stores import Credentials, StoreConfig

READ = "arn:aws:iam::123456789012:role/console-read"


@pytest.fixture
def sessions(mocker):
    made = mock.Mock(spec=aws.AwsSessions)
    mocker.patch.object(aws, "_sessions", made)
    return made


class TestCredentials:
    def test_ambient_uses_the_process_sessions(self, sessions):
        store = StoreConfig(name="a", region="us-east-1", bucket="b")
        assert store.session() is sessions.session.return_value
        sessions.session.assert_called_once_with("us-east-1")

    def test_role_is_assumed_through_the_process_sessions(self, sessions):
        session = Credentials(role_arn=READ, external_id="x").session("eu-west-1")
        assert session is sessions.assume_role.return_value
        sessions.assume_role.assert_called_once_with(
            "eu-west-1",
            RoleArn=READ,
            RoleSessionName="tfworker-console",
            ExternalId="x",
        )

    def test_profile_never_uses_the_process_sessions(
        self, sessions, tmp_path, monkeypatch
    ):
        config = tmp_path / "config"
        config.write_text(
            "[profile dev]\naws_access_key_id = a\naws_secret_access_key = b\n"
        )
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        session = Credentials(profile="dev").session("us-east-1")
        assert session.profile_name == "dev"
        sessions.session.assert_not_called()
        sessions.assume_role.assert_not_called()

    def test_event_reader_uses_the_process_sessions(self, sessions):
        consumer = EventConsumer(mock.Mock(), "https://sqs.us-west-2.amazonaws.com/1/q")
        assert consumer.client() is sessions.session.return_value.client.return_value
        sessions.session.assert_called_once_with("us-west-2")
        sessions.session.return_value.client.assert_called_once_with("sqs")
