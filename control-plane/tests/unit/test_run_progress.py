import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Response

from app.api.run_progress import progress
from app.db.models import (
    ApprovalPolicy,
    RefereeRecord,
    Responder,
    Run,
    RunMode,
    RunReservation,
    RunStatus,
    Score,
)
from app.responders.budgets import ToolCallBudget
from app.responders.contracts import ResponderLimits
from app.responders.multi_agent.team import TeamResponder
from app.responders.runbook import RunbookResponder
from app.responders.single_agent import SingleAgentResponder
from app.runner import run_lock
from app.runner.runner import RunnerServices, ScenarioRunner


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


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
        start + timedelta(seconds=10),  # the fault is injected after the lead-in
        start + timedelta(seconds=22),
        3,
        2,
        Decimal("0.0142"),
    ]
    result = progress(7, "owner", db, Response())
    # Incident timers count from injection (US-18); the time cap counts from the run start.
    assert result.injected_at == start + timedelta(seconds=10)
    assert result.detection_seconds == 12 and result.mitigation_seconds == 80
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
    db.scalar.side_effect = [None, None, None, None, 0]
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


@pytest.mark.parametrize(
    "responder,expected", [(Responder.single, 10), (Responder.runbook, 10), (Responder.multi, 26)]
)
def test_builtin_caps_match_execution(responder: Responder, expected: int) -> None:
    strategies: dict[Responder, ToolCallBudget] = {
        Responder.single: SingleAgentResponder(MagicMock(), model="fake", max_output_tokens=100),
        Responder.runbook: RunbookResponder(),
        Responder.multi: TeamResponder(MagicMock(), model="fake", recovered=lambda _: False),
    }
    services = RunnerServices(MagicMock(), MagicMock(), {}, MagicMock())
    assert services.tool_calls_cap(responder) == strategies[responder].max_tool_calls == expected


@pytest.mark.anyio
@pytest.mark.parametrize("cap", [0, 7, 26, None])
async def test_runner_snapshots_cap_and_progress_preserves_it(
    monkeypatch: pytest.MonkeyPatch, cap: int | None
) -> None:
    strategy = RunbookResponder(ResponderLimits(max_tool_calls=7))
    budget = strategy if cap == 7 else MagicMock(max_tool_calls=cap)
    services = RunnerServices(
        MagicMock(),
        MagicMock(),
        {Responder.runbook: AsyncMock()},
        MagicMock(),
        responder_budgets={Responder.runbook: budget},
    )
    start = datetime.now(UTC)
    run = Run(
        id=7,
        created_by="owner",
        responder=Responder.runbook,
        status=RunStatus.running,
        started_at=start,
    )

    def claim(*args: object, **kwargs: object) -> tuple[int, int, datetime]:
        saved = kwargs["tool_calls_cap"]
        assert saved is None or isinstance(saved, int)
        run.tool_calls_cap = saved
        return 7, 0, start + timedelta(seconds=300)

    monkeypatch.setattr(run_lock, "claim", claim)
    runner = ScenarioRunner(MagicMock(), services)
    supervise = AsyncMock()
    monkeypatch.setattr(runner, "_supervise", supervise)
    await runner._start_owned(
        1, "owner", Responder.runbook, 1, services, RunMode.training, ApprovalPolicy.manual, None
    )

    await asyncio.gather(*runner._tasks)
    strategy.limits = ResponderLimits(max_tool_calls=99)
    db = MagicMock()
    db.get.side_effect = [run, None]
    db.scalar.side_effect = [None, None, None, None, 0]
    result = progress(7, "owner", db, Response())
    assert result.tool_calls_cap == cap
    assert result.cost_cap_usd is None
