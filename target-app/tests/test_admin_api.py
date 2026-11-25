from __future__ import annotations

import pytest
from fastapi import FastAPI

from services.common.admin_api import create_admin_router
from services.common.state_file import JsonStateFile
from services.common.telemetry import RunContext
from tests.helpers import client_for

pytestmark = pytest.mark.asyncio


def admin_app(token: str | None) -> FastAPI:
    app = FastAPI()
    app.include_router(create_admin_router("orders", token, RunContext(JsonStateFile(None))))
    return app


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "wrong"}], ids=["missing", "wrong"])
async def test_rejects_missing_or_wrong_token(headers: dict[str, str]) -> None:
    async with client_for(admin_app("secret")) as client:
        response = await client.put("/admin/run-context", json={"run_id": "r"}, headers=headers)
    assert response.status_code == 401


async def test_fails_closed_when_admin_token_unset() -> None:
    async with client_for(admin_app(None)) as client:
        assert (
            await client.get("/admin/run-context", headers={"X-Admin-Token": ""})
        ).status_code == 401


async def test_accepts_correct_token() -> None:
    async with client_for(admin_app("secret")) as client:
        assert (
            await client.get("/admin/run-context", headers={"X-Admin-Token": "secret"})
        ).status_code == 200
