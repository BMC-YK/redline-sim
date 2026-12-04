"""Map database failures to HTTP 503 with log phrases responders (and the runbook bot) match on."""

from __future__ import annotations

import logging
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

logger = logging.getLogger(__name__)

# SQLAlchemy ends its messages with a link to its own docs; trainees and agents don't need it.
_BACKGROUND = re.compile(r"\s*\(Background on this error at: [^)]*\)")


def describe_db_error(exc: BaseException) -> str:
    """One-line description of a database failure.

    ``QueuePool limit reached`` / ``connection refused`` / ``database timeout``, else the error.
    """
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain:
        chain.append(current)
        orig = getattr(current, "orig", None)
        current = orig if isinstance(orig, BaseException) else current.__cause__
    for e in chain:
        if isinstance(e, PoolTimeoutError):
            # The phrase the runbook matches on, then what it means, without SQLAlchemy's
            # internals (pool sizes, timeouts, a docs link) repeated after it.
            return "QueuePool limit reached: no database connection was free in time"
        if isinstance(e, ConnectionRefusedError):
            return f"connection refused: {e}"
        if isinstance(e, TimeoutError):
            return f"database timeout: {e}".rstrip(": ")
    return _BACKGROUND.sub("", f"{type(exc).__name__}: {exc}".splitlines()[0])


def install_db_error_handler(app: FastAPI, service: str) -> None:
    async def handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            f"{service}: database error on {request.method} {request.url.path}: "
            f"{describe_db_error(exc)}"
        )
        return JSONResponse({"detail": "database unavailable"}, status_code=503)

    app.add_exception_handler(SQLAlchemyError, handler)
    app.add_exception_handler(OSError, handler)
