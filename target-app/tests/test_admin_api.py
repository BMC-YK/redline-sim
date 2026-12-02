from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from fastapi import FastAPI

from services.common.admin_api import create_admin_router
from services.common.state_file import JsonStateFile
from services.common.telemetry import RunContext, Telemetry, TelemetryConfig
from tests.helpers import client_for

pytestmark = pytest.mark.asyncio


def admin_app(token: str | None) -> FastAPI:
    app = FastAPI()
    app.include_router(create_admin_router("orders", token, RunContext(JsonStateFile(None))))
    return app


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "wrong"}], ids=["missing", "wrong"])
async def test_rejects_missing_or_wrong_token(headers: dict[str, str]) -> None:
    async with client_for(admin_app("secret")) as client:
        response = await client.put("/admin/run-context", json={"run_id": 1}, headers=headers)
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


async def test_run_context_change_first_flushes_the_window_under_the_old_run(
    tmp_path: Path,
) -> None:
    url = "http://control-plane:8000/ingest"
    config = TelemetryConfig(url=url, service_token="svc", interval_s=3600)
    telemetry = Telemetry("orders", config, RunContext(JsonStateFile(tmp_path / "rc.json")))
    telemetry.run_context.set(7)
    app = FastAPI()
    app.include_router(
        create_admin_router("orders", "secret", telemetry.run_context, flush=telemetry.send_once)
    )
    headers = {"X-Admin-Token": "secret"}

    with respx.mock() as mock:
        route = mock.post(url).mock(return_value=httpx.Response(204))
        async with client_for(app) as client:
            telemetry.record(10.0, error=False)  # last checkout of run 7
            await client.put("/admin/run-context", json={"run_id": 8}, headers=headers)
            assert {json.loads(c.request.content)["run_id"] for c in route.calls} == {7}

            sent_before = len(route.calls)
            telemetry.record(10.0, error=False)  # first checkout of run 8
            await client.delete("/admin/run-context", headers=headers)
            later = list(route.calls)[sent_before:]
            assert later and {json.loads(c.request.content)["run_id"] for c in later} == {8}
    assert telemetry.run_context.run_id is None
    await telemetry.stop()


@pytest.mark.parametrize("run_id", ["42", "run-1", 0, -1, 2_147_483_648, 1.5, True])
async def test_run_id_must_be_a_positive_32_bit_integer(run_id: object) -> None:
    async with client_for(admin_app("secret")) as client:
        response = await client.put(
            "/admin/run-context", json={"run_id": run_id}, headers={"X-Admin-Token": "secret"}
        )
        assert response.status_code == 422
        response = await client.put(
            "/admin/run-context", json={"run_id": 42}, headers={"X-Admin-Token": "secret"}
        )
        assert response.json() == {"run_id": 42}
