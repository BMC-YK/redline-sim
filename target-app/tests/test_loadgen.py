from __future__ import annotations

import asyncio

import httpx
import pytest

from loadgen.loadgen import (
    SKUS,
    LoadgenConfig,
    LoadGenerator,
    create_control_app,
    run_with_server,
)
from tests.helpers import ADMIN_HEADERS, ADMIN_TOKEN, client_for

pytestmark = pytest.mark.asyncio


def make(handler: httpx.MockTransport, rate: float = 50.0, paused: bool = False) -> LoadGenerator:
    config = LoadgenConfig(
        storefront_url="http://sf", rate=rate, paused=paused, admin_token=ADMIN_TOKEN
    )
    return LoadGenerator(config, transport=handler)


async def run_for(gen: LoadGenerator, seconds: float) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(gen.run(stop))
    await asyncio.sleep(seconds)
    stop.set()
    await task


async def test_sends_at_the_configured_rate_and_counts_failures() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201) if request.url.path == "/checkout" else httpx.Response(503)

    gen = make(httpx.MockTransport(handler))
    await run_for(gen, 0.5)
    assert 15 <= gen.totals["checkout:ok"] <= 30  # ~50/s for 0.5 s
    assert gen.totals["products:http_503"] >= 5  # every third tick browses


async def test_start_paused_sends_nothing() -> None:
    gen = make(httpx.MockTransport(lambda r: httpx.Response(201)), paused=True)
    await run_for(gen, 0.2)
    assert sum(gen.totals.values()) == 0


async def test_pause_and_resume_require_admin_token() -> None:
    gen = make(httpx.MockTransport(lambda r: httpx.Response(201)), paused=True)
    async with client_for(create_control_app(gen)) as client:
        assert (await client.post("/resume")).status_code == 401
        assert (await client.post("/resume", headers={"X-Admin-Token": "wrong"})).status_code == 401
        assert (await client.post("/resume", headers=ADMIN_HEADERS)).json()["paused"] is False
        assert (await client.post("/pause", headers=ADMIN_HEADERS)).json()["paused"] is True
        assert (await client.get("/status")).status_code == 200  # status stays open


async def test_never_orders_the_sold_out_sku() -> None:
    assert "SKU-1099" not in SKUS


async def test_generator_stops_and_closes_its_client_when_the_server_exits() -> None:
    gen = make(httpx.MockTransport(lambda r: httpx.Response(201)))

    async def serve() -> None:  # stands in for uvicorn returning after SIGTERM
        await asyncio.sleep(0.1)

    await asyncio.wait_for(run_with_server(gen, serve), timeout=5)
    assert gen.totals["checkout:ok"] > 0
    assert gen._client.is_closed
