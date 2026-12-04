from unittest import mock

import pytest

from tfworker_console import db
from tfworker_console.db import Password, engine_from
from tfworker_console.settings import ConfigError, ConsoleSettings

MYSQL = "mysql+pymysql://console@db.example.com/console"


class DbapiError(Exception):
    pass


def dialect(*results):
    made = mock.Mock()
    made.loaded_dbapi.Error = DbapiError
    made.connect.side_effect = results
    return made


class TestPassword:
    def test_read_once(self):
        read = mock.Mock(return_value="p")
        password = Password(read)
        assert password.current() == "p"
        assert password.current() == "p"
        read.assert_called_once()

    def test_read_again_at_most_once_a_minute(self):
        now = [0.0]
        read = mock.Mock(side_effect=["old", "new"])
        password = Password(read, clock=lambda: now[0])
        password.current()
        now[0] = 59.0
        assert password.reread("old") is False
        now[0] = 60.0
        assert password.reread("old") is True
        assert password.current() == "new"
        assert read.call_count == 2

    def test_unchanged_after_reading_again(self):
        password = Password(mock.Mock(return_value="same"), clock=lambda: 60.0)
        password._read_at = -60.0
        password._value = "same"
        assert password.reread("same") is False

    def test_another_thread_already_read_a_newer_one(self):
        read = mock.Mock(side_effect=["old", "new"])
        now = [0.0]
        password = Password(read, clock=lambda: now[0])
        password.current()
        now[0] = 60.0
        assert password.reread("old") is True
        # a connect that failed with "old" at the same time retries without a read
        assert password.reread("old") is True
        assert read.call_count == 2

    def test_a_failed_read_is_throttled_too(self):
        now = [0.0]
        read = mock.Mock(side_effect=["old", ConfigError("denied"), "new"])
        password = Password(read, clock=lambda: now[0])
        password.current()
        now[0] = 60.0
        with pytest.raises(ConfigError):
            password.reread("old")
        now[0] = 119.0
        assert password.reread("old") is False
        now[0] = 120.0
        assert password.reread("old") is True
        assert read.call_count == 3


class TestEngineFrom:
    def test_without_a_secret(self, tmp_path):
        engine = engine_from(ConsoleSettings(database_url=f"sqlite:///{tmp_path}/c.db"))
        assert not engine.dialect.dispatch.do_connect

    def test_sqlite_takes_no_password(self, tmp_path):
        settings = ConsoleSettings(
            database_url=f"sqlite:///{tmp_path}/c.db",
            database_password_secret="db",
        )
        with pytest.raises(ConfigError, match="SQLite does not"):
            engine_from(settings)

    def test_password_read_from_the_secret_on_connect(self, mocker):
        read = mocker.patch.object(db.aws, "read_secret", return_value="p@ss")
        settings = ConsoleSettings(
            database_url=MYSQL,
            database_password_secret="db",
            database_password_field="password",
            secrets_region="eu-west-1",
        )
        (connect,) = engine_from(settings).dialect.dispatch.do_connect
        read.assert_not_called()
        made = dialect("connection")
        cparams = {"host": "db.example.com"}
        assert connect(made, None, [], cparams) == "connection"
        assert cparams["password"] == "p@ss"
        read.assert_called_once_with(
            "DATABASE_PASSWORD_SECRET", "db", "eu-west-1", "password"
        )


class TestConnect:
    def connect(self, password):
        return db._with_password(password)

    def test_retried_with_a_rotated_password(self):
        password = mock.Mock(spec=Password)
        password.current.side_effect = ["old", "new"]
        password.reread.return_value = True
        made = dialect(DbapiError("access denied"), "connection")
        assert self.connect(password)(made, None, ["a"], {}) == "connection"
        assert made.connect.call_args_list == [
            mock.call("a", password="old"),
            mock.call("a", password="new"),
        ]
        password.reread.assert_called_once_with("old")

    def test_a_failed_read_keeps_the_database_error(self, caplog):
        password = mock.Mock(spec=Password)
        password.current.return_value = "p"
        password.reread.side_effect = ConfigError("X (db): AccessDeniedException: no")
        error = DbapiError("access denied")
        made = dialect(error)
        with pytest.raises(DbapiError) as raised:
            self.connect(password)(made, None, [], {})
        assert raised.value is error
        (record,) = caplog.records
        assert record.getMessage() == (
            "could not read the database password again: "
            "X (db): AccessDeniedException: no"
        )

    def test_not_retried_when_just_read(self):
        password = mock.Mock(spec=Password)
        password.current.return_value = "p"
        password.reread.return_value = False
        made = dialect(DbapiError("down"))
        with pytest.raises(DbapiError):
            self.connect(password)(made, None, [], {})
        made.connect.assert_called_once()

    def test_other_errors_are_not_retried(self):
        password = mock.Mock(spec=Password)
        password.current.return_value = "p"
        made = dialect(RuntimeError("bug"))
        with pytest.raises(RuntimeError):
            self.connect(password)(made, None, [], {})
        password.reread.assert_not_called()
