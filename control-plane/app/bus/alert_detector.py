from collections.abc import Mapping

from app.bus.events import AlertEvent, Metric, MetricName, TelemetryEvent


def build_alert(event: TelemetryEvent, threshold: float) -> AlertEvent:
    metric = event.data
    if not isinstance(metric, Metric):
        raise ValueError("Only metric events can trigger alerts")
    return AlertEvent(
        run_id=event.run_id,
        service=event.service,
        telemetry_id=event.id,
        metric=metric.name,
        value=metric.value,
        threshold=threshold,
        recorded_at=event.recorded_at,
    )


class AlertDetector:
    def __init__(self, thresholds: Mapping[MetricName, float]) -> None:
        self._thresholds = thresholds

    def observe(self, event: TelemetryEvent, previous_value: float | None) -> AlertEvent | None:
        metric = event.data
        if not isinstance(metric, Metric):
            return None
        threshold = self._thresholds.get(metric.name)
        if threshold is None:
            return None  # only metrics with a configured threshold can alert
        if metric.value <= threshold or (previous_value is not None and previous_value > threshold):
            return None
        return build_alert(event, threshold)
