import os

from app.llm.client import ModelRates, parse_model_rates

DEFAULT_DATABASE_URL = "postgresql+psycopg://redline:redline@localhost:5432/redline"

DATABASE_URL: str = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)

# How long a high-risk action waits for a human before it is denied automatically.
APPROVAL_TIMEOUT_SECONDS: int = int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "20"))

# How long shopper traffic runs on a healthy store before the fault is injected, so the
# Live Console shows a normal baseline first. It counts toward the run's time cap.
FAULT_LEAD_IN_SECONDS: float = float(os.environ.get("FAULT_LEAD_IN_SECONDS", "10"))

# After a confirmed recovery, traffic keeps running this long before the run ends, so the
# Live Console's readings settle back to baseline. Time to mitigate is unaffected.
RECOVERY_SETTLE_SECONDS: float = float(os.environ.get("RECOVERY_SETTLE_SECONDS", "10"))

# The runbook bot pauses this long before each step, so its work unfolds visibly in the Live
# Console instead of landing all at once (AI agents are paced by their model calls).
RUNBOOK_STEP_SECONDS: float = float(os.environ.get("RUNBOOK_STEP_SECONDS", "2"))

# The single agent, the team and the Scribe need a working OpenAI key. Set this to false to keep
# them off even when OPENAI_API_KEY holds a value (e.g. a placeholder or a key without credit).
AI_RESPONDERS_ENABLED: bool = os.environ.get("AI_RESPONDERS_ENABLED", "true").strip().lower() in {
    "1",
    "true",
    "yes",
}

# Browser origins allowed to call the API (comma-separated), e.g. the Firebase
# Hosting URLs. Empty = no cross-origin access (same-origin and local dev only).
CORS_ORIGINS: list[str] = [
    origin.strip() for origin in os.environ.get("CORS_ORIGINS", "").split(",") if origin.strip()
]

# USD per million tokens for each model, so LLM calls report their cost (RL-40), e.g.
# {"gpt-5-mini": {"input": 0.25, "cached_input": 0.025, "output": 2.0}}.
# A model left out still runs; its calls just report no cost. Bad JSON fails at startup.
LLM_MODEL_RATES: dict[str, ModelRates] = parse_model_rates(os.environ.get("LLM_MODEL_RATES", ""))

# How long one OpenAI call may take, and all its retries together. The team's calls carry
# bigger prompts than the single agent's, and a reasoning model thinks before answering, so
# 15 s / 30 s timed them out ("LLM call failed: deadline").
LLM_ATTEMPT_TIMEOUT_SECONDS = float(os.environ.get("LLM_ATTEMPT_TIMEOUT_SECONDS") or "45")
LLM_TOTAL_TIMEOUT_SECONDS = float(os.environ.get("LLM_TOTAL_TIMEOUT_SECONDS") or "90")
# Optional: "minimal", "low", "medium" or "high" for reasoning models; unset sends nothing.
LLM_REASONING_EFFORT = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower() or None
if LLM_REASONING_EFFORT not in (None, "minimal", "low", "medium", "high"):
    raise ValueError("LLM_REASONING_EFFORT must be minimal, low, medium or high")
