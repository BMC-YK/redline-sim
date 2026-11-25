import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Send

from app.api.auth import current_user_id
from app.api.ingest import TelemetryRuntime
from app.bus.event_bus import EventBus
from app.db.models import Run, RunStatus
from app.db.session import SessionLocal

router = APIRouter(tags=["telemetry"])
HEARTBEAT_SECONDS = 15
SEND_TIMEOUT_SECONDS = 10


def owned_run_status(run_id: int, user_id: str) -> RunStatus | None:
    with SessionLocal() as db:
        return db.scalar(select(Run.status).where(Run.id == run_id, Run.created_by == user_id))


class EventStreamResponse(StreamingResponse):
    def __init__(self, frames: AsyncGenerator[str, None]) -> None:
        super().__init__(
            frames,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )
        self.frames = frames

    async def stream_response(self, send: Send) -> None:
        async def send_with_deadline(message: Message) -> None:
            async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                await send(message)

        async with aclosing(self.frames):
            try:
                await super().stream_response(send_with_deadline)
            except TimeoutError:
                # The client cannot drain the response. Let the server close the socket.
                return


async def stream(bus: EventBus, run_id: int, user_id: str) -> AsyncGenerator[str, None]:
    with bus.subscribe(run_id) as queue:
        yield ": connected\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                status = await run_in_threadpool(owned_run_status, run_id, user_id)
                if status is None:
                    return
                if status is not RunStatus.running:
                    yield "event: run-ended\ndata: {}\n\n"
                    return
                yield ": heartbeat\n\n"
                continue
            if event is None:
                return
            yield f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"


@router.get(
    "/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
        410: {"description": "The run has ended"},
    },
)
def run_events(
    run_id: int,
    request: Request,
    user_id: Annotated[str, Depends(current_user_id)],
) -> StreamingResponse:
    if not 0 < run_id <= 2147483647:
        raise HTTPException(404, "Run not found")
    status = owned_run_status(run_id, user_id)
    if status is None:
        raise HTTPException(404, "Run not found")
    if status is not RunStatus.running:
        raise HTTPException(410, "Run has ended")

    runtime: TelemetryRuntime = request.app.state.telemetry
    return EventStreamResponse(stream(runtime.bus, run_id, user_id))
