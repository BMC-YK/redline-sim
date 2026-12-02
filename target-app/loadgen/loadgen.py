"""Load generator (T-3): steady fake shopper traffic against the storefront.

Run with ``python -m loadgen.loadgen``. Every ``1/LOADGEN_RATE`` s it starts one
checkout (plus a ``GET /products`` every third tick and a ``GET /catalog`` every fifth)
without waiting for earlier
requests, so a slow store does not lower the request rate. Outcomes are counted
and reported every 5 s; errors and timeouts are logged, never fatal.

Control API on port 8090 (the Runner resumes load at run start and pauses it at the end):
    GET  /status   counters, rate and paused flag (open)
    POST /resume   start sending traffic   (needs X-Admin-Token)
    POST /pause    stop sending traffic    (needs X-Admin-Token)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

import httpx
import uvicorn
from fastapi import Depends, FastAPI

from services.common.admin_api import admin_token_dependency
from services.common.config import env_bool, env_float, env_optional, env_str
from services.common.logs import configure_logging

logger = logging.getLogger("loadgen")

CONTROL_PORT = 8090
REPORT_INTERVAL_S = 5.0
MAX_IN_FLIGHT = 50
BROWSE_EVERY = 3  # one GET /products per three checkouts
CATALOG_EVERY = 5  # one GET /catalog per five checkouts (off the checkout path; D3 slows it)
# Inventory's in-stock catalog; never SKU-1099 (seeded sold out).
SKUS = [f"SKU-{n}" for n in range(1001, 1011)]


@dataclass(frozen=True)
class LoadgenConfig:
    storefront_url: str = "http://storefront:8000"
    rate: float = 3.0
    paused: bool = False
    timeout_s: float = 15.0
    admin_token: str | None = None

    @classmethod
    def from_env(cls) -> LoadgenConfig:
        return cls(
            storefront_url=env_str("STOREFRONT_URL", "http://storefront:8000"),
            rate=env_float("LOADGEN_RATE", 3.0),
            paused=env_bool("LOADGEN_PAUSED", False),
            timeout_s=env_float("LOADGEN_TIMEOUT_S", 15.0),
            admin_token=env_optional("ADMIN_TOKEN"),
        )


def classify(status_code: int) -> str:
    if 200 <= status_code < 300:
        return "ok"
    return "out_of_stock" if status_code == 409 else f"http_{status_code}"


class LoadGenerator:
    def __init__(
        self, config: LoadgenConfig, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.config = config
        self.paused = config.paused
        self.totals: Counter[str] = Counter()
        self.window: Counter[str] = Counter()
        self._client = httpx.AsyncClient(
            base_url=config.storefront_url, timeout=config.timeout_s, transport=transport
        )
        self._tasks: set[asyncio.Task[None]] = set()

    def pause(self) -> None:
        self.paused = True
        logger.info("loadgen paused")

    def resume(self) -> None:
        self.paused = False
        logger.info("loadgen resumed")

    def status(self) -> dict[str, Any]:
        totals = {
            kind: {k.split(":")[1]: v for k, v in self.totals.items() if k.startswith(f"{kind}:")}
            for kind in ("checkout", "products", "catalog")
        }
        return {
            "paused": self.paused,
            "rate": self.config.rate,
            "in_flight": len(self._tasks),
            "totals": totals,
        }

    async def _request(self, kind: str, method: str, path: str, body: Any = None) -> None:
        try:
            response = await self._client.request(method, path, json=body)
            outcome, detail = classify(response.status_code), response.text[:200]
        except httpx.TimeoutException:
            outcome, detail = "timeout", f"no response within {self.config.timeout_s}s"
        except httpx.HTTPError as exc:
            outcome, detail = "connection_error", f"{type(exc).__name__}: {exc}"
        self.totals[f"{kind}:{outcome}"] += 1
        self.window[f"{kind}:{outcome}"] += 1
        if outcome not in ("ok", "out_of_stock"):
            logger.warning(f"{kind} failed: {outcome}: {detail}")

    def _spawn(self, request: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(request)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def report(self) -> None:
        window, self.window = self.window, Counter()
        ok = window["checkout:ok"]
        failed = sum(
            v for k, v in window.items() if k.startswith("checkout:") and k not in ("checkout:ok",)
        )
        state = "paused" if self.paused else "running"
        logger.info(
            f"loadgen report ({state}): checkout ok={ok} failed={failed} "
            f"{dict(sorted(window.items()))}"
        )

    async def run(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        state = "paused" if self.paused else "running"
        logger.info(
            f"loadgen starting ({state}): {self.config.rate} checkouts/s "
            f"against {self.config.storefront_url}"
        )
        tick = 0
        next_report = time.monotonic() + REPORT_INTERVAL_S
        try:
            while not stop.is_set():
                if not self.paused and len(self._tasks) < MAX_IN_FLIGHT:
                    basket = [
                        {"sku": sku, "qty": random.randint(1, 2)} for sku in random.sample(SKUS, 2)
                    ]
                    self._spawn(self._request("checkout", "POST", "/checkout", {"items": basket}))
                    if tick % BROWSE_EVERY == 0:
                        self._spawn(self._request("products", "GET", "/products"))
                    if tick % CATALOG_EVERY == 0:
                        self._spawn(self._request("catalog", "GET", "/catalog"))
                tick += 1
                if time.monotonic() >= next_report:
                    self.report()
                    next_report += REPORT_INTERVAL_S
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=1 / self.config.rate)
        finally:
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await self._client.aclose()


def create_control_app(generator: LoadGenerator) -> FastAPI:
    app = FastAPI(title="loadgen")
    require_token = Depends(admin_token_dependency(generator.config.admin_token))

    @app.get("/status")
    async def get_status() -> dict[str, Any]:
        return generator.status()

    @app.post("/pause", dependencies=[require_token])
    async def pause() -> dict[str, Any]:
        generator.pause()
        return generator.status()

    @app.post("/resume", dependencies=[require_token])
    async def resume() -> dict[str, Any]:
        generator.resume()
        return generator.status()

    return app


async def run_with_server(generator: LoadGenerator, serve: Callable[[], Awaitable[None]]) -> None:
    """Run the generator alongside the control server; stop it when the server exits.

    uvicorn handles SIGTERM itself, so the server's exit is the only shutdown signal.
    """
    stop = asyncio.Event()

    async def serve_then_stop() -> None:
        try:
            await serve()
        finally:
            stop.set()

    await asyncio.gather(generator.run(stop), serve_then_stop())


async def main() -> None:
    configure_logging("loadgen")
    generator = LoadGenerator(LoadgenConfig.from_env())
    server = uvicorn.Server(
        uvicorn.Config(
            create_control_app(generator), host="0.0.0.0", port=CONTROL_PORT, access_log=False
        )
    )
    await run_with_server(generator, server.serve)


if __name__ == "__main__":
    asyncio.run(main())
