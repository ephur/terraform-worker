"""
The console's logging: one record per line on stderr, as JSON by default.

JSON records use the worker's field names (``timestamp``, ``level`` with the
worker's level names, ``message``, sorted keys), so the console and the
worker read the same in a log collector. Extra fields given to a record land
at the top level beside them.
"""

import json
import logging
import logging.config
import re
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Literal, Optional

import botocore.exceptions
from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import exc as sa
from tfworker.util import log as worker_log

from .settings import ENV_PREFIX, ConfigError, problems

LogFormat = Literal["json", "text"]
LogLevel = Literal["TRACE", "DEBUG", "INFO", "WARN", "WARNING", "ERROR"]

# uvicorn's TRACE sits below DEBUG, as it does in the worker
TRACE = 5
LEVELS = {"TRACE": TRACE, "WARN": logging.WARNING}

# what every LogRecord carries; anything else on a record is an extra field
_RECORD_FIELDS = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    # uvicorn's copy of the message with terminal colors
    "color_message",
}
_BACKGROUND = re.compile(r"\s*\(Background on this error at: [^)]*\)")


class Unavailable(RuntimeError):
    """Something the console needs is not there, such as a port to listen on."""


# failures of something the console reaches, not of the console itself:
# logged without a traceback, which would only bury the reason
EXPECTED = (
    sa.OperationalError,
    sa.InterfaceError,
    sa.DisconnectionError,
    sa.TimeoutError,
    botocore.exceptions.BotoCoreError,
    botocore.exceptions.ClientError,
    ConnectionError,
    TimeoutError,
    Unavailable,
)


class LogSettings(BaseSettings):
    """The logging settings, read on their own so a bad setting is still logged."""

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, extra="ignore")

    log_format: LogFormat = Field(
        "json",
        description="`json`: one JSON record per line; `text`: "
        "`<time> <level> <logger>: <message>` lines.",
    )
    log_level: LogLevel = Field(
        "INFO",
        description="Any case. Libraries (boto, httpx) log at `WARN` and up "
        "unless the level is lower.",
    )

    @field_validator("log_format", "log_level", mode="before")
    @classmethod
    def _any_case(cls, value):
        if not isinstance(value, str):
            return value
        return value.lower() if value.lower() in ("json", "text") else value.upper()


def level_name(levelno: int) -> str:
    if levelno <= TRACE:
        return "TRACE"
    if levelno <= logging.DEBUG:
        return "DEBUG"
    if levelno <= logging.INFO:
        return "INFO"
    if levelno <= logging.WARNING:
        return "WARN"
    return "ERROR"


def describe(error: BaseException) -> str:
    """
    An error as one line. A database error is the driver's own message,
    without the SQL and the link SQLAlchemy adds; its lines (one per
    connection attempt, for one) are joined.
    """
    orig = (
        getattr(error, "orig", None) if isinstance(error, sa.StatementError) else None
    )
    if orig is not None:
        text = str(orig)
    elif isinstance(error, sa.StatementError):
        # its str() adds the SQL and the bound parameters, which can be secrets
        text = str(error.args[0]) if error.args and error.args[0] else ""
    else:
        text = str(error)
    text = _BACKGROUND.sub("", text)
    lines = [line.strip() for line in text.strip().splitlines()]
    message = "; ".join(line for line in lines if line) or type(error).__name__
    if "no such table" in message or type(orig).__name__ == "UndefinedTable":
        message += "; run `tfworker-console db upgrade` first"
    return message


def expected(error: BaseException) -> bool:
    return isinstance(error, EXPECTED)


def failure(
    logger: logging.Logger,
    message: str,
    error: BaseException,
    level: int = logging.ERROR,
    **fields: Any,
) -> None:
    """
    Log a failure as one record: the reason in the message and ``error_type``,
    and a traceback only when the error is not one of the EXPECTED kinds.
    """
    logger.log(
        level,
        f"{message}: {describe(error)}",
        exc_info=None if expected(error) else error,
        extra={"error_type": type(error).__name__, **fields},
    )


