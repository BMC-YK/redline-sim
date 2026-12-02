"""Read typed settings from environment variables. An empty value counts as unset."""

from __future__ import annotations

import os


def env_str(name: str, default: str) -> str:
    return os.environ.get(name) or default


def env_optional(name: str) -> str | None:
    return os.environ.get(name) or None


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return float(value) if value else default


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return value.strip().lower() in {"1", "true", "yes", "on"} if value else default
