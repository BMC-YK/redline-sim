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


@pytest_asyncio.fixture
async def inventory_app(tmp_path: Path, common_config: CommonConfig) -> AsyncIterator[FastAPI]:
    app = create_inventory(
        InventoryConfig(
            common=common_config, db=DbConfig(url=sqlite_url(tmp_path, "inv.db")), seed_stock=50
        )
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
    app = create_storefront(
        StorefrontConfig(common=common_config, products_cache_ttl_s=60),
        redis_client=fakeredis.FakeAsyncRedis(),
        orders_transport=httpx.ASGITransport(app=orders_app),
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