def _access_fields(record: logging.LogRecord) -> Dict[str, Any]:
    """uvicorn's access record, as fields: its arguments are fixed."""
    if record.name != "uvicorn.access" or not isinstance(record.args, tuple):
        return {}
    if len(record.args) != 5:
        return {}
    client, method, path, http_version, status = record.args
    return {
        "client": client,
        "method": method,
        "path": path,
        "http_version": http_version,
        "status": status,
    }


class JsonFormatter(logging.Formatter):
    def __init__(self, use_colors: Optional[bool] = None) -> None:
        super().__init__()

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            key: value
            for key, value in vars(record).items()
            if key not in _RECORD_FIELDS and not key.startswith("_")
        }
        payload.update(_access_fields(record))
        payload.update(
            timestamp=datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            level=level_name(record.levelno),
            logger=record.name,
            message=record.getMessage(),
        )
        if record.exc_info and record.exc_info[1] is not None:
            payload.setdefault("error_type", type(record.exc_info[1]).__name__)
            payload["traceback"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, sort_keys=True, default=str)


class TextFormatter(logging.Formatter):
    def __init__(self, use_colors: Optional[bool] = None) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        levelname = record.levelname
        record.levelname = level_name(record.levelno)
        try:
            return super().format(record)
        finally:
            record.levelname = levelname

    def formatMessage(self, record: logging.LogRecord) -> str:
        # a message is one line, so text from a request can't forge another
        return super().formatMessage(record).replace("\n", "\\n")


class StderrHandler(logging.StreamHandler):
    """Writes to whatever sys.stderr is now, as click's test runner swaps it."""

    def __init__(self) -> None:
        super().__init__()

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        pass


def logging_config(log_format: LogFormat = "json", log_level: str = "INFO") -> dict:
    """
    A dictConfig for the console and uvicorn. Libraries log at WARN and up
    unless the level is lower, so their routine chatter stays out.
    """
    name = log_level.upper()
    level = LEVELS.get(name) or logging.getLevelName(name)
    formatter = {"()": JsonFormatter if log_format == "json" else TextFormatter}
    own = {"level": level, "handlers": [], "propagate": True}
    return {
        "version": 1,
        "disable_existing_loggers": False,
        # uvicorn's own config names these two, and sets use_colors on them
        # when it is given
        "formatters": {"default": formatter, "access": dict(formatter)},
        "handlers": {"stderr": {"()": StderrHandler, "formatter": "default"}},
        "root": {
            "handlers": ["stderr"],
            "level": max(level, logging.WARNING),
        },
        "loggers": {
            name: dict(own)
            for name in (
                "tfworker_console",
                "uvicorn",
                "uvicorn.error",
                "uvicorn.access",
            )
        },
    }


def load_log_settings() -> LogSettings:
    try:
        return LogSettings()
    except ValidationError as e:
        raise ConfigError(
            problems(e, lambda loc: ENV_PREFIX + str(loc[0]).upper() if loc else "")
        ) from None


_log = logging.getLogger(__name__)


def _thread_failed(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is None or isinstance(args.exc_value, SystemExit):
        return
    name = args.thread.name if args.thread is not None else "a thread"
    failure(_log, f"{name} stopped", args.exc_value)


def _uncaught(kind, error, tb) -> None:
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, error, tb)
        return
    failure(_log, "uncaught error", error)


def configure(settings: Optional[LogSettings] = None) -> dict:
    """
    Apply the logging settings, returning the config so uvicorn can reuse
    it. Warnings, errors that escape a thread or the process, and the
    worker library's own log go through it too.
    """
    logging.addLevelName(TRACE, "TRACE")
    settings = settings or LogSettings.model_construct()
    config = logging_config(settings.log_format, settings.log_level)
    logging.config.dictConfig(config)
    logging.captureWarnings(True)
    threading.excepthook = _thread_failed
    sys.excepthook = _uncaught
    worker_log.log_format = (
        worker_log.LogFormat.JSON
        if settings.log_format == "json"
        else worker_log.LogFormat.TEXT
    )
    worker_log.log_level = worker_log.LogLevel[
        level_name(
            LEVELS.get(settings.log_level) or logging.getLevelName(settings.log_level)
        )
    ]
    worker_log.log_to_stderr = True
    return config
