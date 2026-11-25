import asyncio
from datetime import UTC, datetime

import pytest
from starlette.types import Message

from app.api import events_sse
from app.bus.alert_detector import AlertDetector
from app.bus.event_bus import EventBus
from app.bus.events import Metric, TelemetryEvent
from app.db.models import RunStatus


def sample(value: float, run_id: int = 1) -> TelemetryEvent:
    return TelemetryEvent(
        id=7,
        run_id=run_id,
        service="orders",
        recorded_at=datetime.now(UTC),
        data=Metric(kind="metric", name="checkout_error_rate", value=value),
    )


def test_detector_alerts_once_until_recovery_and_keeps_runs_separate() -> None:
    detector = AlertDetector({"checkout_error_rate": 0.05, "checkout_p95_latency_ms": 1000})
    assert detector.observe(sample(0.05)) is None
    alert = detector.observe(sample(0.06))
    assert alert is not None and alert.telemetry_id == 7
    assert detector.observe(sample(0.09)) is None
    assert detector.observe(sample(0.09, run_id=2)) is not None
    assert detector.observe(sample(0.05)) is None
    assert detector.observe(sample(0.09)) is not None
    detector.end_run(1)
    assert detector.tracked_runs() == {2}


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


def test_sse_heartbeat_delivery_and_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_sse, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(events_sse, "owned_run_status", lambda *_: RunStatus.running)

    async def verify() -> None:
        bus = EventBus()
        frames = events_sse.stream(bus, 1, "owner")
        assert await anext(frames) == ": connected\n\n"
        assert await anext(frames) == ": heartbeat\n\n"
        bus.publish(sample(0.1))
        assert (await anext(frames)).startswith("event: telemetry\ndata:")
        bus.close()
        with pytest.raises(StopAsyncIteration):
            await anext(frames)

    asyncio.run(verify())


def test_sse_ends_after_run_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_sse, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(events_sse, "owned_run_status", lambda *_: RunStatus.stopped)

    async def verify() -> None:
        frames = events_sse.stream(EventBus(), 1, "owner")
        assert await anext(frames) == ": connected\n\n"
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
