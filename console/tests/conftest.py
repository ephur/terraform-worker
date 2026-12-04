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
    import sys
    import threading

    from tfworker.util import log as worker_log

    hooks = (threading.excepthook, sys.excepthook)
    worker = (worker_log.log_format, worker_log.log_level, worker_log.log_to_stderr)
    yield
    logging.captureWarnings(False)
    threading.excepthook, sys.excepthook = hooks
    worker_log.log_format, worker_log.log_level, worker_log.log_to_stderr = worker
    root.setLevel(saved[0])
    root.handlers[:] = saved[1]
    for name, (level, handlers, propagate) in loggers.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.propagate = propagate


@pytest.fixture(autouse=True)
def _no_base_role():
    """The app and the CLI set the base role for the process; clear it after each test."""
    from tfworker_console import aws

    yield
    aws.configure(None)
