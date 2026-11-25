import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel

from app.api import actions, events_sse, ingest, scenarios
from app.api.ingest import TelemetryRuntime


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    runtime = TelemetryRuntime()
    app.state.telemetry = runtime
    cleanup = asyncio.create_task(runtime.cleanup())
    try:
        yield
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        runtime.bus.close()


app = FastAPI(lifespan=lifespan)
app.include_router(actions.router)
app.include_router(ingest.router)
app.include_router(events_sse.router)
app.include_router(scenarios.router)


class HealthResponse(BaseModel):
    status: Literal["ok"]



@app.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
