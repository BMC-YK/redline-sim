"""The Runner's ``Traffic`` over HTTP: run context on the target, load from the load generator.

    start(run_id): PUT /admin/run-context on all three services, then POST :8090/resume
    stop(run_id):  POST :8090/pause, wait until GET :8090/status shows in_flight 0 (at most
                   15 s), then DELETE /admin/run-context on all three services

Both are safe to repeat for a run id. Clearing the run context also flushes each service's
last telemetry under the run and clears its fixes (they are run-scoped). The order is the
target's contract: target-app/README.md, "Load control".
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx2 as httpx

from app.target.client import TargetConfig, TargetError

log = logging.getLogger(__name__)

DRAIN_TIMEOUT_S = 15.0  # the load generator's own request timeout
POLL_S = 0.5


class HttpTraffic:
    def __init__(
        self,
        config: TargetConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
        drain_timeout_s: float = DRAIN_TIMEOUT_S,
        poll_s: float = POLL_S,
    ) -> None:
        self.config = config
        self.drain_timeout_s = drain_timeout_s
        self.poll_s = poll_s
        self._transport = transport
        self._timeout_s = timeout_s
        self._services = (config.storefront_url, config.orders_url, config.inventory_url)

    async def start(self, run_id: int) -> None:
        async with self._client() as client:
            for url in self._services:
                await self._call(client, "PUT", f"{url}/admin/run-context", {"run_id": run_id})
            await self._call(client, "POST", f"{self.config.loadgen_url}/resume")

    async def stop(self, run_id: int) -> None:
        async with self._client() as client:
            await self._call(client, "POST", f"{self.config.loadgen_url}/pause")
            await self._drain(client, run_id)
            for url in self._services:
                await self._call(client, "DELETE", f"{url}/admin/run-context")

    async def _drain(self, client: httpx.AsyncClient, run_id: int) -> None:
        """Let checkouts already in flight finish under the run's id."""
        deadline = time.monotonic() + self.drain_timeout_s
        while True:
            status = await self._call(client, "GET", f"{self.config.loadgen_url}/status")
            if status.get("in_flight", 0) == 0:
                return
            if time.monotonic() >= deadline:
                log.warning(
                    "Run %s: %s requests still in flight after %.0fs; clearing run context",
                    run_id,
                    status["in_flight"],
                    self.drain_timeout_s,
                )
                return
            await asyncio.sleep(self.poll_s)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._timeout_s,
            transport=self._transport,
            headers={"X-Admin-Token": self.config.admin_token},
        )

    @staticmethod
    async def _call(
        client: httpx.AsyncClient, method: str, url: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            response = await client.request(method, url, json=body)
        except httpx.TransportError as exc:
            raise TargetError(f"{method} {url}: {type(exc).__name__}: {exc}") from exc
        if not response.is_success:
            raise TargetError(f"{method} {url} returned HTTP {response.status_code}")
        data: dict[str, Any] = response.json()
        return data
