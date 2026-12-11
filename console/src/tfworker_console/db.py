"""
The console's projection of what the worker writes beside each run's state.

Every projected row can be rebuilt from the stores, so the projection can be
dropped at any time. A state's identity is store + deployment + definition,
where the deployment is the prefix segment its state lives under.
"""

import logging
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    create_engine,
    event,
    inspect,
    select,
    tuple_,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from . import aws
from .settings import ConfigError, ConsoleSettings
from .sqltypes import Blob, KeyString, Timestamp

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: Timestamp(), dict: JSON}


class Store(Base):
    __tablename__ = "stores"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    region: Mapped[str] = mapped_column(String(64))
    bucket: Mapped[str] = mapped_column(String(255))
    prefix: Mapped[str] = mapped_column(String(1024))
    credentials: Mapped[str] = mapped_column(String(16))
    reconciled_at: Mapped[Optional[datetime]]
    # when the last reconcile that finished began listing the store
    reconcile_started_at: Mapped[Optional[datetime]]
    last_error: Mapped[Optional[str]] = mapped_column(String(2048))


class Deployment(Base):
    __tablename__ = "deployments"

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    # the prefix segment, which stays stable whatever the records call it
    name: Mapped[str] = mapped_column(String(255), primary_key=True)
    prefix: Mapped[str] = mapped_column(String(1024))
    # the name the newest run record gives, when it differs from the prefix segment
    record_name: Mapped[Optional[str]] = mapped_column(String(255))
    # "record" when run records name the deployment differently, else "template"
    discovered_from: Mapped[str] = mapped_column(String(16))
    # the deployment group it is in, kept current from the groups file
    group_name: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    first_seen: Mapped[datetime]
    last_seen: Mapped[datetime]


class Definition(Base):
    __tablename__ = "definitions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["store", "deployment"],
            ["deployments.store", "deployments.name"],
            ondelete="CASCADE",
        ),
    )

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), primary_key=True)
    state_key: Mapped[Optional[str]] = mapped_column(String(1024))
    last_seen: Mapped[datetime]


class Run(Base):
    __tablename__ = "runs"

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    record_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(255), index=True)
    deployment: Mapped[str] = mapped_column(String(255), index=True)
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(index=True)
    finished_at: Mapped[Optional[datetime]]
    body: Mapped[dict]


class RunDefinition(Base):
    """One definition's part of a run record, so views can filter in SQL."""

    __tablename__ = "run_definitions"
    __table_args__ = (
        Index(
            "ix_run_definitions_lookup",
            "store",
            "definition",
            "deployment",
            "started_at",
        ),
    )

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    record_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    definition: Mapped[str] = mapped_column(String(255), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(index=True)
    # the DefinitionResult's phases, module_sources and tags
    phases: Mapped[dict]
    module_sources: Mapped[Optional[list]] = mapped_column(JSON)
    tags: Mapped[Optional[list]] = mapped_column(JSON)
    local_modules: Mapped[bool]


class Status(Base):
    __tablename__ = "statuses"

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255), primary_key=True)
    definition: Mapped[str] = mapped_column(String(255), primary_key=True)
    updated_at: Mapped[datetime]
    body: Mapped[dict]


class Plan(Base):
    __tablename__ = "plans"
    __table_args__ = (
        Index("ix_plans_lookup", "store", "deployment", "definition", "created_at"),
    )

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255), index=True)
    definition: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime]
    body: Mapped[dict]
    # copied from the manifest so lists filter and count without reading body
    run_id: Mapped[Optional[str]] = mapped_column(String(255), index=True)
    storage: Mapped[Optional[str]] = mapped_column(String(16))
    destroy: Mapped[bool] = mapped_column(default=False)
    expires_at: Mapped[Optional[datetime]]
    base_serial: Mapped[Optional[int]] = mapped_column(BigInteger)
    add_count: Mapped[int] = mapped_column(default=0)
    change_count: Mapped[int] = mapped_column(default=0)
    destroy_count: Mapped[int] = mapped_column(default=0)
    import_count: Mapped[int] = mapped_column(default=0)
    resource_count: Mapped[int] = mapped_column(default=0)


class PlanResource(Base):
    """
    One resource a pending plan changes, so plans can be found by address.
    Only pending plans keep rows; the manifest's body holds the full list.
    """

    __tablename__ = "plan_resources"

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255))
    address: Mapped[str] = mapped_column(String(1024))
    # replace, delete, update, create or import
    action: Mapped[str] = mapped_column(String(16))


