from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest

from services.common.db import DbConfig
from services.common.runtime import CommonConfig
from services.orders.main import OrdersConfig, create_app
from tests.helpers import client_for, sqlite_url

pytestmark = pytest.mark.asyncio

ITEMS = [{"sku": "SKU-1001", "qty": 2}]


async def test_order_is_confirmed_and_fetchable(orders: httpx.AsyncClient) -> None:
    response = await orders.post("/orders", json={"items": ITEMS})
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "confirmed"
    assert order["total_cents"] == 2 * 8999
    assert (await orders.get(f"/orders/{order['order_id']}")).json()["status"] == "confirmed"


async def test_out_of_stock_order_is_409_and_rejected(orders: httpx.AsyncClient) -> None:
    response = await orders.post("/orders", json={"items": [{"sku": "SKU-1001", "qty": 99}]})
    assert response.status_code == 409
    assert response.json()["order"]["status"] == "rejected"


async def test_unknown_order_is_404(orders: httpx.AsyncClient) -> None:
    assert (await orders.get("/orders/nope")).status_code == 404


async def test_inventory_timeout_is_504_and_order_failed(
    tmp_path: Path, common_config: CommonConfig, caplog: pytest.LogCaptureFixture
) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    config = OrdersConfig(common=common_config, db=DbConfig(url=sqlite_url(tmp_path, "o.db")))
    app = create_app(config, inventory_transport=httpx.MockTransport(slow))
    with caplog.at_level(logging.ERROR):
        async with app.router.lifespan_context(app), client_for(app) as client:
            response = await client.post("/orders", json={"items": ITEMS})
    assert response.status_code == 504
    assert response.json()["order"]["status"] == "failed"
    assert "timeout calling inventory" in caplog.text


async def test_database_refused_is_503_with_connection_refused_log(
    common_config: CommonConfig, caplog: pytest.LogCaptureFixture
) -> None:
    # Nothing listens on port 1, so asyncpg gets "connection refused" straight away.
    config = OrdersConfig(
        common=common_config, db=DbConfig(url="postgresql+asyncpg://u:p@127.0.0.1:1/db")
    )
    app = create_app(config)
    with caplog.at_level(logging.ERROR):
        async with client_for(app) as client:  # no lifespan: create_all would fail first
            response = await client.post("/orders", json={"items": ITEMS})
    assert response.status_code == 503
    assert "connection refused" in caplog.text
