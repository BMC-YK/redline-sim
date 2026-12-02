from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, with_config
from typing_extensions import TypedDict

Service = Literal["storefront", "orders", "inventory"]
MetricName = Literal[
    "checkout_error_rate", "checkout_p95_latency_ms", "request_count", "error_count", "memory_mb"
]
LogLevel = Literal["debug", "info", "warning", "error"]
LogMessage = Annotated[str, StringConstraints(min_length=1, max_length=1000, pattern=r"^[^\x00]+$")]


class EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Metric(EventModel):
    kind: Literal["metric"]
    name: MetricName
    value: Annotated[FiniteFloat, Field(ge=0)]


class Deployment(EventModel):
    kind: Literal["deploy"]
    version: Annotated[str, StringConstraints(min_length=1, max_length=200)]


@with_config(ConfigDict(extra="forbid", strict=True))
class ConfigValues(TypedDict, total=False):
    pool_size: Annotated[int, Field(ge=1)]
    timeout_ms: Annotated[int, Field(ge=0)]
    fallback_enabled: bool
    fallback: bool


class ConfigSnapshot(EventModel):
    kind: Literal["config"]
    values: ConfigValues


class Log(EventModel):
    kind: Literal["log"]
    level: LogLevel
    message: LogMessage
    context: Annotated[Deployment | ConfigSnapshot, Field(discriminator="kind")] | None = None


class TelemetryIn(EventModel):
    run_id: Annotated[int, Field(gt=0, le=2147483647)]
    service: Service
    data: Annotated[Metric | Log, Field(discriminator="kind")]


class TelemetryEvent(TelemetryIn):
    type: Literal["telemetry"] = "telemetry"
    id: int
    recorded_at: datetime


class AlertEvent(EventModel):
    type: Literal["alert"] = "alert"
    run_id: int
    service: Service
    telemetry_id: int
    metric: MetricName
    value: float
    threshold: float
    recorded_at: datetime
    # The alert's title. D4 (misleading alert) replaces it with a plausible wrong source.
    message: str | None = None


type Event = TelemetryEvent | AlertEvent