class Lock(Base):
    """A state lock seen held on the last reconcile, with its holder's lease if any."""

    __tablename__ = "locks"

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255), primary_key=True)
    definition: Mapped[str] = mapped_column(String(255), primary_key=True)
    lock_id: Mapped[str] = mapped_column(String(255))
    who: Mapped[str] = mapped_column(String(1024))
    operation: Mapped[str] = mapped_column(String(64))
    created: Mapped[datetime]
    lease: Mapped[Optional[dict]]
    observed_at: Mapped[datetime]


class SeenObject(Base):
    """The ETag of every object last projected, so unchanged objects are skipped."""

    __tablename__ = "seen_objects"

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    key: Mapped[str] = mapped_column(KeyString(1024), primary_key=True)
    etag: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    deployment: Mapped[str] = mapped_column(String(255))
    # the projected row's id within its kind (record id, plan id or definition)
    ref: Mapped[str] = mapped_column(String(255))


class PlanJson(Base):
    """
    A saved plan's redacted JSON plan, read once from the worker's copy.

    Not part of the projection: a rebuild keeps it, so a plan stays readable
    after the worker's copy is gone.
    """

    __tablename__ = "plan_json"
    __table_args__ = (
        Index("ix_plan_json_lookup", "store", "deployment", "definition"),
    )

    store: Mapped[str] = mapped_column(String(128), primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deployment: Mapped[str] = mapped_column(String(255))
    definition: Mapped[str] = mapped_column(String(255))
    # when the worker wrote its copy
    written_at: Mapped[datetime] = mapped_column(index=True)
    # bytes of the gzipped object, and unpacked when read
    size: Mapped[int] = mapped_column(BigInteger)
    unpacked: Mapped[Optional[int]] = mapped_column(BigInteger)
    # gzipped, as the worker wrote it; None when over a full_plans limit
    body: Mapped[Optional[bytes]] = mapped_column(Blob(), deferred=True)


class User(Base):
    """
    A person who signs in. Local users have a password; SSO users are
    recorded at sign-in so actions can be attributed to them.
    """

    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(255), primary_key=True)
    # "local" or "oidc"
    source: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[Optional[str]] = mapped_column(String(255))
    totp_secret: Mapped[Optional[str]] = mapped_column(String(64))
    # may sign in with a password even while SSO is enforced
    break_glass: Mapped[bool] = mapped_column(default=False)
    disabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime]
    last_login: Mapped[Optional[datetime]]
    # SSO users: "<issuer>#<sub>", the identity the row belongs to
    subject: Mapped[Optional[str]] = mapped_column(KeyString(1024), unique=True)
    # sessions carry this; bumping it signs the account out everywhere
    session_version: Mapped[int] = mapped_column(default=0)
    failed_logins: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[Optional[datetime]]
    # the newest one-time code step accepted, so a code works only once
    totp_last_step: Mapped[Optional[int]] = mapped_column(BigInteger)


class UserGrant(Base):
    """A role a local user holds, on every group or only on some."""

    __tablename__ = "user_grants"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(
        String(255), ForeignKey("users.username", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    # None means every group
    groups: Mapped[Optional[list]] = mapped_column(JSON)


class ApiToken(Base):
    """A bearer token for an integration, stored only as its SHA-256."""

    __tablename__ = "api_tokens"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(16))
    groups: Mapped[Optional[list]] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime]
    expires_at: Mapped[Optional[datetime]]
    last_used: Mapped[Optional[datetime]]


class AuditEntry(Base):
    """
    One admin action, or an attempt at one, and what came of it.

    Not part of the projection: a rebuild keeps it, since nothing in the
    stores could bring it back.
    """

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_target", "action", "store", "target"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(index=True)
    actor: Mapped[str] = mapped_column(String(255))
    # "user", "token" or "dev"
    actor_kind: Mapped[str] = mapped_column(String(16))
    # plan.recheck, plan.expire, plan.discard or lock.force_unlock
    action: Mapped[str] = mapped_column(String(32))
    store: Mapped[str] = mapped_column(String(128))
    deployment: Mapped[str] = mapped_column(String(255))
    definition: Mapped[str] = mapped_column(String(255))
    # the group the deployment was in at the time, which scopes who sees it
    group_name: Mapped[str] = mapped_column(String(64), index=True)
    # the plan id or lock id acted on
    target: Mapped[str] = mapped_column(String(255))
    # started while the action runs, then done, unchanged, refused, forbidden
    # or failed; an entry left started means the console stopped mid-action
    outcome: Mapped[str] = mapped_column(String(16))
    reason: Mapped[Optional[str]] = mapped_column(String(2048))
    detail: Mapped[Optional[str]] = mapped_column(String(2048))


