"""
Errors nothing else handled: each is logged once, as one record, and answered
plainly, so no traceback reaches the output on its own.
"""

import logging
from typing import Callable, List

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from .logs import expected, failure

log = logging.getLogger(__name__)

DATABASE_UNAVAILABLE = "the console's database is unavailable; see the console's log"
INTERNAL_ERROR = "the console failed to answer; see the console's log"


def answer(path: str, status: int, detail: str) -> Response:
    if path.startswith("/api/"):
        return JSONResponse({"detail": detail}, status_code=status)
    return PlainTextResponse(detail, status_code=status)


async def database_error(request: Request, exc: SQLAlchemyError) -> Response:
    """A database that can't be reached is a 503; anything else it raised, a 500."""
    where = {"method": request.method, "path": request.url.path}
    failure(log, f"database error on {request.method} {request.url.path}", exc, **where)
    if expected(exc):
        return answer(request.url.path, 503, DATABASE_UNAVAILABLE)
    return answer(request.url.path, 500, INTERNAL_ERROR)


class Guard:
    """
    The app's outermost own layer. A request that raises is logged and
    answered 500. It also owns the lifespan, so the app's lifespan is the
    background workers listed here: they start and stop with the server, and
    one that fails to start is logged and fails startup without a traceback.
    """

    def __init__(self, app, workers: Callable[[], List]):
        self.app = app
        self.workers = workers

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
        elif scope["type"] == "http":
            await self._http(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def _http(self, scope, receive, send) -> None:
        started = False

        async def tracked(message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked)
        except Exception as e:
            method, path = scope.get("method", "?"), scope.get("path", "?")
            failure(
                log, f"unhandled error on {method} {path}", e, method=method, path=path
            )
            if not started:
                await answer(path, 500, INTERNAL_ERROR)(scope, receive, send)

    async def _lifespan(self, receive, send) -> None:
        running: List = []
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    for worker in self.workers():
                        worker.start()
                        running.append(worker)
                except Exception as e:
                    failure(log, "unable to start the console", e)
                    _stop(running)
                    await send({"type": "lifespan.startup.failed", "message": ""})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                _stop(running)
                await send({"type": "lifespan.shutdown.complete"})
                return


def _stop(workers: List) -> None:
    for worker in reversed(workers):
        try:
            worker.stop()
        except Exception as e:
            failure(log, f"unable to stop {type(worker).__name__}", e)
