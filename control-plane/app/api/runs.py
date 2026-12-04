from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.auth import current_user_id
from app.db.models import (
    ApprovalPolicy,
    Difficulty,
    Responder,
    Run,
    RunMode,
    RunStatus,
    ScenarioSpec,
    Score,
)
from app.db.session import get_db
from app.runner import run_lock
from app.runner.runner import RunnerUnavailable, ScenarioRunner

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
    title: str
    responder: Responder
    # Alert thresholds by metric, for the Live Console's health colors. Not run-specific.
    alert_thresholds: dict[str, float] = {}
    # The trainee's own saved diagnosis, so a reloaded console shows it. Never its grade.
    diagnosis: str | None = None


def get_runner(request: Request) -> ScenarioRunner:
    return request.app.state.runner


Runner = Annotated[ScenarioRunner, Depends(get_runner)]


@router.post("", status_code=201)
async def start(body: StartRun, user_id: UserId, runner: Runner) -> RunId:
    try:
        # The runbook bot has no reasoning to review, so its fixes are approved automatically.
        policy = (
            ApprovalPolicy.auto if body.responder is Responder.runbook else ApprovalPolicy.manual
        )
        run_id = await runner.start(
            body.spec_id, user_id, body.responder, body.seed, approval_policy=policy
        )
    except RunnerUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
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


class HistoryScenario(BaseModel):
    id: int
    title: str


class HistoryRun(BaseModel):
    id: int
    scenario: HistoryScenario
    responder: Responder
    mode: RunMode
    status: RunStatus
    ended_at: datetime
    difficulty: Difficulty
    responder_score: float | None
    trainee_score: float | None


class HistorySummary(BaseModel):
    total: int
    training: int
    benchmark: int
    recovered: int
    average_trainee_score: float | None
    average_mitigation_seconds: float | None


class RunHistory(BaseModel):
    runs: list[HistoryRun]
    scenarios: list[HistoryScenario]
    has_more: bool
    summary: HistorySummary


@router.get("")
def list_runs(
    user_id: UserId,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    spec_id: Annotated[int | None, Query(gt=0, le=2147483647)] = None,
    responder: Responder | None = None,
    mode: RunMode | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
) -> RunHistory:
    completed = (
        Run.created_by == user_id,
        Run.status != RunStatus.running,
        Run.ended_at.is_not(None),
    )
    filters = list(completed)
    if spec_id is not None:
        filters.append(Run.spec_id == spec_id)
    if responder is not None:
        filters.append(Run.responder == responder)
    if mode is not None:
        filters.append(Run.mode == mode)

    rows = db.execute(
        select(Run, ScenarioSpec.title, ScenarioSpec.difficulty, Score)
        .join(ScenarioSpec, ScenarioSpec.id == Run.spec_id)
        .outerjoin(Score, Score.run_id == Run.id)
        .where(*filters)
        .order_by(Run.ended_at.desc(), Run.id.desc())
        .offset(offset)
        .limit(limit + 1)
    ).all()
    history = []
    for run, title, difficulty, score in rows[:limit]:
        assert run.ended_at is not None
        history.append(
            HistoryRun(
                id=run.id,
                scenario=HistoryScenario(id=run.spec_id, title=title),
                responder=run.responder,
                mode=run.mode,
                status=run.status,
                ended_at=run.ended_at,
                difficulty=difficulty,
                responder_score=score.responder_score if score is not None else None,
                trainee_score=(
                    score.trainee_score
                    if score is not None and run.mode == RunMode.training
                    else None
                ),
            )
        )
    options = db.execute(
        select(ScenarioSpec.id, ScenarioSpec.title)
        .join(Run, Run.spec_id == ScenarioSpec.id)
        .where(*completed)
        .distinct()
        .order_by(ScenarioSpec.title, ScenarioSpec.id)
    )
    summary = (
        db.execute(
            select(
                func.count().label("total"),
                func.count().filter(Run.mode == RunMode.training).label("training"),
                func.count().filter(Run.mode == RunMode.benchmark).label("benchmark"),
                func.count().filter(Run.status == RunStatus.recovered).label("recovered"),
                func.avg(Score.trainee_score)
                .filter(Run.mode == RunMode.training)
                .label("average_trainee_score"),
                func.avg(Score.time_to_mitigate_s)
                .filter(Run.status == RunStatus.recovered)
                .label("average_mitigation_seconds"),
            )
            .select_from(Run)
            .outerjoin(Score, Score.run_id == Run.id)
            .where(*completed)
        )
        .mappings()
        .one()
    )
    response.headers["Cache-Control"] = "no-store"
    return RunHistory(
        runs=history,
        scenarios=[HistoryScenario(id=ident, title=title) for ident, title in options],
        has_more=len(rows) > limit,
        summary=HistorySummary.model_validate(summary),
    )


@router.get("/responders")
async def available_responders(_user_id: UserId, runner: Runner) -> list[Responder]:
    """The responders that can start a run here. The AI ones need a working OpenAI key."""
    services = runner.services
    return [] if services is None else [r for r in Responder if r in services.responders]


@router.get("/active")
async def get_active_run(user_id: UserId, response: Response) -> RunId | None:
    response.headers["Cache-Control"] = "no-store"
    run_id = await run_in_threadpool(run_lock.active_run_id, user_id)
    return RunId(id=run_id) if run_id is not None else None


@router.get("/{run_id}")
async def get_run(run_id: int, user_id: UserId, runner: Runner, request: Request) -> RunState:
    state = await status_for(run_id, user_id, runner, False)
    telemetry = getattr(request.app.state, "telemetry", None)
    if telemetry is not None:
        state.alert_thresholds = dict(telemetry.detector.thresholds)
    return state


@router.post("/{run_id}/stop", responses={202: {"model": RunState}})
async def stop_run(run_id: int, user_id: UserId, runner: Runner, response: Response) -> RunState:
    state = await status_for(run_id, user_id, runner, True)
    if state.phase in {"stopping", "cleaning"}:
        response.status_code = 202
    return state
