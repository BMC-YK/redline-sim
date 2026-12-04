from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI

from services.common.knobs import FixSpec, Knobs
from services.common.state_file import JsonStateFile
from services.common.telemetry import RunContext, Telemetry, TelemetryConfig, TelemetryMiddleware
from tests.helpers import ADMIN_HEADERS

INGEST_URL = "http://control-plane:8000/ingest"
METRIC_NAMES = [
    "checkout_error_rate",
    "checkout_p95_latency_ms",
    "request_count",
    "error_count",
    "memory_mb",
]


def make_telemetry(tmp_path: Path, url: str | None = None) -> Telemetry:
    config = TelemetryConfig(url=url, service_token="svc-token", interval_s=3600)
    run_context = RunContext(JsonStateFile(tmp_path / "rc.json"))
    return Telemetry("orders", config, run_context, checkout_route=("GET", "/boom"))


def metrics(events: list[dict[str, Any]]) -> dict[str, float]:
    return {e["data"]["name"]: e["data"]["value"] for e in events if e["data"]["kind"] == "metric"}


def logs(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e["data"] for e in events if e["data"]["kind"] == "log"]


def add_log(telemetry: Telemetry, level: int, message: str, name: str = "services.orders") -> None:
    telemetry.logs.handle(logging.LogRecord(name, level, __file__, 1, message, None, None))


@pytest.mark.asyncio
async def test_events_carry_the_run_id_from_a_running_service(
    orders_app: FastAPI, orders: httpx.AsyncClient
) -> None:
    telemetry: Telemetry = orders_app.state.runtime.telemetry
    assert (
        await orders.put("/admin/run-context", json={"run_id": 7}, headers=ADMIN_HEADERS)
    ).status_code == 200
    await orders.post("/orders", json={"items": [{"sku": "SKU-1001", "qty": 1}]})

    events = telemetry.build_events()
    assert all(set(e) == {"run_id", "service", "data"} for e in events)
    assert {(e["run_id"], e["service"]) for e in events} == {(7, "orders")}
    assert [e["data"]["name"] for e in events[:5]] == METRIC_NAMES  # metrics come first
    assert metrics(events)["request_count"] == 1
    sent = [log["message"] for log in logs(events)]
    assert not any(message.startswith("admin:") for message in sent)  # admin stays private
    assert not any("confirmed" in message for message in sent)  # per-order lines are DEBUG

    assert (await orders.delete("/admin/run-context", headers=ADMIN_HEADERS)).json() == {
        "run_id": None
    }
    add_log(telemetry, logging.INFO, "after the run")
    assert {e["run_id"] for e in telemetry.build_events()} == {None}


@pytest.mark.asyncio
async def test_middleware_counts_5xx_as_errors_and_skips_health(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telemetry = make_telemetry(tmp_path)  # its checkout route is GET /boom
    app = FastAPI()
    app.add_middleware(TelemetryMiddleware, telemetry=telemetry)

    @app.get("/conflict", status_code=409)
    async def conflict() -> None:
        return None

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    @app.get("/health")
    async def health() -> None:
        return None

    @app.get("/slow")
    async def slow() -> None:
        await asyncio.sleep(1.05)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        with caplog.at_level(logging.WARNING):
            for path in ("/conflict", "/boom", "/health", "/slow"):
                await client.get(path)
    values = metrics(telemetry.build_events())
    assert (values["request_count"], values["error_count"]) == (3, 1)
    # checkout_* cover the checkout route only: /boom, its one request, failed
    assert values["checkout_error_rate"] == 1.0
    assert "slow response on GET /slow:" in caplog.text
    assert "unhandled error on GET /boom" in [r.getMessage() for r in caplog.records]


def test_window_without_requests_sends_logs_but_no_metrics(tmp_path: Path) -> None:
    telemetry = make_telemetry(tmp_path)
    add_log(telemetry, logging.INFO, "started")
    assert [e["data"] for e in telemetry.build_events()] == [
        {"kind": "log", "level": "info", "message": "started"}
    ]


def test_logs_are_capped_with_warnings_first_lowercased_and_truncated(tmp_path: Path) -> None:
    telemetry = make_telemetry(tmp_path)
    for i in range(18):
        add_log(telemetry, logging.INFO, f"info {i}")
    add_log(telemetry, logging.WARNING, "w" * 1500)
    for i in range(4):
        add_log(telemetry, logging.ERROR, f"error {i}")
    sent = logs(telemetry.build_events())
    assert len(sent) == 20
    assert [log["level"] for log in sent[:5]] == ["warning"] + ["error"] * 4
    assert sent[0]["message"] == "w" * 1000
    assert [log["message"] for log in sent[5:]] == [f"info {i}" for i in range(15)]


@pytest.mark.asyncio
async def test_stdout_fallback_when_no_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    telemetry = make_telemetry(tmp_path)
    telemetry.run_context.set(7)
    telemetry.record(12.5, error=False, checkout=True)
    await telemetry.send_once()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["data"]["name"] for e in events] == METRIC_NAMES
    assert {e["run_id"] for e in events} == {7}


@pytest.mark.asyncio
async def test_posts_one_event_each_with_bearer_token(tmp_path: Path) -> None:
    telemetry = make_telemetry(tmp_path, url=INGEST_URL)
    telemetry.run_context.set(7)
    telemetry.record(12.5, error=False, checkout=True)
    add_log(telemetry, logging.WARNING, "hello")
    with respx.mock() as mock:
        route = mock.post(INGEST_URL).mock(return_value=httpx.Response(204))
        await telemetry.send_once()
    assert route.call_count == 6
    assert {c.request.headers["Authorization"] for c in route.calls} == {"Bearer svc-token"}
    bodies = [json.loads(c.request.content) for c in route.calls]
    assert bodies[-1] == {
        "run_id": 7,
        "service": "orders",
        "data": {"kind": "log", "level": "warning", "message": "hello"},
    }
    await telemetry.stop()


