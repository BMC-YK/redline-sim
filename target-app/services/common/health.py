"""``GET /health`` for every service: direct dependencies only, no cascading.

Always HTTP 200 while the process can answer (Docker's health check measures liveness):

    {"service": "orders", "status": "ok" | "degraded",
     "dependencies": {"postgres": true, "inventory": false}}
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping

import httpx
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

CHECK_TIMEOUT_S = 2.0
# A downstream /health runs its own 2 s checks, so give it a little longer to answer.
DOWNSTREAM_TIMEOUT_S = 3.0

Check = Callable[[], Awaitable[None]]


def postgres_check(engine: Callable[[], AsyncEngine]) -> Check:
    async def check() -> None:
        async with asyncio.timeout(CHECK_TIMEOUT_S), engine().connect() as conn:
            await conn.execute(text("SELECT 1"))

    return check


def redis_check(client: Callable[[], Redis]) -> Check:
    async def check() -> None:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            await client().ping()

    return check


def downstream_check(client: Callable[[], httpx.AsyncClient]) -> Check:
    """Up if its /health answers 200; its own dependencies are reported by that service."""

    async def check() -> None:
        (await client().get("/health", timeout=DOWNSTREAM_TIMEOUT_S)).raise_for_status()

    return check


async def _ok(check: Check) -> bool:
    try:
        await check()
    except Exception:
        return False
    return True


async def build_health(service: str, checks: Mapping[str, Check]) -> dict[str, object]:
    results = await asyncio.gather(*(_ok(check) for check in checks.values()))
    dependencies = dict(zip(checks, results, strict=True))
    return {
        "service": service,
        "status": "ok" if all(results) else "degraded",
        "dependencies": dependencies,
    }
