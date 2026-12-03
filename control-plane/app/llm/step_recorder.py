"""Durable agent journal using the existing AgentStep table."""

import asyncio
import json
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import AgentStep, Run
from app.db.session import SessionLocal
from app.llm.agent_loop import StepState


class DatabaseStepRecorder:
    def __init__(self, sessions: sessionmaker[Session] = SessionLocal) -> None:
        self.sessions = sessions

    async def record(self, step: StepState) -> None:
        await asyncio.to_thread(self._record, step)

    def _record(self, step: StepState) -> None:
        with self.sessions.begin() as db:
            # Serialize allocation across agents sharing a run, including separate workers.
            if db.get(Run, step.run_id, with_for_update=True) is None:
                raise ValueError("Run not found")
            last = db.scalar(
                select(func.max(AgentStep.step_number)).where(AgentStep.run_id == step.run_id)
            )
            metadata = step.metadata
            db.add(
                AgentStep(
                    run_id=step.run_id,
                    step_number=(last or 0) + 1,
                    agent=step.agent,
                    tool=step.tool or f"agent_loop:{step.phase}",
                    args={
                        "phase": step.phase,  # e.g. tool_requested: one per tool call
                        "loop_id": step.loop_id,
                        "sequence": step.sequence,
                        "state": json.loads(step.snapshot),
                    },
                    result_summary=step.summary or step.phase,
                    tokens_in=(metadata.input_tokens or 0) if metadata else 0,
                    tokens_out=(metadata.output_tokens or 0) if metadata else 0,
                    cost=(metadata.estimated_cost_usd or Decimal(0)) if metadata else Decimal(0),
                )
            )
