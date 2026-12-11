"""JSON logging in the worker's field names, and errors that never reach output raw (#289)."""

import json
import logging
import sys
import time
from unittest import mock

import botocore.exceptions
import click
import pytest
from click.testing import CliRunner
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import (
    IntegrityError,
    OperationalError,
    ProgrammingError,
    StatementError,
)

from tfworker_console import errors, logs
from tfworker_console.app import create_app
from tfworker_console.cli import main
from tfworker_console.db import engine_for
from tfworker_console.probes import Readiness
from tfworker_console.settings import ConfigError, ConsoleSettings


def record(message="hello", level=logging.INFO, name="tfworker_console.x", **extra):
    made = logging.LogRecord(name, level, __file__, 1, message, None, None)
    made.__dict__.update(extra)
    return made


def as_json(made: logging.LogRecord) -> dict:
    return json.loads(logs.JsonFormatter().format(made))


class TestJsonFormatter:
    def test_the_workers_fields(self):
        line = logs.JsonFormatter().format(record(store="dev"))
        payload = json.loads(line)
        assert payload["message"] == "hello"
        assert payload["level"] == "INFO"
        assert payload["logger"] == "tfworker_console.x"
        assert payload["store"] == "dev"
        assert payload["timestamp"].endswith("+00:00")
        # sorted keys, one line, as the worker writes them
        assert list(payload) == sorted(payload)
        assert "\n" not in line

    @pytest.mark.parametrize(
        "level, name",
        [
            (logs.TRACE, "TRACE"),
            (logging.DEBUG, "DEBUG"),
            (logging.INFO, "INFO"),
            (logging.WARNING, "WARN"),
            (logging.ERROR, "ERROR"),
            (logging.CRITICAL, "ERROR"),
        ],
    )
    def test_level_names_are_the_workers(self, level, name):
        assert as_json(record(level=level))["level"] == name

    def test_a_traceback_is_a_field(self):
        try:
            raise KeyError("x")
        except KeyError:
            made = record(level=logging.ERROR, exc_info=sys.exc_info())
        payload = as_json(made)
        assert payload["error_type"] == "KeyError"
        assert "Traceback" in payload["traceback"]

    def test_stack_info(self):
        assert as_json(record(stack_info="Stack (most recent call last)"))["stack"]

    def test_fields_that_are_not_json(self):
        assert as_json(record(when=object()))["when"].startswith("<object")

    def test_uvicorn_access_records_carry_fields(self):
        made = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:5", "GET", "/x?y=1", "1.1", 404),
            None,
        )
        made.color_message = "colored"
        payload = as_json(made)
        assert payload["message"] == '127.0.0.1:5 - "GET /x?y=1 HTTP/1.1" 404'
        assert (payload["method"], payload["path"], payload["status"]) == (
            "GET",
            "/x?y=1",
            404,
        )
        assert payload["client"] == "127.0.0.1:5"
        assert "color_message" not in payload

    def test_other_access_records_are_left_alone(self):
        made = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, "%s", ("x",), None
        )
        assert "method" not in as_json(made)


def test_text_format():
    made = record(level=logging.WARNING)
    line = logs.TextFormatter().format(made)
    assert line.endswith(" WARN tfworker_console.x: hello")
    # other handlers still see the record's own level name
    assert made.levelname == "WARNING"


def test_a_text_message_is_one_line():
    line = logs.TextFormatter().format(record("GET /a\n2026 ERROR forged"))
    assert line.endswith("GET /a\\n2026 ERROR forged")


def test_uvicorn_may_set_colors():
    import uvicorn

    config = logs.logging_config("text")
    uvicorn.Config("x:y", log_config=config, use_colors=False)