# tables a rebuild empties; users, tokens, the audit log and kept plan JSON
# are not part of the projection
PROJECTION = (
    "stores",
    "deployments",
    "definitions",
    "runs",
    "run_definitions",
    "statuses",
    "plans",
    "plan_resources",
    "locks",
    "seen_objects",
)


def by_key(session: Session, model, keys) -> list:
    """
    The rows of `model` with these primary keys, in the order given. Each
    key is a sequence of the primary key's columns, a one-tuple for a
    single-column key.

    Queries that sort select only keys and load rows with this: MySQL's
    filesort holds every selected column, JSON included, and fails with "Out
    of sort memory" on any row larger than its sort buffer.
    """
    mapper = inspect(model)
    keys = [tuple(key) for key in keys]
    if not keys:
        return []
    if any(len(key) != len(mapper.primary_key) for key in keys):
        raise ValueError(f"{model.__name__} keys have {len(mapper.primary_key)} parts")
    found = {
        tuple(mapper.primary_key_from_instance(row)): row
        for row in session.scalars(
            select(model).where(tuple_(*mapper.primary_key).in_(keys))
        )
    }
    return [found[key] for key in keys if key in found]


class Password:
    """The database password, read when a connection opens and again after one fails."""

    # a failing database is not a reason to read the secret more often than this
    REREAD_SECONDS = 60.0

    def __init__(
        self, read: Callable[[], str], clock: Callable[[], float] = time.monotonic
    ):
        self._read = read
        self._clock = clock
        self._lock = threading.Lock()
        self._value: Optional[str] = None
        self._read_at = 0.0

    def current(self) -> str:
        with self._lock:
            if self._value is None:
                self._fetch()
            return self._value

    def reread(self, used: str) -> bool:
        """After ``used`` failed: True when there is a different password to retry with."""
        with self._lock:
            if (
                self._value == used
                and self._clock() - self._read_at >= self.REREAD_SECONDS
            ):
                self._fetch()
            return self._value != used

    def _fetch(self) -> None:
        # the attempt counts even when the read fails, so failures stay throttled
        self._read_at = self._clock()
        self._value = self._read()


def engine_from(settings: ConsoleSettings) -> Engine:
    """The engine for the settings' database, with its password from Secrets Manager when one is named."""
    if not settings.database_password_secret:
        return engine_for(settings.database_url)
    password = Password(
        lambda: aws.read_secret(
            "DATABASE_PASSWORD_SECRET",
            settings.database_password_secret,
            settings.secrets_region,
            settings.database_password_field,
        )
    )
    return engine_for(settings.database_url, password)


def engine_for(url: str, password: Optional[Password] = None) -> Engine:
    try:
        options = {}
        if make_url(url).get_backend_name() in ("mysql", "mariadb"):
            # MySQL closes connections idle past its wait_timeout
            options["pool_pre_ping"] = True
        engine = create_engine(url, future=True, **options)
    except ArgumentError as e:
        # SQLAlchemy's messages here don't repeat the URL, which can hold a
        # password
        raise ConfigError(f"TFWORKER_CONSOLE_DATABASE_URL: {e}") from None
    except ValueError:
        # such as a port that is not a number; its message can quote part of
        # a password, so it is not repeated
        raise ConfigError(
            "TFWORKER_CONSOLE_DATABASE_URL cannot be parsed; check the port, and "
            "URL-encode special characters in the user name and password"
        ) from None
    except ImportError as e:
        raise ConfigError(
            f"TFWORKER_CONSOLE_DATABASE_URL: its driver is not installed ({e})"
        ) from None
    if engine.dialect.name == "sqlite":
        if password:
            raise ConfigError(
                "TFWORKER_CONSOLE_DATABASE_PASSWORD_SECRET needs a database that "
                "takes a password; SQLite does not"
            )
        _sqlite_savepoints(engine)
    if password:
        event.listen(engine, "do_connect", _with_password(password))
    return engine


def _with_password(password: Password):
    def connect(dialect, _record, cargs, cparams):
        used = cparams["password"] = password.current()
        try:
            return dialect.connect(*cargs, **cparams)
        except dialect.loaded_dbapi.Error:
            # perhaps rotated: retry once with a newer password, if there is one
            try:
                retry = password.reread(used)
            except ConfigError as e:
                log.warning(f"could not read the database password again: {e}")
                retry = False
            if not retry:
                raise
            cparams["password"] = password.current()
            return dialect.connect(*cargs, **cparams)

    return connect


def _sqlite_savepoints(engine: Engine) -> None:
    """Let pysqlite run SAVEPOINTs, which the reconciler uses per object."""

    @event.listens_for(engine, "connect")
    def _connect(connection, _record):
        connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")


def session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(engine, expire_on_commit=False)
