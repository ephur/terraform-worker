"""The schema stays generic: it renders for every engine the console may run on."""

import io
import os
import re
import time

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from tfworker_console.db import Base
from tfworker_console.migrate import alembic_config

DIALECTS = {
    "postgresql": postgresql.dialect(),
    "mysql": mysql.dialect(),
    "sqlite": sqlite.dialect(),
}
URLS = {
    "postgresql": "postgresql://",
    "mysql": "mysql://",
    "sqlite": "sqlite://",
}


@pytest.mark.parametrize("name", sorted(DIALECTS))
def test_models_render_for_each_engine(name):
    for table in Base.metadata.sorted_tables:
        str(CreateTable(table).compile(dialect=DIALECTS[name]))


def _offline_sql(url: str) -> str:
    class FakeEngine:
        class url:
            @staticmethod
            def render_as_string(hide_password):
                return url

    config: Config = alembic_config(FakeEngine)
    buffer = io.StringIO()
    config.output_buffer = buffer
    command.upgrade(config, "head", sql=True)
    return buffer.getvalue()


@pytest.mark.parametrize("name", sorted(URLS))
def test_migrations_render_for_each_engine(name):
    assert "CREATE TABLE" in _offline_sql(URLS[name])


def test_mysql_timestamps_keep_microseconds():
    models = "".join(
        str(CreateTable(t).compile(dialect=DIALECTS["mysql"]))
        for t in Base.metadata.sorted_tables
    )
    for sql in (models, _offline_sql(URLS["mysql"])):
        assert "DATETIME(fsp=6)" not in sql
        assert "DATETIME(6)" in sql
        assert not re.search(r"DATETIME(?!\(6\))", sql)


class TestTimestamp:
    def test_naive_engines_get_naive_utc(self):
        from datetime import datetime, timedelta, timezone

        from tfworker_console.sqltypes import Timestamp

        ts = Timestamp()
        local = datetime(2026, 1, 1, 6, tzinfo=timezone(timedelta(hours=-6)))
        for name in ("mysql", "sqlite"):
            stored = ts.process_bind_param(local, DIALECTS[name])
            assert stored == datetime(2026, 1, 1, 12)
            assert stored.tzinfo is None
        kept = ts.process_bind_param(local, DIALECTS["postgresql"])
        assert kept.tzinfo == timezone.utc and kept.hour == 12
        assert ts.process_bind_param(None, DIALECTS["mysql"]) is None
        naive = ts.process_bind_param(datetime(2026, 1, 1, 12), DIALECTS["postgresql"])
        assert naive.tzinfo == timezone.utc

    def test_values_read_back_as_utc(self):
        from datetime import datetime, timedelta, timezone

        from tfworker_console.sqltypes import Timestamp

        ts = Timestamp()
        read = ts.process_result_value(datetime(2026, 1, 1, 12), DIALECTS["mysql"])
        assert read.tzinfo == timezone.utc
        aware = datetime(2026, 1, 1, 6, tzinfo=timezone(timedelta(hours=-6)))
        assert ts.process_result_value(aware, DIALECTS["postgresql"]).hour == 12
        assert ts.process_result_value(None, DIALECTS["mysql"]) is None


