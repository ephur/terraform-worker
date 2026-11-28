import pytest


@pytest.fixture(autouse=True)
def _auth_off_by_default(monkeypatch):
    """Views are tested without sign-in; test_auth.py turns it on explicitly."""
    monkeypatch.setenv("TFWORKER_CONSOLE_AUTH", "none")


@pytest.fixture(autouse=True)
def _restore_logging():
    """The CLI configures logging for the process; put it back after each test."""
    import logging

    names = ["tfworker_console", "uvicorn", "uvicorn.error", "uvicorn.access"]
    root = logging.getLogger()
    saved = (root.level, list(root.handlers))
    loggers = {
        name: (logger.level, list(logger.handlers), logger.propagate)
        for name in names
        for logger in [logging.getLogger(name)]
    }
    yield
    root.setLevel(saved[0])
    root.handlers[:] = saved[1]
    for name, (level, handlers, propagate) in loggers.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.propagate = propagate
