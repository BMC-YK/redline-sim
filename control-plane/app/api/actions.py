"""POST /actions/{id}/decision: a human approves or denies a pending action."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import Verdict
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
