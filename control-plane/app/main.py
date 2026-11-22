from fastapi import FastAPI

from app.api import actions

app = FastAPI()
app.include_router(actions.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