@pytest.mark.asyncio
async def test_sends_nothing_while_no_run_is_set(tmp_path: Path) -> None:
    telemetry = make_telemetry(tmp_path, url=INGEST_URL)
    telemetry.record(12.5, error=False, checkout=True)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(INGEST_URL).mock(return_value=httpx.Response(204))
        await telemetry.send_once()
    assert route.call_count == 0
    await telemetry.stop()


@pytest.mark.asyncio
async def test_rejected_metric_is_skipped_without_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telemetry = make_telemetry(tmp_path, url=INGEST_URL)
    telemetry.run_context.set(7)
    telemetry.record(12.5, error=False, checkout=True)
    add_log(telemetry, logging.INFO, "hello")

    def ingest(request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["data"].get("name")
        return httpx.Response(422 if name == "memory_mb" else 204)

    with respx.mock() as mock, caplog.at_level(logging.WARNING):
        route = mock.post(INGEST_URL).mock(side_effect=ingest)
        await telemetry.send_once()
    assert route.call_count == 6  # nothing after the rejected metric was dropped
    assert "dropped" not in caplog.text
    await telemetry.stop()


@pytest.mark.asyncio
async def test_failure_warns_once_drops_the_window_and_stays_out_of_telemetry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telemetry = make_telemetry(tmp_path, url=INGEST_URL)
    await telemetry.start()  # attaches the log buffer to the root logger
    telemetry.run_context.set(7)
    telemetry.record(12.5, error=False, checkout=True)
    with respx.mock() as mock, caplog.at_level(logging.WARNING):
        route = mock.post(INGEST_URL).mock(side_effect=httpx.ConnectError("Connection refused"))
        await telemetry.send_once()  # must not raise
    assert route.call_count == 1
    assert caplog.text.count("rest of window dropped") == 1
    assert not telemetry.logs.records  # the warning is not queued for the next window
    await telemetry.stop()


def test_run_context_survives_restart_and_ignores_old_string_ids(tmp_path: Path) -> None:
    path = tmp_path / "state" / "orders-run-context.json"
    RunContext(JsonStateFile(path)).set(42)
    assert RunContext(JsonStateFile(path)).run_id == 42  # a new process reading the same file

    path.write_text(json.dumps({"run_id": "d069c1f2-uuid"}), encoding="utf-8")
    assert RunContext(JsonStateFile(path)).run_id is None


def test_admin_activity_stays_out_of_telemetry_but_deploys_are_sent(tmp_path: Path) -> None:
    telemetry = make_telemetry(tmp_path)
    for name, message in [
        ("services.common.knobs", "admin: injected f1_db_failure (x) on orders"),
        ("services.common.admin_api", "admin: run context set to 3"),
        ("services.common.deploys", "deploy: orders version v2"),
    ]:
        add_log(telemetry, logging.INFO, message, name)
    sent = [log["message"] for log in logs(telemetry.build_events())]
    assert sent == ["deploy: orders version v2"]


@pytest.mark.asyncio
async def test_injected_faults_and_decoys_are_never_named_in_telemetry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The knobs' own log lines would hand responders and the trainee the answer (FR-13)."""
    telemetry = make_telemetry(tmp_path)
    knobs = Knobs(
        "storefront",
        JsonStateFile(tmp_path / "knobs.json"),
        ("f2_bad_deploy", "f5_cache_outage"),
        {"restart_redis": FixSpec(reversible=False)},
    )
    root = logging.getLogger()
    root.addHandler(telemetry.logs)
    try:
        with caplog.at_level(logging.INFO):
            await knobs.inject("op-1", "f2_bad_deploy", {"config_version": "broken"})
            decoy = {"service": "storefront", "message": "x"}
            await knobs.inject("op-2", "d1_noisy_warnings", decoy)
            await knobs.apply_fix("restart_redis", "action-1")
    finally:
        root.removeHandler(telemetry.logs)
    sent = " ".join(log["message"] for log in logs(telemetry.build_events()))
    assert "admin:" in caplog.text  # still in the container's own logs
    for secret in ("f2_bad_deploy", "d1_noisy_warnings", "restart_redis", "op-1"):
        assert secret not in sent
    assert "deploy: storefront version broken" in sent  # the deploy itself is visible


def test_metrics_cover_a_rolling_window_of_the_current_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sent every second, but over the last 5 s, so a few checkouts a second stay steady."""
    clock = [100.0]
    monkeypatch.setattr("services.common.telemetry.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("services.common.telemetry.memory_mb", lambda: 50.0)
    telemetry = make_telemetry(tmp_path)
    telemetry.run_context.set(None)
    telemetry.record(900.0, error=True, checkout=True)  # before the run: never counted
    telemetry.run_context.set(7)
    telemetry.record(10.0, error=False, checkout=True)
    clock[0] = 103.0
    telemetry.record(20.0, error=True, checkout=True)

    first = metrics(telemetry.build_events())
    assert (first["request_count"], first["checkout_error_rate"]) == (2, 0.5)
    assert metrics(telemetry.build_events()) == first  # the window is not drained by a send

    clock[0] = 106.0  # the 100 s request has left the 5 s window
    later = metrics(telemetry.build_events())
    assert (later["request_count"], later["checkout_error_rate"]) == (1, 1.0)
    clock[0] = 109.0  # nothing left in the window, but the run is on: it still reports
    assert metrics(telemetry.build_events()) == {
        "request_count": 0,
        "error_count": 0,
        "memory_mb": 50.0,
    }
    telemetry.run_context.set(None)
    assert metrics(telemetry.build_events()) == {}  # outside a run, an empty window stays quiet
