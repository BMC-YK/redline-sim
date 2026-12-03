"""Fault smoke tests against a running compose stack (``docker-compose.vm.yml``).

Skipped unless ``REDLINE_SMOKE=1``. For each fault: a few seconds of load-generator traffic
before, during and after, judged by the load generator's own checkout totals. Done means the
fault visibly breaks (or slows) checkouts, and its fix plus revert restores them. Every test
resets the stack's knobs when it ends.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.test_smoke import ADMIN_HEADERS, INVENTORY, LOADGEN, ORDERS, STOREFRONT, pytestmark

__all__ = ["pytestmark"]

SERVICES = {"storefront": STOREFRONT, "orders": ORDERS, "inventory": INVENTORY}
WINDOW_S = 4.0


@pytest_asyncio.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=20) as client:
        yield client
        await client.post(f"{LOADGEN}/pause", headers=ADMIN_HEADERS)
        for url in SERVICES.values():
            await wait_up(client, url)
            await client.post(f"{url}/admin/reset", headers=ADMIN_HEADERS)


async def wait_up(client: httpx.AsyncClient, url: str, timeout_s: float = 60) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if (await client.get(f"{url}/health")).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1)
    raise AssertionError(f"{url} did not come back within {timeout_s:.0f}s")


async def checkout_window(client: httpx.AsyncClient) -> dict[str, int]:
    """Checkout outcomes from WINDOW_S seconds of load-generator traffic."""
    before = (await client.get(f"{LOADGEN}/status")).json()["totals"]["checkout"]
    await client.post(f"{LOADGEN}/resume", headers=ADMIN_HEADERS)
    await asyncio.sleep(WINDOW_S)
    await client.post(f"{LOADGEN}/pause", headers=ADMIN_HEADERS)
    for _ in range(30):  # let in-flight checkouts finish
        status = (await client.get(f"{LOADGEN}/status")).json()
        if status["in_flight"] == 0:
            break
        await asyncio.sleep(0.5)
    after: dict[str, int] = status["totals"]["checkout"]
    return {k: v - before.get(k, 0) for k, v in after.items() if v - before.get(k, 0)}


def failures(window: dict[str, int]) -> int:
    return sum(v for k, v in window.items() if k not in ("ok", "out_of_stock"))


async def inject(
    client: httpx.AsyncClient, service: str, op: str, kind: str, settings: dict[str, Any]
) -> None:
    body = {"operation_id": op, "kind": kind, "settings": settings}
    response = await client.post(
        f"{SERVICES[service]}/admin/injections", json=body, headers=ADMIN_HEADERS
    )
    assert response.status_code == 201, response.text


async def fix(client: httpx.AsyncClient, service: str, name: str, key: str) -> httpx.Response:
    headers = {**ADMIN_HEADERS, "Idempotency-Key": key}
    return await client.post(f"{SERVICES[service]}/admin/actions/{name}", headers=headers)


async def revert(client: httpx.AsyncClient, service: str, op: str) -> None:
    await client.delete(f"{SERVICES[service]}/admin/injections/{op}", headers=ADMIN_HEADERS)


@pytest.mark.asyncio
async def test_f1_database_failure(client: httpx.AsyncClient) -> None:
    assert failures(await checkout_window(client)) == 0
    await inject(client, "orders", "smoke-f1", "f1_db_failure", {"pool_size": 1})
    broken = await checkout_window(client)
    assert broken.get("http_503", 0) > 0, broken
    assert (await fix(client, "orders", "revert_orders_db_config", "smoke-1")).status_code == 200
    assert failures(await checkout_window(client)) == 0
    await revert(client, "orders", "smoke-f1")
    assert failures(await checkout_window(client)) == 0


@pytest.mark.asyncio
async def test_f2_bad_deploy(client: httpx.AsyncClient) -> None:
    await inject(client, "storefront", "smoke-f2", "f2_bad_deploy", {"config_version": "broken"})
    broken = await checkout_window(client)
    assert broken.get("http_502", 0) > 0 and broken.get("ok", 0) == 0, broken
    assert (await fix(client, "storefront", "rollback_deployment", "smoke-2")).status_code == 200
    assert failures(await checkout_window(client)) == 0
    await revert(client, "storefront", "smoke-f2")
    assert failures(await checkout_window(client)) == 0


@pytest.mark.asyncio
async def test_f3_crash_loop(client: httpx.AsyncClient) -> None:
    # 64 MiB per request reaches the 256 MB limit within a few requests.
    await inject(client, "inventory", "smoke-f3", "f3_crash_loop", {"leak_kib_per_request": 65536})
    broken = await checkout_window(client)
    assert failures(broken) > 0, broken
    await wait_up(client, INVENTORY)
    response = await fix(client, "inventory", "disable_leak_and_restart", "smoke-3")
    assert response.status_code == 202
    await asyncio.sleep(2)  # it exits, then Docker restarts it
    await wait_up(client, INVENTORY)
    assert failures(await checkout_window(client)) == 0
    await revert(client, "inventory", "smoke-f3")
    assert failures(await checkout_window(client)) == 0


@pytest.mark.asyncio
async def test_f4_slow_dependency(client: httpx.AsyncClient) -> None:
    # Longer than orders' 5 s inventory timeout, so checkouts fail with 504.
    await inject(client, "inventory", "smoke-f4", "f4_slow_dependency", {"delay_ms": 6000})
    broken = await checkout_window(client)
    assert broken.get("http_504", 0) > 0, broken
    fixed = await fix(client, "orders", "enable_orders_timeout_fallback", "smoke-4")
    assert fixed.status_code == 200
    assert failures(await checkout_window(client)) == 0  # accepted as pending_reservation (202)
    await revert(client, "inventory", "smoke-f4")
    assert failures(await checkout_window(client)) == 0


@pytest.mark.asyncio
async def test_f5_cache_outage(client: httpx.AsyncClient) -> None:
    await inject(client, "storefront", "smoke-f5", "f5_cache_outage", {})
    health = (await client.get(f"{STOREFRONT}/health")).json()
    assert health["dependencies"]["redis"] is False
    started = time.perf_counter()
    response = await client.post(
        f"{STOREFRONT}/checkout", json={"items": [{"sku": "SKU-1001", "qty": 1}]}
    )
    assert response.status_code == 201  # slower, not broken
    assert time.perf_counter() - started >= 0.5  # waited for the Redis timeout
    assert (await fix(client, "storefront", "restart_redis", "smoke-5")).status_code == 200
    health = (await client.get(f"{STOREFRONT}/health")).json()
    assert health["dependencies"]["redis"] is True
    await revert(client, "storefront", "smoke-f5")
    assert failures(await checkout_window(client)) == 0