def test_mysql_tables_compare_text_exactly():
    for table in Base.metadata.sorted_tables:
        sql = str(CreateTable(table).compile(dialect=DIALECTS["mysql"]))
        assert sql.rstrip().endswith("CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
    offline = _offline_sql(URLS["mysql"])
    assert offline.count("CREATE TABLE") == offline.count("COLLATE utf8mb4_bin")
    for name in ("postgresql", "sqlite"):
        assert "COLLATE" not in _offline_sql(URLS[name])


# InnoDB's limit on one index, and the bytes a utf8mb4 character can take
MYSQL_INDEX_BYTES = 3072
UTF8MB4 = 4


def _mysql_bytes(column) -> int:
    rendered = column.type.compile(dialect=DIALECTS["mysql"])
    length = re.search(r"\((\d+)\)", rendered)
    if rendered.startswith("VARCHAR"):
        return int(length.group(1)) * UTF8MB4
    if rendered.startswith("VARBINARY"):
        return int(length.group(1))
    return 8


def test_mysql_indexes_fit():
    for table in Base.metadata.sorted_tables:
        keys = [table.primary_key.columns]
        keys += [index.columns for index in table.indexes]
        keys += [c.columns for c in table.constraints if hasattr(c, "columns")]
        keys += [[c] for c in table.columns if c.unique]
        for columns in keys:
            size = sum(_mysql_bytes(c) for c in columns)
            assert size <= MYSQL_INDEX_BYTES, (table.name, [c.name for c in columns])


class TestKeyString:
    def test_mysql_keeps_utf8_bytes(self):
        from tfworker_console.sqltypes import KeyString

        ks = KeyString(1024)
        assert ks.compile(dialect=DIALECTS["mysql"]) == "VARBINARY(1024)"
        assert ks.compile(dialect=DIALECTS["postgresql"]) == "VARCHAR(1024)"
        assert ks.process_bind_param("é/key", DIALECTS["mysql"]) == "é/key".encode()
        assert ks.process_bind_param("é/key", DIALECTS["sqlite"]) == "é/key"
        assert ks.process_bind_param(None, DIALECTS["mysql"]) is None
        assert ks.process_result_value(b"\xc3\xa9", DIALECTS["mysql"]) == "é"
        assert ks.process_result_value("é", DIALECTS["sqlite"]) == "é"


@pytest.mark.skipif(
    not os.environ.get("TFWORKER_CONSOLE_TEST_DATABASE_URL"),
    reason="needs a database server shared by several connections",
)
def test_replicas_take_turns_migrating():  # pragma: no cover
    from concurrent.futures import ThreadPoolExecutor

    from alembic.script import ScriptDirectory
    from sqlalchemy import event, text

    from tfworker_console.db import engine_for
    from tfworker_console.migrate import upgrade

    url = os.environ["TFWORKER_CONSOLE_TEST_DATABASE_URL"]
    first = engine_for(url)
    with first.begin() as connection:
        Base.metadata.drop_all(connection)
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    def replica(_):
        engine = engine_for(url)

        # a slow commit gives a waiting replica the chance to read a version
        # that is not committed yet
        @event.listens_for(engine, "commit")
        def slow_commit(connection):
            time.sleep(0.3)

        upgrade(engine)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(replica, range(4)))

    head = ScriptDirectory.from_config(alembic_config(first)).get_current_head()
    with first.connect() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version"))
        assert version.scalar_one() == head


@pytest.mark.skipif(
    not os.environ.get("TFWORKER_CONSOLE_TEST_DATABASE_URL"),
    reason="needs a database server shared by several connections",
)
def test_waiting_for_the_migration_lock_times_out(monkeypatch):  # pragma: no cover
    from sqlalchemy import text

    from tfworker_console import migrate
    from tfworker_console.db import engine_for

    url = os.environ["TFWORKER_CONSOLE_TEST_DATABASE_URL"]
    engine = engine_for(url)
    with engine.begin() as connection:
        Base.metadata.drop_all(connection)
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
    monkeypatch.setattr(migrate, "MIGRATION_LOCK_TIMEOUT", 1)
    postgres = engine.dialect.name == "postgresql"
    key = {"key": migrate.MIGRATION_LOCK}
    waiting = engine_for(url)
    # a session lock outlives a pooled connection, so release it and close both
    with engine.connect() as holder:
        if postgres:
            holder.execute(text("SELECT pg_advisory_lock(:key)"), key)
        else:
            holder.execute(text(f"SELECT GET_LOCK({migrate._MYSQL_LOCK_NAME}, 0)"))
        holder.commit()
        try:
            with pytest.raises(migrate.MigrationError, match="timed out waiting"):
                migrate.upgrade(waiting)
        finally:
            if postgres:
                holder.execute(text("SELECT pg_advisory_unlock(:key)"), key)
            else:
                holder.execute(text(f"SELECT RELEASE_LOCK({migrate._MYSQL_LOCK_NAME})"))
            holder.commit()
    waiting.dispose()
    engine.dispose()


def test_mysql_plan_json_holds_large_plans():
    from tfworker_console.db import PlanJson

    sql = str(CreateTable(PlanJson.__table__).compile(dialect=DIALECTS["mysql"]))
    assert "body LONGBLOB" in sql
    assert "body LONGBLOB" in _offline_sql(URLS["mysql"])
    assert "body BYTEA" in _offline_sql(URLS["postgresql"])
