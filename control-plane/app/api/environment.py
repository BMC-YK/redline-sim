"""POST /environment/reset (US-15, FR-22): recover from a stuck simulation.

Any signed-in user may reset (docs: "Any signed-in user can ... stop or reset the
environment"). The reset ends the active run, if there is one, as unresolved (or with the
outcome a stop or timeout already gave it), stops its traffic, returns every target service
to baseline through the Approval Gate, verifies the baseline with the health probe, and only
then releases the run lock. Until then no run can start, and a failed step leaves the lock
held: resetting again finishes the job.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from app.api.auth import current_user_id
from app.db.session import SessionLocal
from app.gate.approval_gate import lock_target_writes
from app.runner import run_lock
from app.runner.runner import RunnerServices
from app.target.client import TargetError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/environment", tags=["environment"])


def get_services(request: Request) -> RunnerServices:
    services: RunnerServices | None = getattr(request.app.state, "runner_services", None)
    if services is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Target is not configured")
    return services


@router.post("/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset(
    user_id: Annotated[str, Depends(current_user_id)],
    services: Annotated[RunnerServices, Depends(get_services)],
) -> None:
    try:
        run_id = await run_in_threadpool(run_lock.take_for_reset)
    except run_lock.EnvironmentBusy as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    log.info("environment reset requested by %s (run %s)", user_id, run_id)

    if run_id is not None:
        await run_in_threadpool(_cancel_pending, services, run_id)
        try:
            await services.traffic.stop(run_id)
        except TargetError as exc:
            # The reset still goes ahead; the next run's start resumes the load generator.
            log.warning("Reset of run %s could not stop its traffic: %s", run_id, exc)

    try:
        await run_in_threadpool(_reset_target, services, run_id)
    except TargetError as exc:
        log.warning("Environment reset failed on the target: %s", exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "The target did not confirm the reset; try again"
        ) from None

    # The reservation stays held until the target is verified at baseline.
    if not await services.referee.verify_reset(run_id):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The target is not back at baseline yet; reset again",
        )

    try:
        await run_in_threadpool(run_lock.finish_reset, run_id)
    except run_lock.EnvironmentBusy as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


def _cancel_pending(services: RunnerServices, run_id: int) -> None:
    with SessionLocal.begin() as db:
        lock_target_writes(db, run_id)
        services.gate.cancel_pending(db, run_id)


def _reset_target(services: RunnerServices, run_id: int | None) -> None:
    with SessionLocal.begin() as db:
        if run_id is not None:
            lock_target_writes(db, run_id)
        services.gate.reset_environment(db, run_id)