class TestDescribe:
    def test_the_driver_message_without_sql_or_link(self):
        error = OperationalError(
            "SELECT 1",
            {},
            Exception(
                'connection to server at "h", port 5432 failed: FATAL:  password '
                'authentication failed for user "console"\n'
                'connection to server at "h", port 5432 failed: FATAL:  no pg_hba.conf '
                "entry"
            ),
        )
        assert "SELECT" not in str(logs.describe(error))
        assert logs.describe(error) == (
            'connection to server at "h", port 5432 failed: FATAL:  password '
            'authentication failed for user "console"; connection to server at "h", '
            "port 5432 failed: FATAL:  no pg_hba.conf entry"
        )

    def test_a_missing_table_says_to_migrate(self):
        error = OperationalError("SELECT 1", {}, Exception("no such table: users"))
        assert logs.describe(error).endswith("run `tfworker-console db upgrade` first")

    def test_an_error_without_a_driver_error(self):
        error = OperationalError("SELECT 1", {}, None)
        assert "Background on this error" not in logs.describe(error)

    def test_never_the_sql_or_its_parameters(self):
        error = StatementError(
            "bad param", "SELECT * FROM t WHERE token=:t", {"t": "s3cr3t"}, None
        )
        assert logs.describe(error) == "bad param"
        assert logs.describe(StatementError(None, "SELECT 1", {}, None)) == (
            "StatementError"
        )

    def test_an_empty_message_is_the_type(self):
        assert logs.describe(KeyError()) == "KeyError"

    def test_expected(self):
        assert logs.expected(OperationalError("x", {}, Exception("down")))
        assert logs.expected(botocore.exceptions.NoCredentialsError())
        assert not logs.expected(IntegrityError("x", {}, Exception("dup")))
        assert not logs.expected(KeyError("bug"))


def test_failure_keeps_the_traceback_only_for_the_consoles_own_errors(caplog):
    log = logging.getLogger("tfworker_console.test")
    logs.failure(
        log, "reading", OperationalError("x", {}, Exception("down")), store="s"
    )
    logs.failure(log, "reading", KeyError("bug"), level=logging.WARNING)
    down, bug = caplog.records
    assert down.getMessage() == "reading: down" and down.store == "s"
    assert down.error_type == "OperationalError" and not down.exc_info
    assert bug.levelname == "WARNING" and bug.exc_info


