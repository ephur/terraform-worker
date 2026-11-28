from pathlib import Path
from typing import Literal, Optional, Type, TypeVar

import yaml
from pydantic import BaseModel, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_PREFIX = "TFWORKER_CONSOLE_"
Model = TypeVar("Model", bound=BaseModel)


class ConfigError(ValueError):
    """
    The console's configuration is missing or wrong. The CLI reports it as
    one line and exits 1 instead of showing a traceback.
    """


class ConsoleSettings(BaseSettings):
    """Console settings, read from `TFWORKER_CONSOLE_*` environment variables."""

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX)

    host: str = "127.0.0.1"
    port: int = 8000
    database_url: Optional[str] = None
    # a YAML file listing the backend stores to read (see tfworker_console.stores)
    stores_file: Optional[str] = None
    # a YAML file defining deployment groups (see tfworker_console.groups)
    groups_file: Optional[str] = None
    # apply pending database migrations at startup (the image turns this on)
    auto_migrate: bool = False
    # seed sample data into an empty database, so the console can be tried
    # without any stores; see tfworker_console.demo
    demo: bool = False
    # seconds between scheduled reconciles while serving; 0 turns them off
    reconcile_interval: float = 300.0
    # an SQS queue the worker's sqs handler sends CloudEvents to; when set,
    # events are applied as they arrive (see tfworker_console.ingest)
    events_queue_url: Optional[str] = None
    # a role to assume to read the queue; the ambient credentials otherwise
    events_role_arn: Optional[str] = None
    # the queue's region, when its URL does not name one
    events_region: Optional[str] = None
    # GET /metrics: off; token, on this port for a bearer token with the
    # metrics role; or port, without auth on its own listener (see
    # tfworker_console.metrics)
    metrics: Literal["off", "token", "port"] = "off"
    metrics_host: str = "0.0.0.0"
    metrics_port: int = 9090
    # label per-definition metrics by definition; turn off for very large fleets
    metrics_definition_label: bool = True
    # seconds a scrape's fleet metrics are reused, so scrapes don't load the
    # database
    metrics_cache_seconds: float = 30.0
    # a lock with no fresh worker lease is shown as stale once older than this
    lock_stale_after: float = 7200.0

    # local: passwords only; oidc: SSO plus local accounts; none: no sign-in,
    # everyone is an admin (development only, loopback addresses only)
    auth: Literal["local", "oidc", "none"] = "local"
    # signs session cookies; required unless auth is none
    secret_key: Optional[str] = None
    session_max_age: int = 8 * 3600
    # send the session cookie over HTTPS only
    secure_cookies: bool = True
    # with oidc, only break-glass accounts may sign in with a password
    sso_enforced: bool = False
    # the URL people reach the console at, for the OIDC redirect
    public_url: Optional[str] = None
    oidc_issuer: Optional[str] = None
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[str] = None
    oidc_scopes: str = "openid profile email groups"
    oidc_groups_claim: str = "groups"
    oidc_username_claim: str = "preferred_username"
    # a YAML file mapping SSO groups to roles (see tfworker_console.auth)
    roles_file: Optional[str] = None
    # let auth=none listen beyond loopback, as it must inside a container
    auth_allow_remote_none: bool = False


def _problems(error: ValidationError, name=None) -> str:
    """One line per pydantic error, each led by where it is."""
    lines = []
    for item in error.errors():
        message = item["msg"].removeprefix("Value error, ")
        where = name(item["loc"]) if name else ".".join(map(str, item["loc"]))
        lines.append(f"{where}: {message}" if where else message)
    return "; ".join(lines)


def load_settings() -> ConsoleSettings:
    """The settings from the environment, or a ConfigError naming the bad variables."""
    try:
        return ConsoleSettings()
    except ValidationError as e:
        raise ConfigError(
            _problems(e, lambda loc: ENV_PREFIX + str(loc[0]).upper() if loc else "")
        ) from None


def load_config_file(path: str, variable: str, model: Type[Model]) -> Model:
    """
    Read and validate a YAML config file named by a setting; a missing or
    unreadable file, bad YAML or invalid content is a ConfigError that names
    the setting and the file.
    """
    where = f"{ENV_PREFIX}{variable} ({path})"
    try:
        data = yaml.safe_load(Path(path).read_text())
    except OSError as e:
        raise ConfigError(f"{where}: {e.strerror or e}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{where}: not UTF-8 text") from None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        at = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(e, "problem", None) or "cannot be parsed"
        raise ConfigError(f"{where}: not valid YAML{at}: {problem}") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: must be a mapping")
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"{where}: {_problems(e)}") from None
