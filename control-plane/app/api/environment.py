# POST /environment/reset: revert every knob on the target and clear the run
# lock. An operator-facing recovery action, independent of any specific run.

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from app.api.auth import current_user_id
from app.gate.approval_gate import ApprovalGate
from app.runner import run_lock

router = APIRouter(prefix="/environment", tags=["environment"])


def get_gate(request: Request) -> ApprovalGate:
    gate: ApprovalGate | None = getattr(request.app.state, "gate", None)
    if gate is None:
        # Set app.state.gate at startup once a real TargetClient exists.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "approval gate not configured")
    return gate


@router.post("/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset(
    user_id: Annotated[str, Depends(current_user_id)],
    gate: Annotated[ApprovalGate, Depends(get_gate)],
) -> None:
    await run_in_threadpool(gate.reset_environment)
    await run_in_threadpool(run_lock.force_release)
