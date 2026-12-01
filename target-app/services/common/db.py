"""Async SQLAlchemy engine for the target's own Postgres."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from services.common.config import env_str

DEFAULT_DATABASE_URL = "postgresql+asyncpg://redline:redline@target-db:5432/redline_target"


@dataclass(frozen=True)
class DbConfig:
    """Connection settings as one value, so phase 2's F1 knob can swap and restore it as a unit."""

    url: str = DEFAULT_DATABASE_URL
    pool_size: int = 5
    max_overflow: int = 5
    pool_timeout_s: float = 5.0
    connect_timeout_s: float = 3.0

    @classmethod
    def from_env(cls) -> DbConfig:
        return cls(url=env_str("DATABASE_URL", DEFAULT_DATABASE_URL))


def make_engine(config: DbConfig) -> AsyncEngine:
    if config.url.startswith("sqlite"):  # unit tests (aiosqlite); same pool limits, for F1
        return create_async_engine(
            config.url,
            pool_size=config.pool_size,
            max_overflow=config.max_overflow,
            pool_timeout=config.pool_timeout_s,
        )
    return create_async_engine(
        config.url,
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_timeout=config.pool_timeout_s,
        pool_pre_ping=True,
        connect_args={"timeout": config.connect_timeout_s},
    )
