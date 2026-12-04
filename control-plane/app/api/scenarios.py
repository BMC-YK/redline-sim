import asyncio
import logging
import os
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.auth import current_user_id
from app.config import LLM_MODEL_RATES, LLM_REASONING_EFFORT
from app.db.models import Difficulty, ScenarioSpec, SpecSource
from app.db.session import get_db
from app.llm.client import LLMClient, OpenAILLMClient, RetryPolicy
from app.red_director.director import (
    DirectorFailed,
    DirectorUnavailable,
    Generated,
    generate_scenario,
)

log = logging.getLogger(__name__)
GENERATION_SECONDS = 20.0  # NFR-18

router = APIRouter(prefix="/scenarios", tags=["scenarios"])


class ScenarioSummary(BaseModel):
    id: int
    title: str
    difficulty: Difficulty
    # Made by the Red Director rather than curated; never anything from the answer key.
    generated: bool = False


@router.get("")
def list_scenarios(
    db: Annotated[Session, Depends(get_db)],
    _user_id: Annotated[str, Depends(current_user_id)],
) -> list[ScenarioSummary]:
    rows = db.execute(
        select(ScenarioSpec.id, ScenarioSpec.title, ScenarioSpec.difficulty, ScenarioSpec.source)
        .where(ScenarioSpec.validated.is_(True))
        .order_by(ScenarioSpec.id)
    )
    return [
        ScenarioSummary(
            id=row.id,
            title=row.title,
            difficulty=row.difficulty,
            generated=row.source is SpecSource.generated,
        )
        for row in rows
    ]


class GenerateScenarioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    difficulty: Difficulty


async def get_director_client() -> AsyncIterator[LLMClient]:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise HTTPException(503, "Scenario generation is unavailable")
    # Same reasoning effort as the responders; the whole generation has its own time limit.
    client = OpenAILLMClient(
        api_key=key,
        rates=LLM_MODEL_RATES,
        retry=RetryPolicy(
            max_attempts=1, attempt_timeout=GENERATION_SECONDS, total_timeout=GENERATION_SECONDS
        ),
        reasoning_effort=LLM_REASONING_EFFORT,
    )
    try:
        yield client
    finally:
        await client.aclose()


@router.post("/generate", status_code=201)
async def generate(
    body: GenerateScenarioRequest,
    db: Annotated[Session, Depends(get_db)],
    _user_id: Annotated[str, Depends(current_user_id)],
    client: Annotated[LLMClient, Depends(get_director_client)],
) -> ScenarioSummary:
    titles = await run_in_threadpool(existing_titles, db)
    try:
        model = os.environ.get("RED_DIRECTOR_MODEL", "").strip()
        async with asyncio.timeout(GENERATION_SECONDS):  # NFR-18: a validated spec in 20 s
            generated = await generate_scenario(body.difficulty, client, model, titles)
    except DirectorUnavailable:
        raise HTTPException(503, "Scenario generation is unavailable") from None
    except DirectorFailed as failed:
        log.warning("Red Director gave up: %s", "; ".join(failed.problems))
        raise HTTPException(502, "Couldn't generate a valid scenario. Try again.") from None
    except TimeoutError:
        raise HTTPException(504, "Generating the scenario took too long. Try again.") from None

    return await run_in_threadpool(save_scenario, db, generated)


def existing_titles(db: Session) -> list[str]:
    # Its own transaction, closed again, so saving the new spec can begin one.
    with db.begin():
        return list(db.scalars(select(ScenarioSpec.title)))


def save_scenario(db: Session, generated: Generated) -> ScenarioSummary:
    spec = generated.spec
    row = ScenarioSpec(
        **spec.model_dump(exclude={"difficulty"}, mode="json"),
        difficulty=spec.difficulty,
        source=SpecSource.generated,
        validated=True,
        generation_model=generated.model,
        generation_input_tokens=generated.input_tokens,
        generation_output_tokens=generated.output_tokens,
        generation_cost_usd=generated.cost_usd,
    )
    with db.begin():
        db.add(row)
        db.flush()
        return ScenarioSummary(
            id=row.id, title=row.title, difficulty=row.difficulty, generated=True
        )
