from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI

from services.common.state_file import JsonStateFile
from services.common.telemetry import RunContext, Telemetry, TelemetryConfig, TelemetryMiddleware
from tests.helpers import ADMIN_HEADERS

INGEST_URL = "http://control-plane:8000/ingest"


def make_telemetry(tmp_path: Path, url: str | None = None) -> Telemetry:
    config = TelemetryConfig(url=url, service_token="svc-token", interval_s=3600)
    return Telemetry("orders", config, RunContext(JsonStateFile(tmp_path / "rc.json")))


def assert_batch_shape(batch: dict[str, Any], service: str) -> None:
    assert set(batch) == {"run_id", "service", "sent_at", "metrics", "logs"}
    assert batch["service"] == service
    datetime.fromisoformat(batch["sent_at"])
    assert set(batch["metrics"]) == {
        "request_count",
        "error_count",
        "error_rate",
        "p95_latency_ms",
        "memory_mb",
    }
    assert all(set(log) == {"recorded_at", "level", "message"} for log in batch["logs"])


@pytest.mark.asyncio
async def test_batch_shape_and_run_id_from_a_running_service(
    orders_app: FastAPI, orders: httpx.AsyncClient
) -> None:
    telemetry: Telemetry = orders_app.state.runtime.telemetry
    await orders.post("/orders", json={"items": [{"sku": "SKU-1001", "qty": 1}]})
    batch = telemetry.build_batch()
    assert_batch_shape(batch, "orders")
    assert batch["run_id"] is None
    assert batch["metrics"]["request_count"] == 1
    assert any("confirmed" in log["message"] for log in batch["logs"])

    assert (
        await orders.put("/admin/run-context", json={"run_id": "run-1"}, headers=ADMIN_HEADERS)
    ).status_code == 200
    assert telemetry.build_batch()["run_id"] == "run-1"
    assert (await orders.delete("/admin/run-context", headers=ADMIN_HEADERS)).json() == {
        "run_id": None
    }
    assert telemetry.build_batch()["run_id"] is None


@pytest.mark.asyncio
async def test_middleware_counts_5xx_as_errors_and_skips_health(tmp_path: Path) -> None:
    telemetry = make_telemetry(tmp_path)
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

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        for path in ("/conflict", "/boom", "/health"):
            await client.get(path)
    metrics = telemetry.build_batch()["metrics"]
    assert (metrics["request_count"], metrics["error_count"], metrics["error_rate"]) == (2, 1, 0.5)


@pytest.mark.asyncio
async def test_stdout_fallback_when_no_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    telemetry = make_telemetry(tmp_path)
    telemetry.run_context.set("run-7")
    await telemetry.send_once()
    batch = json.loads(capsys.readouterr().out)
    assert_batch_shape(batch, "orders")
    assert batch["run_id"] == "run-7"


@pytest.mark.asyncio
async def test_posts_with_service_token_and_drops_on_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telemetry = make_telemetry(tmp_path, url=INGEST_URL)
    with respx.mock() as mock:
        route = mock.post(INGEST_URL).mock(return_value=httpx.Response(202))
        await telemetry.send_once()
        assert route.calls.last.request.headers["X-Service-Token"] == "svc-token"
        assert_batch_shape(json.loads(route.calls.last.request.content), "orders")

        route.mock(side_effect=httpx.ConnectError("Connection refused"))
        with caplog.at_level(logging.WARNING):
            await telemetry.send_once()  # must not raise
    assert "batch dropped" in caplog.text
    await telemetry.stop()


def test_run_context_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "state" / "orders-run-context.json"
    RunContext(JsonStateFile(path)).set("run-xyz")
    assert (
        RunContext(JsonStateFile(path)).run_id == "run-xyz"
    )  # a new process reading the same file
