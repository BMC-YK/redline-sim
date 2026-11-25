from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel

from app.api import actions

app = FastAPI()
app.include_router(actions.router)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@app.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