class TestSettings:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("TFWORKER_CONSOLE_LOG_FORMAT", raising=False)
        monkeypatch.delenv("TFWORKER_CONSOLE_LOG_LEVEL", raising=False)
        settings = logs.load_log_settings()
        assert (settings.log_format, settings.log_level) == ("json", "INFO")

    def test_any_case(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_LOG_FORMAT", "TEXT")
        monkeypatch.setenv("TFWORKER_CONSOLE_LOG_LEVEL", "debug")
        settings = logs.load_log_settings()
        assert (settings.log_format, settings.log_level) == ("text", "DEBUG")

    def test_bad_values(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_LOG_FORMAT", "xml")
        with pytest.raises(ConfigError, match="TFWORKER_CONSOLE_LOG_FORMAT"):
            logs.load_log_settings()

    def test_not_a_string(self):
        with pytest.raises(ValidationError):
            logs.LogSettings(log_level=None)


class TestConfigure:
    def test_levels(self):
        config = logs.logging_config("json", "DEBUG")
        assert config["loggers"]["tfworker_console"]["level"] == logging.DEBUG
        assert config["loggers"]["uvicorn.access"]["level"] == logging.DEBUG
        # libraries stay at WARN and up
        assert config["root"]["level"] == logging.WARNING
        assert logs.logging_config("json", "WARN")["root"]["level"] == logging.WARNING
        assert logs.logging_config("json", "ERROR")["root"]["level"] == logging.ERROR
        assert logs.logging_config("json", "TRACE")["loggers"]["uvicorn"]["level"] == 5

    def test_formats(self):
        def formatter(log_format):
            return logs.logging_config(log_format)["formatters"]["default"]["()"]

        assert formatter("json") is logs.JsonFormatter
        assert formatter("text") is logs.TextFormatter

    def test_loggers_made_before_are_kept(self, capsys):
        early = logging.getLogger("tfworker_console.early")
        logs.configure(logs.LogSettings(log_format="json", log_level="INFO"))
        early.warning("still here")
        assert json.loads(capsys.readouterr().err)["message"] == "still here"

    def test_warnings_are_records(self, capsys):
        import warnings

        logs.configure()
        warnings.warn("old", UserWarning, stacklevel=1)
        payload = json.loads(capsys.readouterr().err)
        assert payload["logger"] == "py.warnings" and "old" in payload["message"]

    def test_a_thread_that_dies_is_one_record(self, capsys):
        import threading

        logs.configure()

        def boom():
            raise OperationalError("SELECT 1", {}, Exception("down"))

        thread = threading.Thread(target=boom, name="tfworker-console-x")
        thread.start()
        thread.join()
        payload = json.loads(capsys.readouterr().err)
        assert payload["message"] == "tfworker-console-x stopped: down"
        assert "traceback" not in payload

    def test_a_thread_exiting_is_quiet(self, capsys):
        import threading

        logs.configure()
        threading.excepthook(
            threading.ExceptHookArgs((SystemExit, SystemExit(), None, None))
        )
        threading.excepthook(
            threading.ExceptHookArgs((KeyError, KeyError("k"), None, None))
        )
        payload = json.loads(capsys.readouterr().err)
        assert payload["message"] == "a thread stopped: 'k'"

    def test_an_uncaught_error_is_one_record(self, capsys):
        logs.configure()
        sys.excepthook(KeyError, KeyError("k"), None)
        assert json.loads(capsys.readouterr().err)["message"] == "uncaught error: 'k'"
        with mock.patch.object(sys, "__excepthook__") as default:
            sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
        default.assert_called_once()

    @pytest.mark.parametrize(
        "log_format, level, worker_format, worker_level",
        [("json", "INFO", "JSON", "INFO"), ("text", "WARNING", "TEXT", "WARN")],
    )
    def test_the_worker_library_logs_the_same_way(
        self, log_format, level, worker_format, worker_level
    ):
        from tfworker.util import log as worker_log

        logs.configure(logs.LogSettings(log_format=log_format, log_level=level))
        assert worker_log.log_format == worker_log.LogFormat[worker_format]
        assert worker_log.log_level == worker_log.LogLevel[worker_level]
        assert worker_log.log_to_stderr

    def test_writes_to_the_current_stderr(self, capsys):
        logs.configure()
        handler = logging.getLogger().handlers[-1]
        handler.stream = None  # ignored
        logging.getLogger("tfworker_console.x").info("now")
        assert "now" in capsys.readouterr().err


class TestCli:
    def test_a_bad_log_setting_is_logged(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_LOG_LEVEL", "loud")
        result = CliRunner().invoke(main, ["users", "list"])
        assert result.exit_code == 1
        (line,) = result.output.strip().splitlines()
        assert "TFWORKER_CONSOLE_LOG_LEVEL" in json.loads(line)["message"]

    def test_text_logs(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_LOG_FORMAT", "text")
        result = CliRunner().invoke(main, ["db", "upgrade"])
        assert result.exit_code == 1
        assert "ERROR tfworker_console.cli: configuration: set " in result.output

    def test_an_unexpected_error_is_logged_once(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
        with mock.patch("tfworker_console.cli.upgrade", side_effect=KeyError("bug")):
            result = CliRunner().invoke(main, ["db", "upgrade"])
        assert result.exit_code == 1
        (line,) = result.output.strip().splitlines()
        payload = json.loads(line)
        assert payload["message"] == "db failed: 'bug'"
        assert "KeyError" in payload["traceback"]

    def test_reconcile_without_stores_warns_on_the_log(self, monkeypatch):
        monkeypatch.delenv("TFWORKER_CONSOLE_STORES_FILE", raising=False)
        result = CliRunner().invoke(main, ["reconcile"])
        assert result.exit_code == 0
        assert result.stdout == ""
        assert "nothing to reconcile" in json.loads(result.stderr)["message"]

    def test_db_upgrade_logs_its_result(self, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "TFWORKER_CONSOLE_DATABASE_URL", f"sqlite:///{tmp_path}/new.db"
        )
        result = CliRunner().invoke(main, ["db", "upgrade"])
        assert result.exit_code == 0, result.output
        assert result.stdout == ""
        records = [json.loads(line) for line in result.stderr.splitlines()]
        assert records[-1]["message"] == "the database is up to date"

    def test_a_usage_error_is_one_record(self):
        result = CliRunner().invoke(main, ["reconcile", "--nope"])
        assert result.exit_code == 2
        (line,) = result.output.strip().splitlines()
        payload = json.loads(line)
        assert payload["level"] == "ERROR"
        assert payload["message"].startswith("usage: No such option")

    def test_an_unknown_command_is_one_record(self):
        result = CliRunner().invoke(main, ["nope"])
        assert result.exit_code == 2
        (line,) = result.output.strip().splitlines()
        assert "No such command" in json.loads(line)["message"]

    def test_a_top_level_usage_error_is_one_record(self):
        result = CliRunner().invoke(main, ["--nope", "reconcile"])
        assert result.exit_code == 2
        (line,) = result.output.strip().splitlines()
        assert json.loads(line)["message"].startswith("usage: No such option")

    @pytest.mark.parametrize("args", [[], ["db"]])
    def test_a_group_without_a_command_shows_its_help(self, args):
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 2
        assert "Usage:" in result.output

    def test_a_click_error_stays_clicks(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_DATABASE_URL", "sqlite://")
        with mock.patch(
            "tfworker_console.cli.upgrade", side_effect=click.ClickException("nope")
        ):
            result = CliRunner().invoke(main, ["db", "upgrade"])
        assert result.exit_code == 1
        assert "Error: nope" in result.output

    def test_a_usage_error_stays_clicks_with_text_logs(self, monkeypatch):
        monkeypatch.setenv("TFWORKER_CONSOLE_LOG_FORMAT", "text")
        result = CliRunner().invoke(main, ["reconcile", "--nope"])
        assert result.exit_code == 2
        assert "Usage:" in result.output

    def test_serve_hands_uvicorn_the_logging(self):
        with mock.patch("tfworker_console.cli.uvicorn.Server") as server:
            result = CliRunner().invoke(main, ["serve"])
        assert result.exit_code == 0, result.output
        config = server.call_args.args[0]
        assert config.log_config["formatters"]["default"]["()"] is logs.JsonFormatter


def failing_app(**settings):
    app = create_app(ConsoleSettings(reconcile_interval=0, **settings))
    router = APIRouter()

    @router.get("/boom")
    def boom():
        raise KeyError("bug")

    @router.get("/api/v1/boom")
    def api_boom():
        raise KeyError("bug")

    @router.get("/down")
    def down():
        raise OperationalError(
            "SELECT 1", {}, Exception("password authentication failed")
        )

    @router.get("/api/v1/down")
    def api_down():
        raise OperationalError(
            "SELECT 1", {}, Exception("password authentication failed")
        )

    @router.get("/bad-sql")
    def bad_sql():
        raise ProgrammingError("SELECT x", {}, Exception("no column x"))

    @router.get("/late")
    def late():
        def body():
            yield b"partial"
            raise KeyError("late")

        from fastapi.responses import StreamingResponse

        return StreamingResponse(body())

    app.include_router(router)
    return app


class TestRequests:
    @pytest.fixture
    def client(self):
        return TestClient(failing_app())

    def test_an_unreachable_database_is_a_503(self, client, caplog):
        response = client.get("/down")
        assert response.status_code == 503
        assert response.text == errors.DATABASE_UNAVAILABLE
        (logged,) = [r for r in caplog.records if r.name == "tfworker_console.errors"]
        assert logged.getMessage() == (
            "database error on GET /down: password authentication failed"
        )
        assert (logged.method, logged.path) == ("GET", "/down")
        assert not logged.exc_info

    def test_the_api_answers_json(self, client):
        response = client.get("/api/v1/down")
        assert response.status_code == 503
        assert response.json() == {"detail": errors.DATABASE_UNAVAILABLE}
        assert client.get("/api/v1/boom").json() == {"detail": errors.INTERNAL_ERROR}

    def test_other_database_errors_are_500_with_a_traceback(self, client, caplog):
        assert client.get("/bad-sql").status_code == 500
        (logged,) = [r for r in caplog.records if r.name == "tfworker_console.errors"]
        assert logged.exc_info

    def test_an_unhandled_error_is_logged_once(self, client, caplog):
        response = client.get("/boom")
        assert response.status_code == 500
        assert response.text == errors.INTERNAL_ERROR
        # still answered through the middleware outside it
        assert "Content-Security-Policy" in response.headers
        (logged,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert logged.getMessage() == "unhandled error on GET /boom: 'bug'"
        assert logged.exc_info

    def test_an_error_after_the_answer_started(self, client, caplog):
        response = client.get("/late")
        assert response.status_code == 200
        assert "unhandled error on GET /late" in caplog.text


class Worker:
    def __init__(self, fail_start=False, fail_stop=False):
        self.fail_start, self.fail_stop = fail_start, fail_stop
        self.started = self.stopped = False

    def start(self):
        if self.fail_start:
            raise logs.Unavailable("unable to serve metrics on 127.0.0.1:9090: in use")
        self.started = True

    def stop(self):
        self.stopped = True
        if self.fail_stop:
            raise RuntimeError("stuck")


async def run_lifespan(guard, messages):
    sent = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    await guard({"type": "lifespan"}, receive, send)
    return [message["type"] for message in sent]


class TestLifespan:
    def test_workers_start_and_stop(self):
        import asyncio

        workers = [Worker(), Worker(fail_stop=True)]
        guard = errors.Guard(None, lambda: workers)
        sent = asyncio.run(
            run_lifespan(
                guard, [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
            )
        )
        assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
        assert all(worker.started and worker.stopped for worker in workers)

    def test_a_worker_that_fails_to_start(self, caplog):
        import asyncio

        first, broken = Worker(), Worker(fail_start=True)
        guard = errors.Guard(None, lambda: [first, broken])
        sent = asyncio.run(run_lifespan(guard, [{"type": "lifespan.startup"}]))
        assert sent == ["lifespan.startup.failed"]
        assert first.stopped
        (logged,) = caplog.records
        assert logged.getMessage() == (
            "unable to start the console: unable to serve metrics on "
            "127.0.0.1:9090: in use"
        )
        assert not logged.exc_info

    def test_other_scopes_pass_through(self):
        import asyncio

        seen = []

        async def app(scope, receive, send):
            seen.append(scope["type"])

        asyncio.run(errors.Guard(app, list)({"type": "websocket"}, None, None))
        assert seen == ["websocket"]

    def test_the_app_starts_its_workers(self):
        with mock.patch("tfworker_console.app.MetricsListener") as listener:
            app = create_app(ConsoleSettings(metrics="port", reconcile_interval=0))
            with TestClient(app):
                listener.return_value.start.assert_called_once_with()
            listener.return_value.stop.assert_called_once_with()


class TestReadiness:
    @pytest.fixture
    def engine(self, tmp_path):
        return engine_for(f"sqlite:///{tmp_path}/ready.db")

    def readiness(self, engine):
        return Readiness(engine, cache_seconds=0)

    def test_changes_are_logged_once(self, engine, caplog, monkeypatch):
        caplog.set_level(logging.INFO, logger="tfworker_console")
        readiness = self.readiness(engine)
        down = OperationalError(
            "SELECT 1", {}, Exception("password authentication failed")
        )
        monkeypatch.setattr(readiness, "_revision", mock.Mock(side_effect=down))
        readiness.check()
        readiness.check()
        monkeypatch.setattr(readiness, "_revision", lambda: readiness.head)
        # a check that just finished may still be shared for a moment
        for _ in range(100):
            if readiness.check()[0]:
                break
            time.sleep(0.01)
        not_ready, ready = [r for r in caplog.records if r.name.endswith("probes")]
        assert not_ready.getMessage() == (
            "the console is not ready: database unreachable (OperationalError): "
            "password authentication failed"
        )
        assert not_ready.checks == {"database": "unreachable (OperationalError)"}
        assert ready.getMessage() == "the console is ready"

    def test_a_new_reason_is_logged(self, engine, caplog, monkeypatch):
        readiness = self.readiness(engine)
        down = OperationalError("SELECT 1", {}, Exception("refused"))
        monkeypatch.setattr(readiness, "_revision", mock.Mock(side_effect=down))
        readiness.check()
        monkeypatch.setattr(readiness, "_revision", lambda: None)
        for _ in range(100):
            if readiness.check()[1].get("schema"):
                break
            time.sleep(0.01)
        assert [r.getMessage() for r in caplog.records] == [
            "the console is not ready: database unreachable (OperationalError): refused",
            "the console is not ready: schema not migrated",
        ]

    def test_a_schema_behind(self, engine, caplog, monkeypatch):
        readiness = self.readiness(engine)
        monkeypatch.setattr(readiness, "_revision", lambda: None)
        readiness.check()
        assert caplog.records[0].getMessage() == (
            "the console is not ready: schema not migrated"
        )
