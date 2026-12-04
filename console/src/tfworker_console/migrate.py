"""Apply the console's database migrations."""

import logging
from importlib import resources

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)

_MYSQL = ("mysql", "mariadb")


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
    config = alembic_config(engine)
    if revision == "head":
        head = ScriptDirectory.from_config(config).get_current_head()
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_revision()
        if current == head:
            log.info(f"the database schema is current at {head}")
            return
        log.info(f"migrating the database schema from {current} to {head}")
    # replicas starting together take turns: the first migrates, and the rest
    # find the schema current
    with engine.connect() as connection:
        session_lock = connection.dialect.name in _MYSQL
        if session_lock:  # pragma: no cover
            _take_mysql_lock(connection)
        try:
            with connection.begin():
                if connection.dialect.name == "postgresql":  # pragma: no cover
                    connection.execute(
                        text("SELECT pg_advisory_xact_lock(:key)"),
                        {"key": MIGRATION_LOCK},
                    )
                config.attributes["connection"] = connection
                command.upgrade(config, revision)
        finally:
            # the migration is committed by now, so the next replica reads
            # the new version
            if session_lock:  # pragma: no cover
                _release_mysql_lock(connection)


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
        raise RuntimeError("timed out waiting for another replica's database migration")


def _release_mysql_lock(connection: Connection) -> None:  # pragma: no cover
    # MySQL frees the lock when a session ends, so a connection that broke
    # mid-migration leaves the original error to be reported
    try:
        connection.execute(text(f"SELECT RELEASE_LOCK({_MYSQL_LOCK_NAME})"))
        connection.commit()
    except SQLAlchemyError as e:
        log.warning(f"could not release the migration lock: {e}")
