import asyncio
import json
from datetime import UTC, datetime

import pytest
from starlette.types import Message

from app.api import events_sse
from app.api.ingest import IngestPayload
from app.bus.alert_detector import AlertDetector, build_alert
from app.bus.event_bus import EventBus
from app.bus.events import Metric, TelemetryEvent
from app.db.models import RunStatus
from app.decoys.registry import DecoyRegistry


def sample(value: float, run_id: int = 1) -> TelemetryEvent:
    return TelemetryEvent(
        id=7,
        run_id=run_id,
        service="orders",
        recorded_at=datetime.now(UTC),
        data=Metric(kind="metric", name="checkout_error_rate", value=value),
    )


def test_detector_alerts_on_threshold_crossings() -> None:
    detector = AlertDetector({"checkout_error_rate": 0.05, "checkout_p95_latency_ms": 1000})
    assert detector.observe(sample(0.05), None) is None
    alert = detector.observe(sample(0.06), 0.05)
    assert alert is not None and alert.telemetry_id == 7
    assert detector.observe(sample(0.09), 0.06) is None
    assert detector.observe(sample(0.09, run_id=2), None) is not None
    assert detector.observe(sample(0.05), 0.09) is None
    assert detector.observe(sample(0.09), 0.05) is not None


@pytest.mark.parametrize(
    ("name", "value"), [("request_count", 15), ("error_count", 3), ("memory_mb", 87.5)]
)
def test_count_and_memory_metrics_are_accepted_and_never_alert(name: str, value: float) -> None:
    data = {"kind": "metric", "name": name, "value": value}
    payload = IngestPayload.model_validate_json(
        json.dumps({"run_id": 1, "service": "orders", "data": data})
    )
    event = TelemetryEvent(
        **payload.model_dump(exclude={"data"}),
        data=payload.data,
        id=7,
        recorded_at=datetime.now(UTC),
    )
    detector = AlertDetector({"checkout_error_rate": 0.05, "checkout_p95_latency_ms": 1000})
    assert detector.observe(event, None) is None


def test_alert_title_is_the_default_unless_d4_is_active() -> None:
    decoys = DecoyRegistry()
    alert = build_alert(sample(0.09, run_id=4), 0.05, decoys)
    assert alert.message == "checkout_error_rate above 0.05 on orders"

    decoys.apply("rl28:4:1:apply", "Disk full on inventory")
    assert build_alert(sample(0.09, run_id=4), 0.05, decoys).message == "Disk full on inventory"
    assert build_alert(sample(0.09, run_id=5), 0.05, decoys).message == (
        "checkout_error_rate above 0.05 on orders"  # other runs are unaffected
    )


def test_bus_disconnects_slow_subscriber_and_isolates_runs() -> None:
    bus = EventBus()
    with bus.subscribe(1, capacity=1) as slow, bus.subscribe(1) as fast, bus.subscribe(2) as other:
        event = sample(0.1)
        bus.publish(event)
        bus.publish(event)
        assert slow.get_nowait() is None
        assert fast.get_nowait() == event
        assert fast.get_nowait() == event
        assert other.empty()
        bus.close()
        assert fast.get_nowait() is None
        assert other.get_nowait() is None


def test_a_filtered_subscriber_only_gets_its_types_and_others_still_get_everything() -> None:
    bus = EventBus()
    alert = build_alert(sample(0.09), 0.05, DecoyRegistry())
    with bus.subscribe(1, capacity=1, types={"alert"}) as alerts, bus.subscribe(1) as everything:
        for _ in range(5):  # telemetry never fills the filtered queue
            bus.publish(sample(0.01))
        bus.publish(alert)
        assert alerts.get_nowait() == alert and alerts.empty()
        assert everything.qsize() == 6


def test_sse_heartbeat_delivery_and_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_sse, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(events_sse, "owned_run_status", lambda *_: RunStatus.running)
    pending: list[tuple[events_sse.Cursor, TelemetryEvent]] = []
    monkeypatch.setattr(
        events_sse,
        "replay_batch",
        lambda _run_id, cursor: pending if cursor == events_sse.START else [],
    )

    async def verify() -> None:
        bus = EventBus()
        frames = events_sse.stream(bus, 1, "owner")
        assert await anext(frames) == ": connected\n\n"
        assert (await anext(frames)).startswith("event: caught-up")
        assert await anext(frames) == ": heartbeat\n\n"
        pending.append(((7, 0, 0, 0, 0), sample(0.1)))
        bus.publish(sample(0.1))
        assert (await anext(frames)).startswith("id: 1:7:0:0:0:0\nevent: telemetry\ndata:")
        bus.close()
        with pytest.raises(StopAsyncIteration):
            await anext(frames)

    asyncio.run(verify())


def test_sse_ends_after_run_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_sse, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(events_sse, "owned_run_status", lambda *_: RunStatus.stopped)
    monkeypatch.setattr(events_sse, "replay_batch", lambda *_: [])

    async def verify() -> None:
        frames = events_sse.stream(EventBus(), 1, "owner")
        assert await anext(frames) == ": connected\n\n"
        assert (await anext(frames)).startswith("event: caught-up")
        assert (await anext(frames)).startswith("event: run-ended\n")
        with pytest.raises(StopAsyncIteration):
            await anext(frames)

    asyncio.run(verify())


def test_blocked_sse_send_closes_subscription(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_sse, "SEND_TIMEOUT_SECONDS", 0.01)

    async def verify() -> None:
        frames = events_sse.stream(EventBus(), 1, "owner")
        response = events_sse.EventStreamResponse(frames)

        async def blocked_send(message: Message) -> None:
            if message["type"] == "http.response.body":
                await asyncio.Future()

        await asyncio.wait_for(response.stream_response(blocked_send), timeout=1)
        with pytest.raises(StopAsyncIteration):
            await anext(frames)

    asyncio.run(verify())
