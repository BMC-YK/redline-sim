"""The three services wired together in-process: real lifespans, SQLite and fakeredis,
inter-service HTTP through ``httpx.ASGITransport``. No network or containers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import fakeredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from services.common.db import DbConfig
from services.common.runtime import CommonConfig
from services.common.telemetry import TelemetryConfig
from services.inventory.main import InventoryConfig
from services.inventory.main import create_app as create_inventory
from services.orders.main import OrdersConfig
from services.orders.main import create_app as create_orders
from services.storefront.main import StorefrontConfig
from services.storefront.main import create_app as create_storefront
from tests.helpers import ADMIN_TOKEN, client_for, sqlite_url


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "smoke: runs against a live compose stack (needs REDLINE_SMOKE=1)"
    )


@pytest.fixture
def common_config(tmp_path: Path) -> CommonConfig:
    # A long interval keeps the background sender quiet; tests call build_events()/send_once().
    return CommonConfig(
        admin_token=ADMIN_TOKEN,
        run_context_path=str(tmp_path / "run-context.json"),
        telemetry=TelemetryConfig(interval_s=3600),
    )


@pytest.fixture
def restarts() -> list[str]:
    """Records inventory restarts instead of exiting the test process."""
    return []


@pytest_asyncio.fixture
async def inventory_app(
    tmp_path: Path, common_config: CommonConfig, restarts: list[str]
) -> AsyncIterator[FastAPI]:
    app = create_inventory(
        InventoryConfig(
            common=common_config, db=DbConfig(url=sqlite_url(tmp_path, "inv.db")), seed_stock=50
        ),
        restart=lambda: restarts.append("inventory"),
    )
    async with app.router.lifespan_context(app):
        yield app


@pytest_asyncio.fixture
async def orders_app(
    tmp_path: Path, common_config: CommonConfig, inventory_app: FastAPI
) -> AsyncIterator[FastAPI]:
    config = OrdersConfig(common=common_config, db=DbConfig(url=sqlite_url(tmp_path, "orders.db")))
    app = create_orders(config, inventory_transport=httpx.ASGITransport(app=inventory_app))
    async with app.router.lifespan_context(app):
        yield app


@pytest_asyncio.fixture
async def storefront_app(
    common_config: CommonConfig, orders_app: FastAPI, inventory_app: FastAPI
) -> AsyncIterator[FastAPI]:
    dead_server = fakeredis.FakeServer()
    dead_server.connected = False  # every command fails, like Redis that never answers (F5)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)  # closed port (F2)

    app = create_storefront(
        StorefrontConfig(common=common_config, products_cache_ttl_s=60),
        redis_client=fakeredis.FakeAsyncRedis(),
        unreachable_redis=fakeredis.FakeAsyncRedis(server=dead_server),
        orders_transport=httpx.ASGITransport(app=orders_app),
        broken_orders_transport=httpx.MockTransport(refuse),
        inventory_transport=httpx.ASGITransport(app=inventory_app),
    )
    async with app.router.lifespan_context(app):
        yield app


@pytest_asyncio.fixture
async def inventory(inventory_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(inventory_app) as client:
        yield client


@pytest_asyncio.fixture
async def orders(orders_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(orders_app) as client:
        yield client


@pytest_asyncio.fixture
async def storefront(storefront_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(storefront_app) as client:
        yield client
