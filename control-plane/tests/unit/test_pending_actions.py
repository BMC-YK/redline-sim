from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.api.actions import pending_actions, saved_event
from app.db.models import Action, ActionRisk, ActionStatus, Run, RunStatus, Telemetry, TelemetryKind


def test_pending_actions_preserve_evidence_and_gate_deadline() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    gate, db = MagicMock(), MagicMock()
    gate.clock.now.return_value = now
    gate.timeout = timedelta(seconds=20)
    db.get.return_value = Run(id=7, created_by="owner", status=RunStatus.running)
    db.scalars.return_value = [
        Action(
            id=9,
            run_id=7,
            command="rollback_deployment",
            settings={"service": "orders"},
            risk=ActionRisk.high,
            reasoning="Errors after deploy",
            cited_event_ids=[2, 3],
            status=ActionStatus.pending,
            created_at=now,
        )
    ]
    result = pending_actions(7, "owner", gate, db)
    assert result[0].deadline == now + timedelta(seconds=20)
    assert result[0].cited_event_ids == [2, 3]
    assert result[0].settings == {"service": "orders"}
    params = db.scalars.call_args.args[0].compile().params
    assert params["run_id_1"] == 7 and params["status_1"] is ActionStatus.pending
    assert params["created_at_1"] == now - timedelta(seconds=20)


def test_pending_actions_hide_other_owners() -> None:
    db = MagicMock()
    db.get.return_value = Run(id=7, created_by="other", status=RunStatus.running)
    with pytest.raises(HTTPException) as error:
        pending_actions(7, "owner", MagicMock(), db)
    assert error.value.status_code == 404
    db.scalars.assert_not_called()


def test_finished_run_has_no_pending_approvals() -> None:
    db = MagicMock()
    db.get.return_value = Run(id=7, created_by="owner", status=RunStatus.stopped)
    assert pending_actions(7, "owner", MagicMock(), db) == []
    db.scalars.assert_not_called()


def test_saved_citation_outside_latest_100_events() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    saved = [
        Telemetry(
            id=i,
            run_id=7,
            service="orders",
            kind=TelemetryKind.log,
            data={"level": "error", "message": "Connection failed"},
            recorded_at=now + timedelta(seconds=i),
        )
        for i in range(1, 102)
    ]
    assert 1 not in [event.id for event in saved[-100:]]
    db = MagicMock()

    def lookup(query):
        params = query.compile().params
        assert params == {"run_id_1": 7, "id_1": 1, "created_by_1": "owner"}
        # A direct saved-event lookup must not apply the live feed's window.
        assert "LIMIT" not in str(query)
        return saved[0]

    db.scalar.side_effect = lookup
    event = saved_event(7, 1, "owner", db)
    assert event.id == 1 and event.run_id == 7
    assert event.model_dump()["data"]["message"] == "Connection failed"


def test_saved_citation_missing_or_not_owned_returns_404() -> None:
    db = MagicMock()
    db.scalar.return_value = None
    with pytest.raises(HTTPException) as error:
        saved_event(7, 1, "other", db)
    assert error.value.status_code == 404
    assert db.scalar.call_args.args[0].compile().params["created_by_1"] == "other"
