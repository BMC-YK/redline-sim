"""Orders service: records orders in the target's Postgres and reserves stock via inventory.

Endpoints:
    POST /orders        save the order as ``pending``, reserve stock, then mark it ``confirmed``
    GET  /orders/{id}   fetch an order
    GET  /health        Postgres + inventory health

Order statuses: ``pending`` (saved, reservation in flight), ``confirmed``,
``rejected`` (inventory refused: out of stock / unknown sku), ``failed``
(inventory errored or timed out), ``pending_reservation`` (accepted after an inventory
timeout while ``enable_orders_timeout_fallback`` is on; HTTP 202).

Knobs: F1 rebuilds the engine with a tiny pool and holds its only connection, so requests
fail with ``QueuePool limit reached``. Fixes: ``revert_orders_db_config`` and
``enable_orders_timeout_fallback``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, Integer, String, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from services.common.config import env_float, env_str
from services.common.db import DbConfig, make_engine
from services.common.errors import install_db_error_handler
from services.common.health import build_health, downstream_check, postgres_check
from services.common.knobs import FixSpec
from services.common.runtime import CommonConfig, ServiceRuntime

SERVICE = "orders"
logger = logging.getLogger(SERVICE)

REVERT_DB = "revert_orders_db_config"
FALLBACK = "enable_orders_timeout_fallback"
FALLBACK_TIMEOUT_S = 1.0
F1_POOL_TIMEOUT_S = 2.0


class Base(DeclarativeBase):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    total_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


@dataclass(frozen=True)
class OrdersConfig:
    common: CommonConfig = field(default_factory=CommonConfig)
    db: DbConfig = field(default_factory=DbConfig)
    inventory_url: str = "http://inventory:8000"
    inventory_timeout_s: float = 5.0

    @classmethod
    def from_env(cls) -> OrdersConfig:
        return cls(
            common=CommonConfig.from_env(),
            db=DbConfig.from_env(),
            inventory_url=env_str("INVENTORY_URL", "http://inventory:8000"),
            inventory_timeout_s=env_float("INVENTORY_TIMEOUT_S", 5.0),
        )


class OrderItem(BaseModel):
    sku: str = Field(min_length=1, max_length=32)
    qty: int = Field(ge=1, le=100)


class CreateOrderRequest(BaseModel):
    items: list[OrderItem] = Field(min_length=1, max_length=20)
    customer_id: str | None = Field(default=None, max_length=64)


class OrderOut(BaseModel):
    order_id: str
    status: str
    items: list[dict[str, Any]]
    total_cents: int | None
    created_at: datetime


def to_out(order: Order) -> OrderOut:
    return OrderOut(
        order_id=order.id,
        status=order.status,
        items=order.items,
        total_cents=order.total_cents,
        created_at=order.created_at,
    )


class OrdersDatabase:
    """Holds the engine so F1 and its fix can swap it at runtime."""

    def __init__(self, config: DbConfig) -> None:
        self.config = config
        self.engine: AsyncEngine = make_engine(config)
        self.sessions: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine, expire_on_commit=False
        )
        self._hold: asyncio.Task[None] | None = None

    async def apply(self, config: DbConfig, hold: bool) -> None:
        """Rebuild the engine with ``config``; ``hold`` keeps one connection checked out."""
        if config == self.config and hold == (self._hold is not None):
            return
        await self._release()
        old, self.config = self.engine, config
        self.engine = make_engine(config)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        await old.dispose()
        if hold:
            self._hold = asyncio.create_task(self._hold_connection())

    async def _hold_connection(self) -> None:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                await asyncio.Event().wait()  # until cancelled
        except Exception as exc:
            logger.warning(f"could not hold a database connection: {type(exc).__name__}: {exc}")

    async def _release(self) -> None:
        if self._hold is not None:
            self._hold.cancel()
            await asyncio.gather(self._hold, return_exceptions=True)
            self._hold = None

    async def close(self) -> None:
        await self._release()
        await self.engine.dispose()


def create_app(
    config: OrdersConfig | None = None, inventory_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    cfg = config or OrdersConfig.from_env()
    runtime = ServiceRuntime(
        SERVICE,
        cfg.common,
        checkout_route=("POST", "/orders"),
        kinds=("f1_db_failure",),
        fixes={REVERT_DB: FixSpec(reversible=True), FALLBACK: FixSpec(reversible=True)},
    )
    knobs = runtime.knobs
    db = OrdersDatabase(cfg.db)

    async def apply_knobs() -> None:
        """F1: a pool of ``pool_size`` with no overflow and its only connection held."""
        f1 = knobs.active("f1_db_failure")
        if f1 is not None and not knobs.fixed(REVERT_DB):
            small = replace(
                cfg.db,
                pool_size=f1["pool_size"],
                max_overflow=0,
                pool_timeout_s=F1_POOL_TIMEOUT_S,
            )
            await db.apply(small, hold=True)
        else:
            await db.apply(cfg.db, hold=False)

    knobs.on_change = apply_knobs
    inventory = httpx.AsyncClient(
        base_url=cfg.inventory_url, timeout=cfg.inventory_timeout_s, transport=inventory_transport
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await apply_knobs()  # F1 survives a restart
        await runtime.start()
        logger.info(
            f"orders ready; inventory at {cfg.inventory_url} (timeout {cfg.inventory_timeout_s}s)"
        )
        yield
        await runtime.stop()
        await inventory.aclose()
        await db.close()

    app = FastAPI(title="orders", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.db = db
    runtime.install(app)
    install_db_error_handler(app, SERVICE)

    async def finish(order_id: str, status: str, total: int | None = None) -> OrderOut:
        async with db.sessions.begin() as session:
            order = await session.get(Order, order_id)
            assert order is not None
            order.status = status
            order.total_cents = total
        return to_out(order)

    def failure(status_code: int, detail: object, order: OrderOut) -> JSONResponse:
        return JSONResponse(
            {"detail": detail, "order": order.model_dump(mode="json")}, status_code=status_code
        )

    @app.post("/orders", status_code=201, response_model=OrderOut)
    async def create_order(body: CreateOrderRequest) -> OrderOut | JSONResponse:
        order_id = str(uuid.uuid4())
        items = [item.model_dump() for item in body.items]
        async with db.sessions.begin() as session:
            session.add(Order(id=order_id, status="pending", items=items))

        fallback = knobs.fixed(FALLBACK)
        timeout = FALLBACK_TIMEOUT_S if fallback else cfg.inventory_timeout_s
        try:
            response = await inventory.post(
                "/reserve", json={"order_id": order_id, "items": items}, timeout=timeout
            )
        except httpx.TimeoutException:
            if fallback:
                logger.warning(
                    f"timeout calling inventory /reserve after {timeout}s for order {order_id}; "
                    "accepted as pending_reservation"
                )
                accepted = await finish(order_id, "pending_reservation")
                return JSONResponse(accepted.model_dump(mode="json"), status_code=202)
            logger.error(
                f"timeout calling inventory /reserve after {timeout}s for order {order_id}"
            )
            return failure(504, "timeout calling inventory", await finish(order_id, "failed"))
        except httpx.HTTPError as exc:
            logger.error(
                f"error calling inventory /reserve for order {order_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            return failure(502, "inventory unreachable", await finish(order_id, "failed"))

        if response.status_code in (404, 409):
            reason = response.json().get("detail")
            logger.info(f"order {order_id} rejected by inventory: {reason}")
            return failure(response.status_code, reason, await finish(order_id, "rejected"))
        if response.status_code != 200:
            logger.error(
                f"inventory /reserve returned HTTP {response.status_code} for order {order_id}"
            )
            return failure(
                502,
                f"inventory returned HTTP {response.status_code}",
                await finish(order_id, "failed"),
            )

        order = await finish(order_id, "confirmed", total=int(response.json()["total_cents"]))
        logger.debug(f"order {order_id} confirmed: total {order.total_cents} cents")
        return order

    @app.get("/orders/{order_id}")
    async def get_order(order_id: str) -> OrderOut:
        async with db.sessions() as session:
            order = await session.get(Order, order_id)
        if order is None:
            raise HTTPException(404, detail={"error": "unknown_order", "order_id": order_id})
        return to_out(order)

    @app.get("/health")
    async def health() -> dict[str, object]:
        checks = {
            "postgres": postgres_check(lambda: db.engine),
            "inventory": downstream_check(lambda: inventory),
        }
        return await build_health(SERVICE, checks)

    return app


app = create_app()
