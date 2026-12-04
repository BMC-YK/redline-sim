import asyncio
import math
import os
from secrets import compare_digest
from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError, model_validator
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.bus.alert_detector import AlertDetector
from app.bus.event_bus import EventBus
from app.bus.events import AlertEvent, Metric, TelemetryEvent, TelemetryIn
from app.db.models import Run, RunStatus, Telemetry, TelemetryKind
from app.db.session import SessionLocal

router = APIRouter(tags=["telemetry"])
bearer = HTTPBearer(auto_error=False)
MAX_BODY_BYTES = 16_384


class IngestPayload(TelemetryIn):
    @model_validator(mode="before")
    @classmethod
    def reject_nul(cls, value: Any) -> Any:
        def check(item: Any) -> None:
            if isinstance(item, str) and "\x00" in item:
                raise ValueError("Telemetry must not contain NUL characters")
            if isinstance(item, dict):
                for key, child in item.items():
                    check(key)
                    check(child)
            elif isinstance(item, (list, tuple)):
                for child in item:
                    check(child)

        check(value)
        return value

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


def persist(
    payload: TelemetryIn, detector: AlertDetector
) -> tuple[TelemetryEvent, AlertEvent | None]:
    with SessionLocal.begin() as db:
        run = db.get(Run, payload.run_id, with_for_update=True)
        if run is None:
            raise HTTPException(404, "Run not found")
        if run.status != RunStatus.running:
            raise HTTPException(409, "Run is no longer active")
        previous_value = None
        if isinstance(payload.data, Metric):
            previous = db.scalar(
                select(Telemetry.data)
                .where(
                    Telemetry.run_id == payload.run_id,
                    Telemetry.service == payload.service,
                    Telemetry.kind == TelemetryKind.metric,
                    Telemetry.data["name"].astext == payload.data.name,
                )
                .order_by(Telemetry.id.desc())
                .limit(1)
            )
            if previous is not None:
                previous_value = previous["value"]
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
        alert = detector.observe(event, previous_value)
        if alert is not None:
            row.alert_threshold = alert.threshold
    return event, alert


class TelemetryRuntime:
    def __init__(self) -> None:
        error_rate = float(os.environ.get("CHECKOUT_ERROR_RATE_THRESHOLD", "0.05"))
        latency = float(os.environ.get("CHECKOUT_P95_LATENCY_THRESHOLD_MS", "1000"))
        # Inventory is capped at 256 MB and warns above 80% (about 205 MB); F3's leak crosses
        # this well before the crash, so memory alerts on its own (FR-05).
        memory = float(os.environ.get("MEMORY_THRESHOLD_MB", "200"))
        if not 0 <= error_rate <= 1 or not math.isfinite(latency) or latency < 0:
            raise ValueError("Invalid checkout alert thresholds")
        if not math.isfinite(memory) or memory <= 0:
            raise ValueError("Invalid memory alert threshold")
        self.bus = EventBus()
        self.detector = AlertDetector(
            {
                "checkout_error_rate": error_rate,
                "checkout_p95_latency_ms": latency,
                "memory_mb": memory,
            }
        )
        # Fixed lock stripes bound memory while preserving ordering for each run.
        self.locks = tuple(asyncio.Lock() for _ in range(64))

    async def ingest(self, payload: TelemetryIn) -> None:
        async with self.locks[payload.run_id % len(self.locks)]:
            event, alert = await run_in_threadpool(persist, payload, self.detector)
            self.bus.publish(event)
            if alert is not None:
                self.bus.publish(alert)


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
