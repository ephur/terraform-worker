import logging

import pytest
from sqlalchemy import create_engine, text

from tfworker_console import migrate
from tfworker_console.migrate import MigrationError, check_head, upgrade


@pytest.fixture
def engine(tmp_path):
    return create_engine(f"sqlite:///{tmp_path}/c.db")


def head(engine):
    return migrate.ScriptDirectory.from_config(
        migrate.alembic_config(engine)
    ).get_current_head()


def test_migrates_then_finds_the_schema_current(engine, mocker, caplog):
    caplog.set_level(logging.INFO, logger="tfworker_console.migrate")
    spy = mocker.spy(migrate.command, "upgrade")
    upgrade(engine)
    assert spy.call_count == 1
    assert f"migrating the database schema from None to {head(engine)}" in caplog.text
    caplog.clear()
    upgrade(engine)
    # checked before taking the migration lock
    assert spy.call_count == 1
    assert "the database schema is current at " in caplog.text


def test_another_replica_migrated_while_waiting(engine, mocker, caplog):
    caplog.set_level(logging.INFO, logger="tfworker_console.migrate")
    mocker.patch.object(migrate, "_revision", side_effect=[None, head(engine)])
    spy = mocker.spy(migrate.command, "upgrade")
    upgrade(engine)
    spy.assert_not_called()
    assert "migrating" not in caplog.text
    assert "the database schema is current at " in caplog.text


def test_a_named_revision_always_runs(engine, mocker):
    upgrade(engine, "0003")
    spy = mocker.spy(migrate.command, "upgrade")
    upgrade(engine, "0003")
    assert spy.call_count == 1


def test_a_schema_ahead_of_this_version(engine):
    upgrade(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'ffff'"))
    with pytest.raises(
        MigrationError, match="at ffff, which this console doesn't know"
    ):
        upgrade(engine)
    with pytest.raises(
        MigrationError, match="at ffff, which this console doesn't know"
    ):
        check_head(engine)


def test_check_head(engine):
    with pytest.raises(MigrationError, match="is not migrated, this console expects"):
        check_head(engine)
    upgrade(engine, "0003")
    with pytest.raises(MigrationError, match="is at 0003, this console expects"):
        check_head(engine)
    upgrade(engine)
    check_head(engine)
