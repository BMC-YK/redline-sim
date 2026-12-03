from __future__ import annotations

import httpx
import pytest

pytestmark = pytest.mark.asyncio


async def stock_of(client: httpx.AsyncClient, sku: str) -> int:
    stock: int = (await client.get(f"/stock/{sku}")).json()["stock"]
    return stock


async def test_seeds_ten_products_plus_one_sold_out(inventory: httpx.AsyncClient) -> None:
    stock = {p["sku"]: p["stock"] for p in (await inventory.get("/products")).json()}
    assert len(stock) == 11
    assert stock.pop("SKU-1099") == 0  # the always-sold-out product
    assert set(stock.values()) == {50}


async def test_reserve_decrements_stock_and_prices_lines(inventory: httpx.AsyncClient) -> None:
    response = await inventory.post(
        "/reserve",
        json={
            "order_id": "o-1",
            "items": [{"sku": "SKU-1001", "qty": 2}, {"sku": "SKU-1002", "qty": 1}],
        },
    )
    assert response.status_code == 200
    assert response.json()["total_cents"] == 2 * 8999 + 1499
    assert await stock_of(inventory, "SKU-1001") == 48


async def test_out_of_stock_is_409_and_reserves_nothing(inventory: httpx.AsyncClient) -> None:
    response = await inventory.post(
        "/reserve", json={"items": [{"sku": "SKU-1001", "qty": 1}, {"sku": "SKU-1002", "qty": 51}]}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "out_of_stock",
        "sku": "SKU-1002",
        "requested": 51,
        "available": 50,
    }
    assert await stock_of(inventory, "SKU-1001") == 50  # the first line was rolled back too


async def test_unknown_sku_is_404(inventory: httpx.AsyncClient) -> None:
    assert (await inventory.get("/stock/NOPE")).status_code == 404
    assert (
        await inventory.post("/reserve", json={"items": [{"sku": "NOPE", "qty": 1}]})
    ).status_code == 404
