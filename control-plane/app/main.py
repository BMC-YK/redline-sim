from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel

from app.api import actions, events_sse, ingest, runs, scenarios
from app.api.ingest import TelemetryRuntime
from app.runner.runner import ScenarioRunner


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    runtime = TelemetryRuntime()
    app.state.telemetry = runtime
    services = getattr(app.state, "runner_services", None)
    runner = ScenarioRunner(runtime.bus, services)
    app.state.runner = runner
    if services is not None:
        app.state.gate = services.gate
    try:
        yield
    finally:
        await runner.shutdown()
        runtime.bus.close()


app = FastAPI(lifespan=lifespan)
app.include_router(actions.router)
app.include_router(scenarios.router)
app.include_router(runs.router)
app.include_router(ingest.router)
app.include_router(events_sse.router)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@app.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
