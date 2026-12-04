# POST /benchmarks: start an unattended sweep of specs x responders x
# repeats. GET /benchmarks: list the caller's benchmarks with each drill's
# raw per-run results.

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.auth import current_user_id
from app.benchmark.benchmark_runner import BenchmarkRunner
from app.db.models import Benchmark, BenchmarkStatus, Responder, Run, ScenarioSpec, Score
from app.db.session import SessionLocal

router = APIRouter(prefix="/benchmarks", tags=["benchmarks"])
UserId = Annotated[str, Depends(current_user_id)]
PositiveId = Annotated[int, Field(strict=True, gt=0, le=2147483647)]


class StartBenchmark(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec_ids: Annotated[list[PositiveId], Field(min_length=1)]
    responders: Annotated[list[Responder], Field(min_length=1)]
    repeats: Annotated[int, Field(strict=True, ge=1, le=100)]


class RunResult(BaseModel):
    run_id: int
    spec_id: int
    responder: Responder
    seed: int
    status: str
    recovered: bool | None
    responder_score: float | None
    r_diagnosis_correct: bool | None
    decoys_followed: int | None
    wasted_fixes: int | None
    time_to_detect_s: float | None
    time_to_mitigate_s: float | None
    cost_usd: Decimal | None


class BenchmarkOut(BaseModel):
    id: int
    status: BenchmarkStatus
    spec_ids: list[int]
    responders: list[Responder]
    repeats: int
    runs: list[RunResult]


def get_benchmark_runner(request: Request) -> BenchmarkRunner:
    runner: BenchmarkRunner | None = getattr(request.app.state, "benchmark_runner", None)
    if runner is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "benchmark runner not configured")
    return runner


def _benchmark_out(db: Session, benchmark: Benchmark) -> BenchmarkOut:
    rows = db.execute(
        select(Run, Score)
        .outerjoin(Score, Score.run_id == Run.id)
        .where(Run.benchmark_id == benchmark.id)
        .order_by(Run.id)
    )
    runs = [
        RunResult(
            run_id=run.id,
            spec_id=run.spec_id,
            responder=run.responder,
            seed=run.seed,
            status=run.status.value,
            recovered=score.recovered if score is not None else None,
            responder_score=score.responder_score if score is not None else None,
            r_diagnosis_correct=score.r_diagnosis_correct if score is not None else None,
            decoys_followed=score.decoys_followed if score is not None else None,
            wasted_fixes=score.wasted_fixes if score is not None else None,
            time_to_detect_s=score.time_to_detect_s if score is not None else None,
            time_to_mitigate_s=score.time_to_mitigate_s if score is not None else None,
            cost_usd=score.cost_usd if score is not None else None,
        )
        for run, score in rows
    ]
    return BenchmarkOut(
        id=benchmark.id,
        status=benchmark.status,
        spec_ids=benchmark.spec_ids,
        responders=benchmark.responders,
        repeats=benchmark.repeats,
        runs=runs,
    )


# Returns None if one or more specs are unavailable, so the endpoint can
# 404 without creating a Benchmark row.
def _create_benchmark(user_id: str, body: StartBenchmark) -> BenchmarkOut | None:
    with SessionLocal.begin() as db:
        available = set(
            db.scalars(
                select(ScenarioSpec.id).where(
                    ScenarioSpec.id.in_(body.spec_ids), ScenarioSpec.validated.is_(True)
                )
            )
        )
        if available != set(body.spec_ids):
            return None
        benchmark = Benchmark(
            created_by=user_id,
            spec_ids=body.spec_ids,
            responders=body.responders,
            repeats=body.repeats,
        )
        db.add(benchmark)
        db.flush()
        return _benchmark_out(db, benchmark)


def _list_benchmarks(user_id: str) -> list[BenchmarkOut]:
    with SessionLocal() as db:
        benchmarks = db.scalars(
            select(Benchmark).where(Benchmark.created_by == user_id).order_by(Benchmark.id)
        )
        return [_benchmark_out(db, benchmark) for benchmark in benchmarks]


@router.post("", status_code=status.HTTP_201_CREATED)
async def start_benchmark(
    body: StartBenchmark,
    user_id: UserId,
    benchmark_runner: Annotated[BenchmarkRunner, Depends(get_benchmark_runner)],
) -> BenchmarkOut:
    result = await run_in_threadpool(_create_benchmark, user_id, body)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "one or more specs are unavailable")
    benchmark_runner.launch(result.id, user_id)
    return result


@router.get("")
async def list_benchmarks(user_id: UserId) -> list[BenchmarkOut]:
    return await run_in_threadpool(_list_benchmarks, user_id)
