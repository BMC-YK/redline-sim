"""Smoke tests against a running compose stack (``docker-compose.vm.yml``).

Skipped unless ``REDLINE_SMOKE=1``. URLs default to the compose file's published ports:

    docker compose -f target-app/docker-compose.vm.yml up --build -d
    REDLINE_SMOKE=1 python -m pytest -m smoke target-app/tests

Phase 1 covers the healthy store; fault/fix scenarios are added with the knobs (phase 2).
"""

from __future__ import annotations

import asyncio
import os
import uuid

import httpx
import pytest

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.skipif(
        os.environ.get("REDLINE_SMOKE") != "1", reason="set REDLINE_SMOKE=1 to run against compose"
    ),
]

STOREFRONT = os.environ.get("SMOKE_STOREFRONT_URL", "http://localhost:8001")
ORDERS = os.environ.get("SMOKE_ORDERS_URL", "http://localhost:8002")
INVENTORY = os.environ.get("SMOKE_INVENTORY_URL", "http://localhost:8003")
LOADGEN = os.environ.get("SMOKE_LOADGEN_URL", "http://localhost:8090")
ADMIN_HEADERS = {"X-Admin-Token": os.environ.get("SMOKE_ADMIN_TOKEN", "dev-admin-token")}


@pytest.mark.asyncio
async def test_every_service_reports_healthy() -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        for base, name in (
            (STOREFRONT, "storefront"),
            (ORDERS, "orders"),
            (INVENTORY, "inventory"),
        ):
            body = (await client.get(f"{base}/health")).json()
            assert body["service"] == name
            assert body["status"] == "ok", body


@pytest.mark.asyncio
async def test_checkout_succeeds_end_to_end() -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        products = (await client.get(f"{STOREFRONT}/products")).json()
        sku = next(p["sku"] for p in products if p["stock"] > 0)
        response = await client.post(
            f"{STOREFRONT}/checkout", json={"items": [{"sku": sku, "qty": 1}]}
        )
        assert response.status_code == 201, response.text
        order = response.json()
        assert order["status"] == "confirmed"
        stored = (await client.get(f"{ORDERS}/orders/{order['order_id']}")).json()
        assert stored["status"] == "confirmed"
        assert (await client.get(f"{INVENTORY}/stock/{sku}")).json()["stock"] >= 0


@pytest.mark.asyncio
async def test_out_of_stock_is_409() -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        # SKU-1099 is seeded with stock 0 and the load generator never orders it.
        response = await client.post(
            f"{STOREFRONT}/checkout", json={"items": [{"sku": "SKU-1099", "qty": 1}]}
        )
        assert response.status_code == 409, response.text


@pytest.mark.asyncio
async def test_admin_api_requires_token_and_sets_run_context() -> None:
    run_id = str(uuid.uuid4())
    async with httpx.AsyncClient(timeout=10) as client:
        for base in (STOREFRONT, ORDERS, INVENTORY):
            assert (await client.get(f"{base}/admin/run-context")).status_code == 401
            response = await client.put(
                f"{base}/admin/run-context", json={"run_id": run_id}, headers=ADMIN_HEADERS
            )
            assert response.json() == {"run_id": run_id}
        for base in (STOREFRONT, ORDERS, INVENTORY):
            response = await client.delete(f"{base}/admin/run-context", headers=ADMIN_HEADERS)
            assert response.json() == {"run_id": None}


@pytest.mark.asyncio
async def test_load_generator_resumes_and_pauses_with_admin_token() -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        assert (await client.post(f"{LOADGEN}/resume")).status_code == 401
        first = (await client.post(f"{LOADGEN}/resume", headers=ADMIN_HEADERS)).json()
        assert first["paused"] is False
        await asyncio.sleep(3)
        second = (await client.post(f"{LOADGEN}/pause", headers=ADMIN_HEADERS)).json()
    assert second["paused"] is True
    assert second["totals"]["checkout"].get("ok", 0) > first["totals"]["checkout"].get("ok", 0)
