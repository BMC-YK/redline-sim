from __future__ import annotations

import httpx
import pytest

pytestmark = pytest.mark.asyncio


async def test_checkout_passes_through_all_three_services(
    storefront: httpx.AsyncClient, orders: httpx.AsyncClient, inventory: httpx.AsyncClient
) -> None:
    response = await storefront.post("/checkout", json={"items": [{"sku": "SKU-1006", "qty": 3}]})
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "confirmed"
    assert (await inventory.get("/stock/SKU-1006")).json()["stock"] == 47
    assert (await orders.get(f"/orders/{body['order_id']}")).json()["status"] == "confirmed"


async def test_checkout_out_of_stock_is_409(storefront: httpx.AsyncClient) -> None:
    response = await storefront.post("/checkout", json={"items": [{"sku": "SKU-1006", "qty": 51}]})
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "out_of_stock"


async def test_products_cache_miss_then_hit(storefront: httpx.AsyncClient) -> None:
    first = await storefront.get("/products")
    assert first.headers["X-Cache"] == "miss"
    assert len(first.json()) == 11
    second = await storefront.get("/products")
    assert second.headers["X-Cache"] == "hit"
    assert second.json() == first.json()
