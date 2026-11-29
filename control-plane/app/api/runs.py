from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.auth import current_user_id
from app.db.models import Responder, RunStatus
from app.runner import run_lock
from app.runner.runner import ScenarioRunner

router = APIRouter(prefix="/runs", tags=["runs"])
UserId = Annotated[str, Depends(current_user_id)]
PositiveId = Annotated[int, Field(strict=True, gt=0, le=2147483647)]


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec_id: PositiveId
    responder: Responder
    seed: Annotated[int, Field(strict=True, ge=0, le=2147483647)]
    mode: Literal["training"]
    approval_policy: Literal["manual"]


class RunId(BaseModel):
    id: int


class RunState(RunId):
    status: RunStatus
    phase: str
    deadline: datetime | None


def get_runner(request: Request) -> ScenarioRunner:
    return request.app.state.runner


Runner = Annotated[ScenarioRunner, Depends(get_runner)]


@router.post("", status_code=201)
async def start(body: StartRun, user_id: UserId, runner: Runner) -> RunId:
    if runner.services is None or body.responder not in runner.services.responders:
        raise HTTPException(503, "Runner integrations are not configured")
    try:
        run_id = await runner.start(body.spec_id, user_id, body.responder, body.seed)
    except run_lock.EnvironmentBusy:
        raise HTTPException(409, "The environment is reserved") from None
    except (run_lock.ScenarioUnavailable, ValidationError):
        raise HTTPException(404, "Scenario is unavailable") from None
    return RunId(id=run_id)


async def status_for(run_id: int, user_id: str, runner: ScenarioRunner, stop: bool) -> RunState:
    if not 0 < run_id <= 2147483647:
        raise HTTPException(404, "Run not found")
    value = await run_in_threadpool(run_lock.state, run_id, user_id, runner.owner, stop=stop)
    if value is None:
        raise HTTPException(404, "Run not found")
    return RunState.model_validate(value)


@router.get("/active")
async def get_active_run(user_id: UserId, response: Response) -> RunId | None:
    response.headers["Cache-Control"] = "no-store"
    run_id = await run_in_threadpool(run_lock.active_run_id, user_id)
    return RunId(id=run_id) if run_id is not None else None


@router.get("/{run_id}")
async def get_run(run_id: int, user_id: UserId, runner: Runner) -> RunState:
    return await status_for(run_id, user_id, runner, False)


@router.post("/{run_id}/stop", responses={202: {"model": RunState}})
async def stop_run(run_id: int, user_id: UserId, runner: Runner, response: Response) -> RunState:
    state = await status_for(run_id, user_id, runner, True)
    if state.phase in {"stopping", "cleaning"}:
        response.status_code = 202
    return state
