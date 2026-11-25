from collections.abc import Mapping

from app.bus.events import AlertEvent, Metric, MetricName, Service, TelemetryEvent


class AlertDetector:
    def __init__(self, thresholds: Mapping[MetricName, float]) -> None:
        self._thresholds = thresholds
        self._breaches: dict[int, set[tuple[Service, MetricName]]] = {}

    def observe(self, event: TelemetryEvent) -> AlertEvent | None:
        metric = event.data
        if not isinstance(metric, Metric):
            return None

        key = (event.service, metric.name)
        threshold = self._thresholds[metric.name]
        breaches = self._breaches.get(event.run_id)
        if metric.value <= threshold:
            if breaches is not None:
                breaches.discard(key)
                if not breaches:
                    self.end_run(event.run_id)
            return None
        if breaches is not None and key in breaches:
            return None
        self._breaches.setdefault(event.run_id, set()).add(key)
        return AlertEvent(
            run_id=event.run_id,
            service=event.service,
            telemetry_id=event.id,
            metric=metric.name,
            value=metric.value,
            threshold=threshold,
            recorded_at=event.recorded_at,
        )

    def end_run(self, run_id: int) -> None:
        self._breaches.pop(run_id, None)

    def tracked_runs(self) -> set[int]:
        return set(self._breaches)
