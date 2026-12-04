"""Each fault and decoy has the effect the design describes, and its fix or revert undoes it."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

import services.inventory.main as inventory_main
from services.common.db import DbConfig
from services.common.runtime import CommonConfig, ServiceRuntime
from services.inventory.crash_loop import CrashLoop
from services.orders.main import OrdersConfig
from services.orders.main import create_app as create_orders
from tests.helpers import ADMIN_HEADERS, client_for, sqlite_url

pytestmark = pytest.mark.asyncio

BASKET = {"items": [{"sku": "SKU-1001", "qty": 1}]}


async def inject(client: httpx.AsyncClient, op: str, kind: str, settings: dict[str, Any]) -> None:
    body = {"operation_id": op, "kind": kind, "settings": settings}
    response = await client.post("/admin/injections", json=body, headers=ADMIN_HEADERS)
    assert response.status_code == 201, response.text


async def revert(client: httpx.AsyncClient, op: str) -> None:
    response = await client.delete(f"/admin/injections/{op}", headers=ADMIN_HEADERS)
    assert response.json() == {"status": "reverted"}


async def fix(client: httpx.AsyncClient, name: str, key: str) -> httpx.Response:
    headers = {**ADMIN_HEADERS, "Idempotency-Key": key}
    return await client.post(f"/admin/actions/{name}", json={}, headers=headers)


async def test_f1_exhausts_the_orders_pool_until_its_fix(
    orders: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await inject(orders, "f1", "f1_db_failure", {"pool_size": 1})
    with caplog.at_level(logging.ERROR):
        failed = await orders.post("/orders", json=BASKET)
    assert failed.status_code == 503
    assert "QueuePool limit reached" in caplog.text

    assert (await fix(orders, "revert_orders_db_config", "action-1")).status_code == 200
    assert (await orders.post("/orders", json=BASKET)).status_code == 201

    undo = await orders.post("/admin/actions/revert_orders_db_config/undo", headers=ADMIN_HEADERS)
    assert undo.json()["status"] == "undone"
    assert (await orders.post("/orders", json=BASKET)).status_code == 503

    await revert(orders, "f1")
    assert (await orders.post("/orders", json=BASKET)).status_code == 201


async def test_f2_broken_deploy_breaks_checkout_until_rollback(
    storefront: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        await inject(storefront, "f2", "f2_bad_deploy", {"config_version": "broken"})
        broken = await storefront.post("/checkout", json=BASKET)
    assert broken.status_code == 502
    assert "deploy: storefront version broken" in caplog.text
    assert "error calling orders /orders" in caplog.text
    assert "broken config" not in caplog.text  # the deploy record is the clue, not the log

    assert (await fix(storefront, "rollback_deployment", "action-2")).status_code == 200
    assert (await storefront.post("/checkout", json=BASKET)).status_code == 201
    await revert(storefront, "f2")
    assert (await storefront.post("/checkout", json=BASKET)).status_code == 201


async def test_f3_leaks_until_disable_leak_and_restart(
    inventory_app: FastAPI,
    inventory: httpx.AsyncClient,
    restarts: list[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crash: CrashLoop = inventory_app.state.crash_loop
    telemetry = inventory_app.state.runtime.telemetry
    # Resident memory comes from /proc on Linux; pretend it's above 80 % of 256 MB.
    monkeypatch.setattr(inventory_main, "memory_mb", lambda: 220.0)
    await inject(inventory, "f3", "f3_crash_loop", {"leak_kib_per_request": 4})
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await inventory.get("/stock/SKU-1001")
    assert crash.leaked_mb == pytest.approx(3 * 4 / 1024)
    assert telemetry.extra_memory_mb() == crash.leaked_mb  # the leak shows in reported memory
    assert caplog.text.count("memory usage high: 220 MB of 256 MB") == 1  # once per window

    response = await fix(inventory, "disable_leak_and_restart", "action-3")
    assert (response.status_code, response.json()["status"]) == (202, "restarting")
    assert restarts == ["inventory"]
    await inventory.get("/stock/SKU-1001")
    assert crash.leaked_mb == 0  # leak path off


async def test_f3_crash_is_simulated_and_the_admin_api_stays_up(
    inventory_app: FastAPI,
    inventory: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the limit the service "dies": shopper requests get a fast 503 while it "boots",
    but the process, its telemetry and the admin API never go down."""
    clock = [0.0]
    crash: CrashLoop = inventory_app.state.crash_loop
    monkeypatch.setattr(crash, "clock", lambda: clock[0])
    monkeypatch.setattr(inventory_main, "memory_mb", lambda: 240.0)
    await inject(inventory, "f3", "f3_crash_loop", {"leak_kib_per_request": 8192})
    with caplog.at_level(logging.INFO):
        assert (await inventory.get("/stock/SKU-1001")).status_code == 200  # 248 MB
        assert (await inventory.get("/stock/SKU-1001")).status_code == 503  # 256 MB: killed
        assert "out of memory: 256 MB of 256 MB; process killed, restarting" in caplog.text
        assert crash.leaked_mb == 0  # a fresh process
        clock[0] = crash.restart_s - 0.1
        assert (await inventory.post("/reserve", json=BASKET)).status_code == 503
        assert (await fix(inventory, "disable_leak_and_restart", "action-9")).status_code == 202
        clock[0] = 2 * crash.restart_s  # the fix's own restart is over too
        assert (await inventory.get("/stock/SKU-1001")).status_code == 200
    assert caplog.text.count("inventory ready") >= 1


