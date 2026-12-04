import logging

from sqlalchemy import create_engine

from tfworker_console import migrate
from tfworker_console.migrate import upgrade


def test_migrates_then_finds_the_schema_current(tmp_path, mocker, caplog):
    caplog.set_level(logging.INFO, logger="tfworker_console.migrate")
    engine = create_engine(f"sqlite:///{tmp_path}/c.db")
    spy = mocker.spy(migrate.command, "upgrade")
    upgrade(engine)
    assert spy.call_count == 1
    assert "migrating the database schema from None to " in caplog.text
    caplog.clear()
    upgrade(engine)
    # a current schema takes no lock and runs no migration
    assert spy.call_count == 1
    assert "the database schema is current at " in caplog.text


def test_a_named_revision_always_runs(tmp_path, mocker):
    engine = create_engine(f"sqlite:///{tmp_path}/c.db")
    upgrade(engine, "0003")
    spy = mocker.spy(migrate.command, "upgrade")
    upgrade(engine, "0003")
    assert spy.call_count == 1
