import os

from app.llm.client import ModelRates, parse_model_rates

DEFAULT_DATABASE_URL = "postgresql+psycopg://redline:redline@localhost:5432/redline"

DATABASE_URL: str = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)

# How long a high-risk action waits for a human before it is denied automatically.
APPROVAL_TIMEOUT_SECONDS: int = int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "20"))

# How long shopper traffic runs on a healthy store before the fault is injected, so the
# Live Console shows a normal baseline first. It counts toward the run's time cap.
FAULT_LEAD_IN_SECONDS: float = float(os.environ.get("FAULT_LEAD_IN_SECONDS", "10"))

# Browser origins allowed to call the API (comma-separated), e.g. the Firebase
# Hosting URLs. Empty = no cross-origin access (same-origin and local dev only).
CORS_ORIGINS: list[str] = [
    origin.strip() for origin in os.environ.get("CORS_ORIGINS", "").split(",") if origin.strip()
]

# USD per million tokens for each model, so LLM calls report their cost (RL-40), e.g.
# {"gpt-5-mini": {"input": 0.25, "cached_input": 0.025, "output": 2.0}}.
# A model left out still runs; its calls just report no cost. Bad JSON fails at startup.
LLM_MODEL_RATES: dict[str, ModelRates] = parse_model_rates(os.environ.get("LLM_MODEL_RATES", ""))
