from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.api.actions import pending_actions
from app.db.models import Action, ActionRisk, ActionStatus, Run, RunStatus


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
