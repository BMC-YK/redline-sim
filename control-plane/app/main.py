import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.api import (
    actions,
    benchmarks,
    environment,
    events_sse,
    ingest,
    postmortems,
    run_progress,
    run_reports,
    runs,
    scenarios,
)
from app.api.ingest import TelemetryRuntime
from app.benchmark.benchmark_runner import BenchmarkRunner
from app.config import CORS_ORIGINS
from app.db.session import SessionLocal
from app.gate.approval_gate import auto_deny_loop
from app.runner.runner import ScenarioRunner


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    runtime = TelemetryRuntime()
    app.state.telemetry = runtime
    services = getattr(app.state, "runner_services", None)
    runner = ScenarioRunner(runtime.bus, services)
    app.state.runner = runner
    app.state.benchmark_runner = BenchmarkRunner(runner)
    auto_deny = None
    if services is not None:
        app.state.gate = services.gate
        # Deny high-risk actions nobody decided within APPROVAL_TIMEOUT_SECONDS (RL-29).
        auto_deny = asyncio.create_task(auto_deny_loop(services.gate, SessionLocal))
    try:
        yield
    finally:
        if auto_deny is not None:
            auto_deny.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await auto_deny
        await runner.shutdown()
        runtime.bus.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
)
app.include_router(actions.router)
app.include_router(benchmarks.router)
app.include_router(environment.router)
app.include_router(scenarios.router)
app.include_router(runs.router)
app.include_router(run_progress.router)
app.include_router(run_reports.router)
app.include_router(postmortems.router)
app.include_router(ingest.router)
app.include_router(events_sse.router)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@app.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
