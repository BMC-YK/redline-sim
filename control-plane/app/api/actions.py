"""POST /actions/{id}/decision: a human approves or denies a pending action."""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import Action, ActionStatus, Run, RunStatus, Verdict
from app.db.session import get_db
from app.gate.approval_gate import (
    ActionNotFoundError,
    ActionNotPendingError,
    ApprovalGate,
    RunNotAcceptingActionsError,
)

router = APIRouter(prefix="/actions", tags=["actions"])


class DecisionIn(BaseModel):
    verdict: Literal["approve", "deny"]
    reason: str | None = None


class ActionOut(BaseModel):
    id: int
    command: str
    status: str


def get_gate(request: Request) -> ApprovalGate:
    gate: ApprovalGate | None = getattr(request.app.state, "gate", None)
    if gate is None:
        # Set app.state.gate at startup once a real TargetClient exists.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "approval gate not configured")
    return gate


class PendingActionOut(BaseModel):
    id: int
    run_id: int
    command: str
    settings: dict[str, Any]
    risk: str
    reasoning: str | None
    cited_event_ids: list[int]
    status: Literal["pending"] = "pending"
    created_at: datetime
    deadline: datetime


@router.get("", response_model=list[PendingActionOut])
def pending_actions(
    run_id: int,
    user_id: Annotated[str, Depends(current_user_id)],
    gate: Annotated[ApprovalGate, Depends(get_gate)],
    db: Annotated[Session, Depends(get_db)],
) -> list[PendingActionOut]:
    run = db.get(Run, run_id)
    if run is None or run.created_by != user_id:
        raise HTTPException(404, "run not found")
    if run.status is not RunStatus.running:
        return []
    now = gate.clock.now()
    return [
        PendingActionOut(
            id=action.id,
            run_id=action.run_id,
            command=action.command,
            settings=action.settings,
            risk=action.risk.value,
            reasoning=action.reasoning,
            cited_event_ids=action.cited_event_ids,
            created_at=action.created_at,
            deadline=action.created_at + gate.timeout,
        )
        for action in db.scalars(
            select(Action)
            .where(
                Action.run_id == run_id,
                Action.status == ActionStatus.pending,
                Action.created_at > now - gate.timeout,
            )
            .order_by(Action.created_at, Action.id)
        )
    ]


@router.post("/{action_id}/decision", response_model=ActionOut)
def decide(
    action_id: int,
    body: DecisionIn,
    user_id: Annotated[str, Depends(current_user_id)],
    gate: Annotated[ApprovalGate, Depends(get_gate)],
    db: Annotated[Session, Depends(get_db)],
) -> ActionOut:
    try:
        action = gate.decide(db, action_id, Verdict(body.verdict), user_id, body.reason)
    except ActionNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "action not found") from None
    except RunNotAcceptingActionsError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ActionNotPendingError as exc:
        db.commit()  # keep a timeout denial the gate may have just recorded
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    db.commit()
    return ActionOut(id=action.id, command=action.command, status=action.status.value)
