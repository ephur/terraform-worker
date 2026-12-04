from pathlib import Path
from typing import Literal, Optional, Type, TypeVar

import yaml
from pydantic import BaseModel, Field, ValidationError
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

    host: str = Field("127.0.0.1", description="Interface to listen on.")
    port: int = Field(8000, description="Port to listen on.")
    database_url: Optional[str] = Field(
        None,
        description="SQLAlchemy URL of the projection database, such as "
        "`mysql+pymysql://console@db/console`, "
        "`postgresql+psycopg://console@db/console` or `sqlite:////data/console.db`.",
    )
    database_password_secret: Optional[str] = Field(
        None,
        description="Secrets Manager secret (name or ARN) holding the database "
        "password, used in place of one in the URL. It is read when a connection "
        "opens, and again after a connection fails, so a rotated password is "
        "picked up without a restart.",
    )
    database_password_field: Optional[str] = Field(
        None,
        description="Field of a JSON `database_password_secret` holding the "
        "password, such as `password` for an RDS-managed secret; unset, the whole "
        "secret is the password.",
    )
    stores_file: Optional[str] = Field(
        None, description="YAML file listing the backend stores to read."
    )
    groups_file: Optional[str] = Field(
        None, description="YAML file defining deployment groups."
    )
    auto_migrate: bool = Field(
        False,
        description="Apply pending database migrations at startup. The image turns this on.",
    )
    demo: bool = Field(
        False,
        description="Seed sample data into an empty database, so the console can be "
        "tried without any stores.",
    )
    reconcile_interval: float = Field(
        300.0,
        description="Seconds between scheduled reconciles while serving; `0` turns them off.",
    )
    aws_role_arn: Optional[str] = Field(
        None,
        description="Base role, assumed from the ambient credentials. Stores assume "
        "their `role_arn` from it and use it when they set no credentials, and "
        "so does the event queue reader.",
    )
    secrets_region: Optional[str] = Field(
        None,
        description="Region of Secrets Manager secrets named without an ARN; the "
        "usual AWS region settings otherwise. An ARN's own region always wins.",
    )
    events_queue_url: Optional[str] = Field(
        None,
        description="SQS queue the worker's `sqs` handler sends CloudEvents to. "
        "When set, events are applied as they arrive.",
    )
    events_role_arn: Optional[str] = Field(
        None,
        description="Role to assume to read the queue; the base role or the ambient "
        "credentials otherwise.",
    )
    events_region: Optional[str] = Field(
        None, description="The queue's region, when its URL does not name one."
    )
    metrics: Literal["off", "token", "port"] = Field(
        "off",
        description="`GET /metrics`: `token` serves it on the console's port to a "
        "bearer token with the `metrics` role; `port` serves it without auth on its "
        "own listener.",
    )
    metrics_host: str = Field(
        "0.0.0.0", description="Where the `port` metrics listener binds."
    )
    metrics_port: int = Field(9090, description="The `port` metrics listener's port.")
    metrics_definition_label: bool = Field(
        True,
        description="Label per-definition metrics by definition; turn off for very "
        "large fleets.",
    )
    metrics_cache_seconds: float = Field(
        30.0,
        description="Seconds a computed set of fleet metrics is reused before the "
        "projection is read again.",
    )
    lock_stale_after: float = Field(
        7200.0,
        description="Seconds after which a lock with no fresh worker lease is shown as stale.",
    )

    auth: Literal["local", "oidc", "none"] = Field(
        "local",
        description="`local`: accounts in the database; `oidc`: single sign-on plus "
        "local accounts; `none`: no sign-in, everyone is an admin (development only).",
    )
    secret_key: Optional[str] = Field(
        None,
        description="Long random string that signs session cookies; required unless "
        "`auth` is `none`.",
    )
    secret_key_secret: Optional[str] = Field(
        None,
        description="Secrets Manager secret (name or ARN) holding `secret_key`, "
        "read at startup in place of it.",
    )
    secret_key_field: Optional[str] = Field(
        None,
        description="Field of a JSON `secret_key_secret` holding the key; unset, "
        "the whole secret is the key.",
    )
    session_max_age: int = Field(
        8 * 3600, description="Seconds a sign-in session lasts."
    )
    secure_cookies: bool = Field(
        True,
        description="Send the session cookie over HTTPS only; plain-HTTP testing needs `false`.",
    )
    sso_enforced: bool = Field(
        False,
        description="With `oidc`, only break-glass accounts may sign in with a password.",
    )
    public_url: Optional[str] = Field(
        None,
        description="The URL people reach the console at; required with `oidc`, "
        "which redirects to its `/auth/callback`.",
    )
    oidc_issuer: Optional[str] = Field(
        None, description="The OIDC provider's issuer URL."
    )
    oidc_client_id: Optional[str] = Field(None, description="The OIDC client id.")
    oidc_client_secret: Optional[str] = Field(
        None, description="The OIDC client secret; leave unset for a public client."
    )
    oidc_client_secret_secret: Optional[str] = Field(
        None,
        description="Secrets Manager secret (name or ARN) holding "
        "`oidc_client_secret`, read at startup in place of it.",
    )
    oidc_client_secret_field: Optional[str] = Field(
        None,
        description="Field of a JSON `oidc_client_secret_secret` holding the client "
        "secret; unset, the whole secret is the client secret.",
    )
    oidc_scopes: str = Field(
        "openid profile email groups", description="Scopes requested at sign-in."
    )
    oidc_groups_claim: str = Field(
        "groups", description="ID token claim holding the user's groups."
    )
    oidc_username_claim: str = Field(
        "preferred_username",
        description="ID token claim holding the username; falls back to `sub`.",
    )
    roles_file: Optional[str] = Field(
        None, description="YAML file mapping SSO groups to roles."
    )
    auth_allow_remote_none: bool = Field(
        False,
        description="Let `auth=none` listen beyond loopback, as it must inside a container.",
    )


def problems(error: ValidationError, name=None) -> str:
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
            problems(e, lambda loc: ENV_PREFIX + str(loc[0]).upper() if loc else "")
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
        raise ConfigError(f"{where}: {problems(e)}") from None
