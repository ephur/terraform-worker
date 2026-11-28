"""Configuration errors are one log record and exit 1, never a traceback (#277, #289)."""

import json
from unittest import mock

import pytest
from click.testing import CliRunner
from sqlalchemy.exc import OperationalError, ProgrammingError

from tfworker_console import cli
from tfworker_console.app import create_app
from tfworker_console.auth import load_roles
from tfworker_console.db import engine_for
from tfworker_console.groups import load_groups
from tfworker_console.settings import ConfigError, load_settings
from tfworker_console.stores import load_stores


def run(*args):
    result = CliRunner().invoke(cli.main, list(args))
    # the error is logged and the command exits 1 through SystemExit; an
    # uncaught error would be left in result.exception instead
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    records = [json.loads(line) for line in result.output.strip().splitlines()]
    errors = [record for record in records if record["level"] == "ERROR"]
    assert len(errors) == 1, result.output
    assert "traceback" not in errors[0]
    return errors[0]["message"]


def test_config_error_is_a_value_error():
    # direct callers of create_app keep seeing a ValueError
    assert issubclass(ConfigError, ValueError)


@pytest.mark.parametrize(
    "env, message",
    [
        ({"AUTH": "local"}, "set TFWORKER_CONSOLE_SECRET_KEY"),
        ({"AUTH": "local", "SECRET_KEY": "k"}, "set TFWORKER_CONSOLE_DATABASE_URL"),
        ({"AUTH": "oidc", "SECRET_KEY": "k", "DATABASE_URL": "sqlite://"}, "OIDC"),
        ({"HOST": "0.0.0.0"}, "only listens on loopback"),
        ({"DEMO": "true"}, "TFWORKER_CONSOLE_DEMO needs"),
        ({"METRICS": "token"}, "METRICS=token"),
        ({"EVENTS_QUEUE_URL": "https://q"}, "EVENTS_QUEUE_URL needs"),
    ],
)
def test_serve_reports_bad_settings(monkeypatch, env, message):
    for name, value in env.items():
        monkeypatch.setenv(f"TFWORKER_CONSOLE_{name}", value)
    with mock.patch("tfworker_console.cli.uvicorn.Server") as server:
        line = run("serve")
    assert line.startswith("configuration: ")
    assert message in line
    server.assert_not_called()


@pytest.mark.parametrize("command", [["serve"], ["reconcile"], ["users", "list"]])
def test_invalid_environment_values(monkeypatch, command):
    monkeypatch.setenv("TFWORKER_CONSOLE_PORT", "abc")
    monkeypatch.setenv("TFWORKER_CONSOLE_METRICS", "sometimes")
    line = run(*command)
    assert "TFWORKER_CONSOLE_PORT: Input should be a valid integer" in line
    assert "TFWORKER_CONSOLE_METRICS: Input should be" in line


def test_load_settings():
    assert load_settings().auth == "none"


def test_missing_database_url_for_commands():
    assert run("db", "upgrade") == ("configuration: set TFWORKER_CONSOLE_DATABASE_URL")
    assert "set TFWORKER_CONSOLE_DATABASE_URL" in run("tokens", "list")


@pytest.mark.parametrize(
    "url, message",
    [
        ("nonsense", "Could not parse"),
        ("nosuchdialect://h/d", "Can't load plugin"),
    ],
)
def test_bad_database_url(monkeypatch, url, message):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", url)
    line = run("db", "upgrade")
    assert line.startswith("configuration: TFWORKER_CONSOLE_DATABASE_URL: ")
    assert message in line


def test_missing_database_driver():
    with mock.patch(
        "tfworker_console.db.create_engine",
        side_effect=ModuleNotFoundError("No module named 'pymysql'"),
    ):
        with pytest.raises(ConfigError, match="driver is not installed .*pymysql"):
            engine_for("mysql+pymysql://u:pw@h/d")


def test_unreachable_database(monkeypatch):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
    refused = OperationalError("SELECT 1", {}, Exception("connection refused"))
    with mock.patch("tfworker_console.cli.upgrade", side_effect=refused):
        assert run("db", "upgrade") == "database: connection refused"


@pytest.mark.parametrize(
    "url",
    [
        "nosuch://u:hunter2@h/d",
        "postgresql://u:hunter2@h:abc/d",
        # an unencoded @ and : put part of the password where the port goes
        "postgresql://u:p@ss:hunter2@h/d",
    ],
)
def test_database_url_password_not_shown(monkeypatch, url):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", url)
    assert "hunter2" not in run("db", "upgrade")


def test_unparsable_port(monkeypatch):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "postgresql://u:pw@h:abc/d")
    assert "cannot be parsed; check the port" in run("tokens", "list")


def test_driver_errors_are_one_line(monkeypatch):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
    refused = OperationalError(
        "SELECT 1", {}, Exception("connection failed: refused\n\tIs it running?")
    )
    with mock.patch("tfworker_console.cli.upgrade", side_effect=refused):
        assert (
            run("db", "upgrade")
            == "database: connection failed: refused; Is it running?"
        )


