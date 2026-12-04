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
from app.llm.client import LLMClient, OpenAILLMClient
from app.red_director.director import DirectorFailed, DirectorUnavailable, generate_scenario
from app.scenarios.spec import ScenarioDefinition

router = APIRouter(prefix="/scenarios", tags=["scenarios"])


class ScenarioSummary(BaseModel):
    id: int
    title: str
    difficulty: Difficulty


@router.get("")
def list_scenarios(
    db: Annotated[Session, Depends(get_db)],
    _user_id: Annotated[str, Depends(current_user_id)],
) -> list[ScenarioSummary]:
    rows = db.execute(
        select(ScenarioSpec.id, ScenarioSpec.title, ScenarioSpec.difficulty)
        .where(ScenarioSpec.validated.is_(True))
        .order_by(ScenarioSpec.id)
    )
    return [ScenarioSummary(id=row.id, title=row.title, difficulty=row.difficulty) for row in rows]


class GenerateScenarioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    difficulty: Difficulty


async def get_director_client() -> AsyncIterator[LLMClient]:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise HTTPException(503, "Scenario generation is unavailable")
    # Same reasoning effort as the responders; its own default timeouts keep generation
    # inside NFR-18's 20 s.
    client = OpenAILLMClient(
        api_key=key, rates=LLM_MODEL_RATES, reasoning_effort=LLM_REASONING_EFFORT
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
    try:
        model = os.environ.get("RED_DIRECTOR_MODEL", "").strip()
        spec = await generate_scenario(body.difficulty, client, model)
    except DirectorUnavailable:
        raise HTTPException(503, "Scenario generation is unavailable") from None
    except DirectorFailed:
        raise HTTPException(502, "Scenario selection failed") from None

    return await run_in_threadpool(save_scenario, db, spec)


def save_scenario(db: Session, spec: ScenarioDefinition) -> ScenarioSummary:
    row = ScenarioSpec(
        **spec.model_dump(exclude={"difficulty"}, mode="json"),
        difficulty=spec.difficulty,
        source=SpecSource.generated,
        validated=True,
    )
    with db.begin():
        db.add(row)
        db.flush()
        return ScenarioSummary(id=row.id, title=row.title, difficulty=row.difficulty)
