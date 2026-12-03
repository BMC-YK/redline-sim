from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException, Response

from app.api.run_progress import progress
from app.db.models import RefereeRecord, Run, RunReservation, RunStatus, Score


def test_progress_uses_recorded_timestamps_and_usage() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    run = Run(id=7, created_by="owner", status=RunStatus.running, started_at=start)
    record = RefereeRecord(
        run_id=7, cutoff=start + timedelta(seconds=90), recovered_before_restore=True
    )
    db = MagicMock()
    db.get.side_effect = [run, record]
    db.scalar.side_effect = [
        RunReservation(deadline=start + timedelta(seconds=300)),
        None,
        start + timedelta(seconds=12),
        3,
        2,
        Decimal("0.0142"),
    ]
    result = progress(7, "owner", db, Response())
    assert result.detection_seconds == 12 and result.mitigation_seconds == 90
    assert result.execution_ended_at == record.cutoff and result.time_cap_seconds == 300
    assert result.tool_calls_used == 2 and result.cost_usd == 0.0142
    assert result.tool_calls_cap is None and result.cost_cap_usd is None


def test_missing_usage_and_failed_recovery_remain_unknown() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    db = MagicMock()
    db.get.side_effect = [
        Run(
            id=7,
            created_by="owner",
            status=RunStatus.unresolved,
            started_at=start,
            ended_at=start + timedelta(seconds=120),
        ),
        RefereeRecord(
            run_id=7, cutoff=start + timedelta(seconds=100), recovered_before_restore=False
        ),
    ]
    db.scalar.side_effect = [None, None, None, 0]
    result = progress(7, "owner", db, Response())
    assert result.mitigation_seconds is None and result.detection_seconds is None
    assert result.tool_calls_used is None and result.cost_usd is None
    assert result.time_cap_seconds is None
    assert result.execution_ended_at == start + timedelta(seconds=100)


def test_final_score_takes_precedence() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    db = MagicMock()
    db.get.side_effect = [
        Run(
            id=7,
            created_by="owner",
            status=RunStatus.recovered,
            started_at=start,
            ended_at=start + timedelta(seconds=100),
        ),
        None,
    ]
    db.scalar.side_effect = [
        None,
        Score(time_to_detect_s=3, time_to_mitigate_s=80, tool_calls=7, cost_usd=Decimal("0.15")),
        None,
        0,
    ]
    result = progress(7, "owner", db, Response())
    assert result.detection_seconds == 3 and result.mitigation_seconds == 80
    assert result.tool_calls_used == 7 and result.cost_usd == 0.15


def test_progress_is_owner_scoped() -> None:
    db = MagicMock()
    db.get.return_value = Run(id=7, created_by="other")
    with pytest.raises(HTTPException) as error:
        progress(7, "owner", db, Response())
    assert error.value.status_code == 404
    db.scalar.assert_not_called()
