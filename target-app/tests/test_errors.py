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
