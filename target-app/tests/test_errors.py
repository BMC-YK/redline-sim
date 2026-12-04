from __future__ import annotations

from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from services.common.errors import describe_db_error


def test_log_phrases_responders_match_on() -> None:
    pool = PoolTimeoutError(
        "QueuePool limit of size 1 overflow 0 reached, connection timed out, timeout 1.00"
    )
    refused = OperationalError(
        "SELECT 1", {}, ConnectionRefusedError(111, "Connect call failed ('10.0.0.9', 5432)")
    )
    assert describe_db_error(pool).startswith("QueuePool limit reached")
    assert describe_db_error(refused).startswith("connection refused")
    assert describe_db_error(TimeoutError()) == "database timeout"


def test_log_lines_leave_out_sqlalchemy_internals() -> None:
    pool = PoolTimeoutError(
        "QueuePool limit of size 1 overflow 0 reached, connection timed out, timeout 2.00"
    )
    pool.code = "3o7r"  # SQLAlchemy then appends "(Background on this error at: https://…)"
    line = describe_db_error(pool)
    assert line == "QueuePool limit reached: no database connection was free in time"
    other = OperationalError("SELECT 1", {}, RuntimeError("server closed the connection"))
    assert "sqlalche.me" in str(other)  # SQLAlchemy's own text has the docs link
    assert "sqlalche.me" not in describe_db_error(other)