async def test_f4_delays_reserve_and_stock(inventory: httpx.AsyncClient) -> None:
    await inject(inventory, "f4", "f4_slow_dependency", {"delay_ms": 300})
    started = time.perf_counter()
    assert (await inventory.get("/stock/SKU-1001")).status_code == 200
    assert time.perf_counter() - started >= 0.3
    await revert(inventory, "f4")
    started = time.perf_counter()
    await inventory.get("/stock/SKU-1001")
    assert time.perf_counter() - started < 0.3


async def test_timeout_fallback_accepts_orders_after_one_second(
    tmp_path: Path, common_config: CommonConfig
) -> None:
    timeouts: list[float] = []

    def slow_inventory(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("timed out", request=request)  # in-process: no real clock

    config = OrdersConfig(common=common_config, db=DbConfig(url=sqlite_url(tmp_path, "o.db")))
    app = create_orders(config, inventory_transport=httpx.MockTransport(slow_inventory))
    async with app.router.lifespan_context(app), client_for(app) as orders:
        assert (await orders.post("/orders", json=BASKET)).status_code == 504  # fix off: 5 s
        assert (await fix(orders, "enable_orders_timeout_fallback", "action-4")).status_code == 200
        accepted = await orders.post("/orders", json=BASKET)
    assert accepted.status_code == 202
    assert accepted.json()["status"] == "pending_reservation"
    assert timeouts == [5.0, 1.0]


async def test_f5_takes_the_cache_away_until_restart_redis(
    storefront: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await inject(storefront, "f5", "f5_cache_outage", {})
    with caplog.at_level(logging.WARNING):
        checkout = await storefront.post("/checkout", json=BASKET)
    assert checkout.status_code == 201  # slower, not broken: inventory serves the catalog
    assert "redis unavailable" in caplog.text
    assert (await storefront.get("/products")).headers["X-Cache"] == "miss"
    health = (await storefront.get("/health")).json()
    assert health["dependencies"]["redis"] is False

    assert (await fix(storefront, "restart_redis", "action-5")).status_code == 200
    health = (await storefront.get("/health")).json()
    assert health["dependencies"]["redis"] is True


async def test_checkout_rejects_skus_missing_from_the_cached_catalog(
    storefront: httpx.AsyncClient,
) -> None:
    response = await storefront.post("/checkout", json={"items": [{"sku": "SKU-9999", "qty": 1}]})
    assert response.status_code == 404
    assert response.json()["detail"] == {"error": "unknown_sku", "sku": "SKU-9999"}


async def test_d1_logs_its_message_on_its_service(
    orders_app: FastAPI, orders: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    runtime: ServiceRuntime = orders_app.state.runtime
    runtime.noise_interval_s = 0.05
    await runtime.stop()
    await runtime.start()  # restart the loop with the short interval
    settings = {"service": "orders", "message": "replica lag 4s on orders-db (harmless)"}
    with caplog.at_level(logging.WARNING):
        await inject(orders, "d1", "d1_noisy_warnings", settings)
        await asyncio.sleep(0.2)
    assert "replica lag 4s on orders-db (harmless)" in caplog.text
    assert (await orders.post("/orders", json=BASKET)).status_code == 201  # health unchanged


async def test_d3_slows_only_the_side_endpoint(
    storefront_app: FastAPI, storefront: httpx.AsyncClient
) -> None:
    await inject(
        storefront, "d3", "d3_slow_side_endpoint", {"endpoint": "/catalog", "delay_ms": 300}
    )
    started = time.perf_counter()
    assert (await storefront.get("/catalog")).status_code == 200
    assert time.perf_counter() - started >= 0.3

    runtime: ServiceRuntime = storefront_app.state.runtime
    events = runtime.telemetry.build_events()
    names = {e["data"]["name"] for e in events if e["data"]["kind"] == "metric"}
    assert "request_count" in names
    assert "checkout_p95_latency_ms" not in names  # /catalog is off the checkout path
