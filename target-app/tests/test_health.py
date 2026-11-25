import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.inventory.main import app as inventory_app
from services.orders.main import app as orders_app
from services.storefront.main import app as storefront_app


@pytest.mark.parametrize(
    "app",
    [storefront_app, orders_app, inventory_app],
    ids=["storefront", "orders", "inventory"],
)
def test_health_returns_ok(app: FastAPI) -> None:
    response = TestClient(app).get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
