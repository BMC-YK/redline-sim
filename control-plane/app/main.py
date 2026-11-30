from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.api import actions, events_sse, ingest, scenarios
from app.api.ingest import TelemetryRuntime
from app.config import CORS_ORIGINS


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    runtime = TelemetryRuntime()
    app.state.telemetry = runtime
    try:
        yield
    finally:
        runtime.bus.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
)
app.include_router(actions.router)
app.include_router(scenarios.router)
app.include_router(ingest.router)
app.include_router(events_sse.router)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@app.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
