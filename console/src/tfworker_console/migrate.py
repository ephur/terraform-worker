"""Apply the console's database migrations."""

import logging
from importlib import resources

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError

log = logging.getLogger(__name__)

_MYSQL = ("mysql", "mariadb")


class MigrationError(RuntimeError):
    """The schema can't be brought to, or isn't at, this version's head."""


def alembic_config(engine: Engine) -> Config:
    config = Config()
    config.set_main_option(
        "script_location", str(resources.files("tfworker_console") / "migrations")
    )
    # configparser reads % as interpolation; URL-encoded passwords carry it
    config.set_main_option(
        "sqlalchemy.url", engine.url.render_as_string(False).replace("%", "%%")
    )
    return config


# any constant shared by every console; it names the lock below
MIGRATION_LOCK = 0x7466776B
# GET_LOCK names are server-wide, so the name carries the database, as a
# Postgres advisory lock does; names are capped at 64 characters
_MYSQL_LOCK_NAME = (
    f"CONCAT('tfworker-console-{MIGRATION_LOCK:x}-', LEFT(SHA2(DATABASE(), 256), 32))"
)
# how long a replica waits for another one's migration, in seconds
MIGRATION_LOCK_TIMEOUT = 600


def upgrade(engine: Engine, revision: str = "head") -> None:
    script = ScriptDirectory.from_config(alembic_config(engine))
    head = script.get_current_head()
    if revision == "head":
        with engine.connect() as connection:
            current = _revision(connection, script)
        if current == head:
            log.info(f"the database schema is current at {head}")
            return
    # replicas starting together take turns: the first migrates, and the rest
    # find the schema current
    with engine.connect() as connection:
        session_lock = connection.dialect.name in _MYSQL
        if session_lock:  # pragma: no cover
            _take_mysql_lock(connection)
        try:
            with connection.begin():
                if connection.dialect.name == "postgresql":  # pragma: no cover
                    _take_postgres_lock(connection)
                if revision == "head":
                    current = _revision(connection, script)
                    if current == head:
                        log.info(f"the database schema is current at {head}")
                        return
                    log.info(f"migrating the database schema from {current} to {head}")
                config = alembic_config(engine)
                config.attributes["connection"] = connection
                command.upgrade(config, revision)
        finally:
            # the migration is committed by now, so the next replica reads
            # the new version
            if session_lock:  # pragma: no cover
                _release_mysql_lock(connection)


def check_head(engine: Engine) -> None:
    """Raise MigrationError unless the schema is at this version's head."""
    script = ScriptDirectory.from_config(alembic_config(engine))
    head = script.get_current_head()
    with engine.connect() as connection:
        current = _revision(connection, script)
    if current != head:
        found = "not migrated" if current is None else f"at {current}"
        raise MigrationError(
            f"the database schema is {found}, this console expects {head}"
        )


def _revision(connection: Connection, script: ScriptDirectory):
    current = MigrationContext.configure(connection).get_current_revision()
    if current is not None and current not in {
        r.revision for r in script.walk_revisions()
    }:
        raise MigrationError(
            f"the database schema is at {current}, which this console doesn't know: "
            "a newer console migrated it, and there are no down-migrations"
        )
    return current


def _take_postgres_lock(connection: Connection) -> None:  # pragma: no cover
    # waits as long as GET_LOCK does, then stops waiting for the lock only
    connection.execute(text(f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT}s'"))
    try:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK}
        )
    except OperationalError as e:
        if getattr(e.orig, "sqlstate", None) != "55P03":
            raise
        raise MigrationError(_TIMED_OUT) from None
    connection.execute(text("SET LOCAL lock_timeout = 0"))


_TIMED_OUT = "timed out waiting for another replica's database migration"


def _take_mysql_lock(connection: Connection) -> None:  # pragma: no cover
    # GET_LOCK belongs to the session, so it outlasts the commits MySQL makes
    # around each DDL statement
    got = connection.execute(
        text(f"SELECT GET_LOCK({_MYSQL_LOCK_NAME}, :timeout)"),
        {"timeout": MIGRATION_LOCK_TIMEOUT},
    ).scalar()
    # ends the transaction the query began, so the migration's own reads see
    # what an earlier replica committed
    connection.commit()
    if got != 1:
        raise MigrationError(_TIMED_OUT)


def _release_mysql_lock(connection: Connection) -> None:  # pragma: no cover
    # MySQL frees the lock when a session ends, so a connection that broke
    # mid-migration leaves the original error to be reported
    try:
        connection.execute(text(f"SELECT RELEASE_LOCK({_MYSQL_LOCK_NAME})"))
        connection.commit()
    except SQLAlchemyError as e:
        log.warning(f"could not release the migration lock: {e}")
