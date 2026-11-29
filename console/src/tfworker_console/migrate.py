"""Apply the console's database migrations."""

from importlib import resources

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Engine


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
MYSQL_MIGRATION_LOCK = f"tfworker-console-{MIGRATION_LOCK:x}"
# how long a replica waits for another one's migration, in seconds
MIGRATION_LOCK_TIMEOUT = 600


def upgrade(engine: Engine, revision: str = "head") -> None:
    # replicas starting together take turns: the first migrates, and the rest
    # find the schema current. CI's Postgres and MySQL jobs run the locks.
    with engine.begin() as connection:
        dialect = connection.dialect.name
        if dialect == "postgresql":  # pragma: no cover
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK}
            )
        elif dialect in ("mysql", "mariadb"):  # pragma: no cover
            # GET_LOCK belongs to the session, so it outlasts the commits MySQL
            # makes around each DDL statement
            got = connection.execute(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": MYSQL_MIGRATION_LOCK, "timeout": MIGRATION_LOCK_TIMEOUT},
            ).scalar()
            if got != 1:
                raise RuntimeError(
                    "timed out waiting for another replica's database migration"
                )
        try:
            config = alembic_config(engine)
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
        finally:
            if dialect in ("mysql", "mariadb"):  # pragma: no cover
                connection.execute(
                    text("SELECT RELEASE_LOCK(:name)"),
                    {"name": MYSQL_MIGRATION_LOCK},
                )