def test_other_database_errors(monkeypatch):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
    bad = ProgrammingError("x", {}, Exception('invalid connection option "foo"'))
    with mock.patch("tfworker_console.cli.upgrade", side_effect=bad):
        assert run("db", "upgrade") == ('database: invalid connection option "foo"')


def test_missing_tables_suggest_upgrading(monkeypatch):
    # an empty SQLite database has no tables yet
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
    assert run("users", "list") == (
        "database: no such table: users; " "run `tfworker-console db upgrade` first"
    )

    class UndefinedTable(Exception):
        pass

    missing = ProgrammingError("x", {}, UndefinedTable('relation "users" missing'))
    with mock.patch("tfworker_console.cli.upgrade", side_effect=missing):
        assert run("db", "upgrade").endswith("run `tfworker-console db upgrade` first")


FILES = [
    ("STORES_FILE", load_stores, "stores"),
    ("GROUPS_FILE", load_groups, "groups"),
    ("ROLES_FILE", load_roles, "role_mappings"),
]


@pytest.mark.parametrize("variable, loader, key", FILES)
class TestConfigFiles:
    def test_missing(self, tmp_path, variable, loader, key):
        path = tmp_path / "missing.yaml"
        with pytest.raises(ConfigError) as e:
            loader(str(path))
        assert str(e.value) == (
            f"TFWORKER_CONSOLE_{variable} ({path}): No such file or directory"
        )

    def test_not_yaml(self, tmp_path, variable, loader, key):
        path = tmp_path / "bad.yaml"
        path.write_text(f"{key}: [\n")
        with pytest.raises(ConfigError, match="not valid YAML at line 2, column 1"):
            loader(str(path))

    def test_not_a_mapping(self, tmp_path, variable, loader, key):
        path = tmp_path / "list.yaml"
        path.write_text("- a\n")
        with pytest.raises(ConfigError, match="must be a mapping"):
            loader(str(path))

    def test_invalid(self, tmp_path, variable, loader, key):
        path = tmp_path / "invalid.yaml"
        path.write_text(f"{key}: [1]\nsurprise: true\n")
        with pytest.raises(ConfigError) as e:
            loader(str(path))
        message = str(e.value)
        assert message.startswith(f"TFWORKER_CONSOLE_{variable} ({path}): ")
        assert f"{key}.0: " in message
        assert "surprise: Extra inputs are not permitted" in message

    def test_reported_by_the_cli(self, tmp_path, monkeypatch, variable, loader, key):
        monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
        monkeypatch.setenv(f"TFWORKER_CONSOLE_{variable}", str(tmp_path / "x.yaml"))
        with mock.patch("tfworker_console.cli.uvicorn.Server"):
            line = run("serve")
        assert f"TFWORKER_CONSOLE_{variable}" in line


def test_unreadable_file(tmp_path):
    # a directory cannot be read as a file
    with pytest.raises(ConfigError, match=r"STORES_FILE \(.*\): Is a directory"):
        load_stores(str(tmp_path))


def test_not_utf8(tmp_path):
    path = tmp_path / "groups.yaml"
    path.write_bytes(b"\xff\xfe\x00binary")
    with pytest.raises(ConfigError, match=r"GROUPS_FILE \(.*\): not UTF-8 text"):
        load_groups(str(path))


def test_empty_file(tmp_path):
    path = tmp_path / "empty.yaml"
    path.write_text("")
    assert load_stores(str(path)) == []


def test_roles_naming_an_unknown_group(tmp_path, monkeypatch):
    roles = tmp_path / "roles.yaml"
    roles.write_text(
        "role_mappings:\n  - {claim: ops, role: operator, groups: [Nope]}\n"
    )
    monkeypatch.setenv("TFWORKER_CONSOLE_ROLES_FILE", str(roles))
    with pytest.raises(ConfigError) as e:
        create_app()
    assert str(e.value).startswith(
        f"TFWORKER_CONSOLE_ROLES_FILE ({roles}): the mapping for 'ops': "
        "no deployment group named 'Nope'"
    )


class TestServe:
    @pytest.fixture
    def server(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_PORT", "8000")
        with mock.patch("tfworker_console.cli.uvicorn.Server") as server:
            yield server.return_value

    def test_ctrl_c_is_a_clean_stop(self, server):
        server.run.side_effect = KeyboardInterrupt
        server.started = True
        result = CliRunner().invoke(cli.main, ["serve"])
        assert result.exit_code == 0, result.output

    def test_a_server_that_never_started_fails(self, server):
        server.started = False
        result = CliRunner().invoke(cli.main, ["serve"])
        assert result.exit_code == 3


def test_reconcile_without_a_stores_file(monkeypatch):
    monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
    monkeypatch.delenv("TFWORKER_CONSOLE_STORES_FILE", raising=False)
    with mock.patch("tfworker_console.cli.Reconciler") as reconciler:
        result = CliRunner().invoke(cli.main, ["reconcile"])
    # nothing to read and nothing forgotten; a scheduled run still succeeds
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "[]"
    assert "TFWORKER_CONSOLE_STORES_FILE is not set" in result.stderr
    reconciler.assert_not_called()
