from fastapi import FastAPI

from app.api import actions, scenarios

app = FastAPI()
app.include_router(actions.router)
app.include_router(scenarios.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
