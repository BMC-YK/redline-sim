"""Inventory service: product catalog and stock in the target's Postgres.

Endpoints:
    GET  /products       list products with price and stock
    GET  /stock/{sku}    stock for one product (404 if unknown)
    POST /reserve        atomically decrement stock for every line, or nothing (409 / 404)
    GET  /health         Postgres health

Knobs: F3 (crash loop) leaks memory on every request until the 256 MB limit "kills" the
service; the crash and its restart are simulated in-process (``crash_loop.py``), so telemetry
and the admin API never go down. F4 (slow dependency) delays ``/reserve`` and ``/stock``.
Fix: ``disable_leak_and_restart`` (persisted, then a simulated restart).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import CheckConstraint, Integer, String, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from services.common.db import DbConfig, make_engine
from services.common.errors import install_db_error_handler
from services.common.health import build_health, postgres_check
from services.common.knobs import FixSpec
from services.common.runtime import CommonConfig, ServiceRuntime
from services.common.telemetry import memory_mb
from services.inventory.crash_loop import CrashLoop

SERVICE = "inventory"
logger = logging.getLogger(SERVICE)

MEMORY_LIMIT_MB = 256  # the simulated limit (also mem_limit in docker-compose.vm.yml)
MEMORY_WARN_FRACTION = 0.8
DISABLE_LEAK = "disable_leak_and_restart"


class Base(DeclarativeBase):
    pass


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("stock >= 0", name="ck_products_stock_non_negative"),)

    sku: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    price_cents: Mapped[int] = mapped_column(Integer)
    stock: Mapped[int] = mapped_column(Integer)


SEED_PRODUCTS: list[tuple[str, str, int]] = [
    ("SKU-1001", "Trail Running Shoes", 8999),
    ("SKU-1002", "Merino Wool Socks", 1499),
    ("SKU-1003", "Insulated Water Bottle", 2499),
    ("SKU-1004", "Packable Rain Jacket", 11999),
    ("SKU-1005", "Headlamp 300lm", 3499),
    ("SKU-1006", "Daypack 22L", 6999),
    ("SKU-1007", "Trekking Poles", 7999),
    ("SKU-1008", "Camp Mug", 1299),
    ("SKU-1009", "Fleece Beanie", 1999),
    ("SKU-1010", "First Aid Kit", 2999),
]
# Always out of stock (seeded with 0), so the 409 path can be exercised against a live stack.
# The load generator never orders it.
SOLD_OUT_PRODUCT: tuple[str, str, int] = ("SKU-1099", "Limited Edition Tent", 49999)


@dataclass(frozen=True)
class InventoryConfig:
    common: CommonConfig = field(default_factory=CommonConfig)
    db: DbConfig = field(default_factory=DbConfig)
    # 3 checkouts/s draw roughly 50k units per SKU per day, so steady load never drains this.
    seed_stock: int = 1_000_000

    @classmethod
    def from_env(cls) -> InventoryConfig:
        return cls(common=CommonConfig.from_env(), db=DbConfig.from_env())


class ProductOut(BaseModel):
    sku: str
    name: str
    price_cents: int
    stock: int


class StockOut(BaseModel):
    sku: str
    stock: int


class ReserveItem(BaseModel):
    sku: str = Field(min_length=1, max_length=32)
    qty: int = Field(ge=1, le=100)


class ReserveRequest(BaseModel):
    order_id: str | None = None
    items: list[ReserveItem] = Field(min_length=1, max_length=20)


class ReservedLine(BaseModel):
    sku: str
    name: str
    qty: int
    unit_price_cents: int


class ReserveResponse(BaseModel):
    order_id: str | None
    items: list[ReservedLine]
    total_cents: int


def create_app(
    config: InventoryConfig | None = None, *, restart: Callable[[], None] | None = None
) -> FastAPI:
    cfg = config or InventoryConfig.from_env()
    crash = CrashLoop(MEMORY_LIMIT_MB)
    runtime = ServiceRuntime(
        SERVICE,
        cfg.common,
        checkout_route=("POST", "/reserve"),
        kinds=("f3_crash_loop", "f4_slow_dependency"),
        fixes={DISABLE_LEAK: FixSpec(reversible=False, restarts=True)},
        restart=restart or crash.restart,
    )
    # The leak shows in the memory the service reports, like a real one would.
    runtime.telemetry.extra_memory_mb = lambda: crash.leaked_mb
    knobs = runtime.knobs
    last_memory_warning = [float("-inf")]  # monotonic time; the first warning is never held back
    engine = make_engine(cfg.db)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            if not await session.scalar(select(func.count()).select_from(Product)):
                session.add_all(
                    Product(sku=s, name=n, price_cents=p, stock=cfg.seed_stock)
                    for s, n, p in SEED_PRODUCTS
                )
                sku, name, price = SOLD_OUT_PRODUCT
                session.add(Product(sku=sku, name=name, price_cents=price, stock=0))
                logger.info(
                    f"seeded {len(SEED_PRODUCTS)} products with stock {cfg.seed_stock}, "
                    f"plus sold-out {sku}"
                )
        await runtime.start()
        logger.info("inventory ready")
        yield
        await runtime.stop()
        await engine.dispose()

    app = FastAPI(title="inventory", lifespan=lifespan)
    app.state.runtime = runtime
    runtime.install(app)
    install_db_error_handler(app, SERVICE)

    async def knob_effects(slow: bool) -> None:
        """F3 leaks on every shopper request; F4 delays /reserve and /stock."""
        if crash.down():
            raise HTTPException(503, detail={"error": "restarting"})
        leak = knobs.active("f3_crash_loop")
        if leak is not None and not knobs.fixed(DISABLE_LEAK):
            resident = memory_mb()
            if crash.leak(leak["leak_kib_per_request"], resident):
                raise HTTPException(503, detail={"error": "restarting"})  # this request "died"
            used = resident + crash.leaked_mb
            now = time.monotonic()
            if (
                used > MEMORY_LIMIT_MB * MEMORY_WARN_FRACTION
                and now - last_memory_warning[0] >= cfg.common.telemetry.window_s
            ):
                last_memory_warning[0] = now
                logger.warning(f"memory usage high: {used:.0f} MB of {MEMORY_LIMIT_MB} MB")
        else:
            crash.free()
        delay = knobs.active("f4_slow_dependency")
        if slow and delay is not None:
            await asyncio.sleep(delay["delay_ms"] / 1000)

    app.state.crash_loop = crash

    @app.get("/products")
    async def list_products() -> list[ProductOut]:
        await knob_effects(slow=False)
        async with sessions() as session:
            rows = (await session.scalars(select(Product).order_by(Product.sku))).all()
        return [
            ProductOut(sku=p.sku, name=p.name, price_cents=p.price_cents, stock=p.stock)
            for p in rows
        ]

    @app.get("/stock/{sku}")
    async def get_stock(sku: str) -> StockOut:
        await knob_effects(slow=True)
        async with sessions() as session:
            stock = await session.scalar(select(Product.stock).where(Product.sku == sku))
        if stock is None:
            raise HTTPException(404, detail={"error": "unknown_sku", "sku": sku})
        return StockOut(sku=sku, stock=stock)

    @app.post("/reserve")
    async def reserve(body: ReserveRequest) -> ReserveResponse:
        await knob_effects(slow=True)
        wanted: dict[str, int] = {}
        for item in body.items:
            wanted[item.sku] = wanted.get(item.sku, 0) + item.qty

        lines: list[ReservedLine] = []
        async with sessions.begin() as session:
            # Sorted order keeps concurrent reservations from deadlocking on row locks.
            for sku in sorted(wanted):
                qty = wanted[sku]
                row = (
                    await session.execute(
                        update(Product)
                        .where(Product.sku == sku, Product.stock >= qty)
                        .values(stock=Product.stock - qty)
                        .returning(Product.name, Product.price_cents)
                    )
                ).one_or_none()
                if row is None:
                    # Raising inside the transaction rolls back every line reserved so far.
                    available = await session.scalar(
                        select(Product.stock).where(Product.sku == sku)
                    )
                    if available is None:
                        logger.warning(
                            f"reserve rejected for order {body.order_id}: unknown sku {sku}"
                        )
                        raise HTTPException(404, detail={"error": "unknown_sku", "sku": sku})
                    logger.warning(
                        f"reserve rejected for order {body.order_id}: out of stock for {sku} "
                        f"(requested {qty}, available {available})"
                    )
                    raise HTTPException(
                        409,
                        detail={
                            "error": "out_of_stock",
                            "sku": sku,
                            "requested": qty,
                            "available": available,
                        },
                    )
                lines.append(
                    ReservedLine(sku=sku, name=row.name, qty=qty, unit_price_cents=row.price_cents)
                )

        logger.debug(
            f"reserved {sum(wanted.values())} units across {len(lines)} skus "
            f"for order {body.order_id}"
        )
        total = sum(line.qty * line.unit_price_cents for line in lines)
        return ReserveResponse(order_id=body.order_id, items=lines, total_cents=total)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return await build_health(SERVICE, {"postgres": postgres_check(lambda: engine)})

    return app


app = create_app()
