"""Storefront service: the shopper-facing API.

Endpoints:
    GET  /products   catalog, cached in Redis for ``PRODUCTS_CACHE_TTL_S``; on a miss (or if Redis
                     is down) it is fetched from inventory. ``X-Cache: hit|miss`` says which.
    GET  /catalog    the same catalog, uncached and outside the checkout path (D3 slows it)
    POST /checkout   checks the items against the cached catalog, then forwards to orders
                     ``POST /orders`` and relays the result
    GET  /health     Redis + orders + inventory health

Knobs: F2 deploys config version ``broken``, which points the orders URL at a closed port
(fix: ``rollback_deployment``); F5 points the Redis client at an address that never
answers (fix: ``restart_redis``); D3 delays ``/catalog``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from services.common.config import env_float, env_str
from services.common.health import build_health, downstream_check, redis_check
from services.common.knobs import BROKEN_VERSION, FixSpec
from services.common.runtime import CommonConfig, ServiceRuntime

SERVICE = "storefront"
logger = logging.getLogger(SERVICE)

PRODUCTS_CACHE_KEY = "storefront:products"
REDIS_TIMEOUT_S = 0.5
UNREACHABLE_REDIS_URL = "redis://192.0.2.1:6379/0"  # TEST-NET-1: never answers (F5)
CLOSED_PORT = 9  # where the broken config sends orders traffic (F2)
RESTART_REDIS = "restart_redis"


def with_closed_port(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=f"{parts.hostname}:{CLOSED_PORT}"))


@dataclass(frozen=True)
class StorefrontConfig:
    common: CommonConfig = field(default_factory=CommonConfig)
    redis_url: str = "redis://redis:6379/0"
    orders_url: str = "http://orders:8000"
    orders_timeout_s: float = 10.0
    inventory_url: str = "http://inventory:8000"
    inventory_timeout_s: float = 3.0
    products_cache_ttl_s: float = 10.0

    @classmethod
    def from_env(cls) -> StorefrontConfig:
        return cls(
            common=CommonConfig.from_env(),
            redis_url=env_str("REDIS_URL", "redis://redis:6379/0"),
            orders_url=env_str("ORDERS_URL", "http://orders:8000"),
            orders_timeout_s=env_float("ORDERS_TIMEOUT_S", 10.0),
            inventory_url=env_str("INVENTORY_URL", "http://inventory:8000"),
            inventory_timeout_s=env_float("INVENTORY_TIMEOUT_S", 3.0),
            products_cache_ttl_s=env_float("PRODUCTS_CACHE_TTL_S", 10.0),
        )


class CheckoutItem(BaseModel):
    sku: str = Field(min_length=1, max_length=32)
    qty: int = Field(ge=1, le=100)


class CheckoutRequest(BaseModel):
    items: list[CheckoutItem] = Field(min_length=1, max_length=20)
    customer_id: str | None = Field(default=None, max_length=64)


def create_app(
    config: StorefrontConfig | None = None,
    *,
    redis_client: Redis | None = None,
    unreachable_redis: Redis | None = None,
    orders_transport: httpx.AsyncBaseTransport | None = None,
    broken_orders_transport: httpx.AsyncBaseTransport | None = None,
    inventory_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    cfg = config or StorefrontConfig.from_env()
    runtime = ServiceRuntime(
        SERVICE,
        cfg.common,
        checkout_route=("POST", "/checkout"),
        kinds=("f2_bad_deploy", "f5_cache_outage", "d3_slow_side_endpoint"),
        fixes={RESTART_REDIS: FixSpec(reversible=False)},
    )
    knobs = runtime.knobs
    redis = redis_client or Redis.from_url(
        cfg.redis_url, socket_timeout=REDIS_TIMEOUT_S, socket_connect_timeout=REDIS_TIMEOUT_S
    )
    dead_redis = unreachable_redis or Redis.from_url(
        UNREACHABLE_REDIS_URL,
        socket_timeout=REDIS_TIMEOUT_S,
        socket_connect_timeout=REDIS_TIMEOUT_S,
    )
    orders = httpx.AsyncClient(
        base_url=cfg.orders_url, timeout=cfg.orders_timeout_s, transport=orders_transport
    )
    broken_orders = httpx.AsyncClient(
        base_url=with_closed_port(cfg.orders_url),
        timeout=cfg.orders_timeout_s,
        transport=broken_orders_transport,
    )
    inventory = httpx.AsyncClient(
        base_url=cfg.inventory_url, timeout=cfg.inventory_timeout_s, transport=inventory_transport
    )

    def current_redis() -> Redis:
        outage = knobs.active("f5_cache_outage") is not None and not knobs.fixed(RESTART_REDIS)
        return dead_redis if outage else redis

    def current_orders() -> httpx.AsyncClient:
        return broken_orders if knobs.config_version == BROKEN_VERSION else orders

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        logger.info(
            f"storefront ready; orders at {cfg.orders_url}, inventory at {cfg.inventory_url}"
        )
        yield
        await runtime.stop()
        for client in (orders, broken_orders, inventory):
            await client.aclose()
        await redis.aclose()
        await dead_redis.aclose()

    app = FastAPI(title="storefront", lifespan=lifespan)
    app.state.runtime = runtime
    runtime.install(app)

    async def cached_products() -> Any:
        try:
            raw = await current_redis().get(PRODUCTS_CACHE_KEY)
        except Exception as exc:
            logger.warning(
                f"redis unavailable reading product cache, falling back to inventory: {exc}"
            )
            return None
        return json.loads(raw) if raw is not None else None

    async def inventory_products() -> Any:
        """The catalog from inventory, or an error response."""
        try:
            upstream = await inventory.get("/products")
        except httpx.TimeoutException:
            logger.error(f"timeout calling inventory /products after {cfg.inventory_timeout_s}s")
            return JSONResponse({"detail": "timeout calling inventory"}, status_code=504)
        except httpx.HTTPError as exc:
            logger.error(f"error calling inventory /products: {type(exc).__name__}: {exc}")
            return JSONResponse({"detail": "inventory unreachable"}, status_code=502)
        if upstream.status_code != 200:
            logger.error(f"inventory /products returned HTTP {upstream.status_code}")
            detail = {"detail": f"inventory returned HTTP {upstream.status_code}"}
            return JSONResponse(detail, status_code=502)
        return upstream.json()

    async def load_products() -> tuple[Any, str]:
        """(the catalog or an error response, "hit" or "miss")."""
        cached = await cached_products()
        if cached is not None:
            return cached, "hit"
        products = await inventory_products()
        if not isinstance(products, JSONResponse):
            try:
                await current_redis().set(
                    PRODUCTS_CACHE_KEY,
                    json.dumps(products),
                    px=int(cfg.products_cache_ttl_s * 1000),
                )
            except Exception as exc:
                logger.warning(f"redis unavailable writing product cache: {exc}")
        return products, "miss"

    @app.get("/products")
    async def list_products(response: Response) -> Any:
        products, cache = await load_products()
        if isinstance(products, JSONResponse):
            products.headers["X-Cache"] = cache
            return products
        response.headers["X-Cache"] = cache
        return products

    @app.get("/catalog")
    async def catalog() -> Any:
        slow = knobs.active("d3_slow_side_endpoint")
        if slow is not None:
            await asyncio.sleep(slow["delay_ms"] / 1000)
        return await inventory_products()

    @app.post("/checkout")
    async def checkout(body: CheckoutRequest) -> JSONResponse:
        products, _ = await load_products()
        if not isinstance(products, JSONResponse):  # if it failed, orders and inventory check
            known = {product["sku"] for product in products}
            for item in body.items:
                if item.sku not in known:
                    logger.info(f"checkout rejected: unknown sku {item.sku}")
                    unknown = {"error": "unknown_sku", "sku": item.sku}
                    return JSONResponse({"detail": unknown}, status_code=404)
        try:
            upstream = await current_orders().post("/orders", json=body.model_dump())
        except httpx.TimeoutException:
            logger.error(f"timeout calling orders /orders after {cfg.orders_timeout_s}s")
            return JSONResponse({"detail": "timeout calling orders"}, status_code=504)
        except httpx.HTTPError as exc:
            logger.error(f"error calling orders /orders: {type(exc).__name__}: {exc}")
            return JSONResponse({"detail": "orders unreachable"}, status_code=502)

        try:
            payload = upstream.json()
        except ValueError:
            payload = {"detail": upstream.text[:200]}
        detail = payload.get("detail") if isinstance(payload, dict) else payload
        if upstream.status_code >= 500:
            logger.error(f"checkout failed: orders returned HTTP {upstream.status_code}: {detail}")
        elif upstream.status_code >= 400:
            logger.info(f"checkout rejected: HTTP {upstream.status_code}: {detail}")
        else:
            logger.debug(
                f"checkout ok: order {payload.get('order_id')} "
                f"total {payload.get('total_cents')} cents"
            )
        return JSONResponse(payload, status_code=upstream.status_code)

    @app.get("/health")
    async def health() -> dict[str, object]:
        checks = {
            "redis": redis_check(current_redis),
            "orders": downstream_check(current_orders),
            "inventory": downstream_check(lambda: inventory),
        }
        return await build_health(SERVICE, checks)

    return app


app = create_app()
