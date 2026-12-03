from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from services.common.db import DbConfig
from services.common.runtime import CommonConfig
from services.orders.main import OrdersConfig, create_app
from tests.helpers import client_for, sqlite_url

pytestmark = pytest.mark.asyncio


async def test_health_shape_on_every_service(
    storefront: httpx.AsyncClient, orders: httpx.AsyncClient, inventory: httpx.AsyncClient
) -> None:
    expected = {
        "storefront": (storefront, {"redis": True, "orders": True, "inventory": True}),
        "orders": (orders, {"postgres": True, "inventory": True}),
        "inventory": (inventory, {"postgres": True}),
    }
    for name, (client, dependencies) in expected.items():
        response = await client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"service": name, "status": "ok", "dependencies": dependencies}


async def test_degraded_when_a_dependency_is_down(
    tmp_path: Path, common_config: CommonConfig
) -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    config = OrdersConfig(common=common_config, db=DbConfig(url=sqlite_url(tmp_path, "o.db")))
    app = create_app(config, inventory_transport=httpx.MockTransport(refused))
    async with app.router.lifespan_context(app), client_for(app) as client:
        response = await client.get("/health")
    assert response.status_code == 200  # liveness stays green; the body carries dependency health
    assert response.json() == {
        "service": "orders",
        "status": "degraded",
        "dependencies": {"postgres": True, "inventory": False},
    }
