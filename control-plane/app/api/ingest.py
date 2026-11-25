import asyncio
import logging
import math
import os
from secrets import compare_digest
from typing import Annotated, Self

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.bus.alert_detector import AlertDetector
from app.bus.event_bus import EventBus
from app.bus.events import Metric, TelemetryEvent, TelemetryIn
from app.db.models import Run, RunStatus, Telemetry, TelemetryKind
from app.db.session import SessionLocal

router = APIRouter(tags=["telemetry"])
bearer = HTTPBearer(auto_error=False)
MAX_BODY_BYTES = 16_384
log = logging.getLogger(__name__)


class IngestPayload(TelemetryIn):
    @model_validator(mode="after")
    def validate_metric_units(self) -> Self:
        if isinstance(self.data, Metric):
            if self.data.name == "checkout_error_rate" and self.data.value > 1:
                raise ValueError("checkout_error_rate must be a fraction between 0 and 1")
        return self


def require_service_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    expected = os.environ.get("TELEMETRY_SERVICE_TOKEN")
    if not expected:
        raise HTTPException(503, "Telemetry ingest is unavailable")
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), expected.encode()
    ):
        raise HTTPException(401, "Invalid service token", headers={"WWW-Authenticate": "Bearer"})


def persist(payload: TelemetryIn) -> TelemetryEvent:
    with SessionLocal.begin() as db:
        run = db.get(Run, payload.run_id, with_for_update=True)
        if run is None:
            raise HTTPException(404, "Run not found")
        if run.status != RunStatus.running:
            raise HTTPException(409, "Run is no longer active")
        row = Telemetry(
            run_id=payload.run_id,
            service=payload.service,
            kind=TelemetryKind(payload.data.kind),
            data=payload.data.model_dump(exclude={"kind"}),
        )
        db.add(row)
        db.flush()
        event = TelemetryEvent(
            **payload.model_dump(exclude={"data"}),
            data=payload.data,
            id=row.id,
            recorded_at=row.recorded_at,
        )
    return event


def active_runs(run_ids: tuple[int, ...]) -> set[int]:
    with SessionLocal() as db:
        return set(
            db.scalars(select(Run.id).where(Run.id.in_(run_ids), Run.status == RunStatus.running))
        )


class TelemetryRuntime:
    def __init__(self) -> None:
        error_rate = float(os.environ.get("CHECKOUT_ERROR_RATE_THRESHOLD", "0.05"))
        latency = float(os.environ.get("CHECKOUT_P95_LATENCY_THRESHOLD_MS", "1000"))
        if not 0 <= error_rate <= 1 or not math.isfinite(latency) or latency < 0:
            raise ValueError("Invalid checkout alert thresholds")
        self.bus = EventBus()
        self.detector = AlertDetector(
            {"checkout_error_rate": error_rate, "checkout_p95_latency_ms": latency}
        )
        # Fixed lock stripes bound memory while preserving ordering for each run.
        self.locks = tuple(asyncio.Lock() for _ in range(64))

    async def ingest(self, payload: TelemetryIn) -> None:
        async with self.locks[payload.run_id % len(self.locks)]:
            try:
                event = await run_in_threadpool(persist, payload)
            except HTTPException as exc:
                if exc.status_code in (404, 409):
                    self.detector.end_run(payload.run_id)
                raise
            self.bus.publish(event)
            alert = self.detector.observe(event)
            if alert is not None:
                self.bus.publish(alert)

    async def cleanup(self) -> None:
        while True:
            await asyncio.sleep(30)
            candidates = self.detector.tracked_runs()
            if not candidates:
                continue
            try:
                active = await run_in_threadpool(active_runs, tuple(candidates))
            except SQLAlchemyError:
                log.warning("Could not check for ended telemetry runs")
                continue
            for run_id in candidates - active:
                self.detector.end_run(run_id)


@router.post(
    "/ingest",
    status_code=204,
    dependencies=[Depends(require_service_token)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": IngestPayload.model_json_schema(
                        ref_template="#/paths/~1ingest/post/requestBody/content/application~1json/schema/$defs/{model}"
                    )
                }
            },
        }
    },
)
async def ingest(request: Request) -> None:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413, "Telemetry payload is too large")
        body.extend(chunk)

    try:
        payload = IngestPayload.model_validate_json(body)
    except ValidationError:
        # Avoid reflecting submitted logs or unauthorized fields into the response.
        raise HTTPException(422, "Invalid telemetry payload") from None

    runtime: TelemetryRuntime = request.app.state.telemetry
    await runtime.ingest(payload)
