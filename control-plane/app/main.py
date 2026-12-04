import asyncio
import json
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.api import (
    actions,
    benchmarks,
    diagnosis,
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
from app.config import CORS_ORIGINS, FAULT_LEAD_IN_SECONDS, RECOVERY_SETTLE_SECONDS
from app.runner.runner import ScenarioRunner
from app.runner.runtime import production_services

log = logging.getLogger(__name__)


class _CloudLogFormatter(logging.Formatter):
    """One JSON line per record; Cloud Run reads ``severity`` from JSON on stdout."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)
        return json.dumps({"severity": record.levelname, "logger": record.name, "message": message})


# Uvicorn only configures its own loggers. Without a handler, app.* records (LLM call
# lines, failures) fell through to Python's last-resort stderr output without a severity.
_app_log = logging.getLogger("app")
if not _app_log.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(_CloudLogFormatter())
    _app_log.addHandler(_handler)
    _app_log.setLevel(logging.INFO)


async def _close_after_runner(runner: ScenarioRunner, stack: AsyncExitStack) -> None:
    while tasks := runner.active_tasks():
        await asyncio.wait(tasks)
    try:
        await stack.aclose()
    except Exception:
        log.exception("Could not close Runner services")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    runtime = TelemetryRuntime()
    app.state.telemetry = runtime
    try:
        async with AsyncExitStack() as stack:
            injected = getattr(app.state, "runner_services", None)
            services = (
                injected
                if injected is not None
                else await stack.enter_async_context(production_services())
            )
            previous_gate = getattr(app.state, "gate", None)
            runner = ScenarioRunner(
                runtime.bus, services, lead_in=FAULT_LEAD_IN_SECONDS, settle=RECOVERY_SETTLE_SECONDS
            )
            app.state.runner = runner
            app.state.benchmark_runner = BenchmarkRunner(runner)
            if services is not None:
                app.state.runner_services = services
                app.state.gate = services.gate
            try:
                yield
            finally:
                await runner.shutdown()
                if services is not None and injected is None:
                    del app.state.runner_services
                    if runner.active_tasks():
                        app.state.runner_cleanup = asyncio.create_task(
                            _close_after_runner(runner, stack.pop_all())
                        )
                if services is not None:
                    if previous_gate is None:
                        del app.state.gate
                    else:
                        app.state.gate = previous_gate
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
app.include_router(benchmarks.router)
app.include_router(environment.router)
app.include_router(scenarios.router)
app.include_router(runs.router)
app.include_router(run_progress.router)
app.include_router(run_reports.router)
app.include_router(diagnosis.router)
app.include_router(postmortems.router)
app.include_router(ingest.router)
app.include_router(events_sse.router)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@app.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
