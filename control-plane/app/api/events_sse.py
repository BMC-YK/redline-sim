import asyncio
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Send

from app.api.auth import current_user_id
from app.api.ingest import TelemetryRuntime
from app.bus.alert_detector import build_alert
from app.bus.event_bus import EventBus
from app.bus.events import Event, TelemetryEvent
from app.db.models import Run, RunStatus, Telemetry
from app.db.session import SessionLocal

router = APIRouter(tags=["telemetry"])
HEARTBEAT_SECONDS = 15
SEND_TIMEOUT_SECONDS = 10
REPLAY_BATCH_SIZE = 128
type Cursor = tuple[int, int]


def parse_cursor(run_id: int, value: str | None) -> Cursor:
    if value is None:
        return 0, 0
    match = re.fullmatch(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,18}):([01])", value)
    if match is None or int(match[1]) != run_id or int(match[2]) > 2**63 - 1:
        raise HTTPException(400, "Invalid Last-Event-ID")
    cursor = int(match[2]), int(match[3])
    with SessionLocal() as db:
        row = db.get(Telemetry, cursor[0])
        if row is None or row.run_id != run_id or (cursor[1] and row.alert_threshold is None):
            raise HTTPException(400, "Invalid Last-Event-ID")
    return cursor


def replay_batch(run_id: int, cursor: Cursor) -> list[tuple[Cursor, Event]]:
    with SessionLocal() as db:
        rows = db.scalars(
            select(Telemetry)
            .where(Telemetry.run_id == run_id, Telemetry.id >= cursor[0])
            .order_by(Telemetry.id)
            .limit(REPLAY_BATCH_SIZE)
        )
        events: list[tuple[Cursor, Event]] = []
        for row in rows:
            event = TelemetryEvent.model_validate(
                {
                    "id": row.id,
                    "run_id": row.run_id,
                    "service": row.service,
                    "recorded_at": row.recorded_at,
                    "data": {**row.data, "kind": row.kind.value},
                }
            )
            if (row.id, 0) > cursor:
                events.append(((row.id, 0), event))
            if row.alert_threshold is not None and (row.id, 1) > cursor:
                events.append(((row.id, 1), build_alert(event, row.alert_threshold)))
        return events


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


async def stream(
    bus: EventBus,
    run_id: int,
    user_id: str,
    cursor: Cursor = (0, 0),
    *,
    ended: bool = False,
) -> AsyncGenerator[str, None]:
    caught_up = False
    # Subscribe before reading. Notifications wake the stream, and the database
    # supplies ordered frames for both replay and live delivery.
    with bus.subscribe(run_id) as queue:
        yield ": connected\n\n"
        while True:
            batch = await run_in_threadpool(replay_batch, run_id, cursor)
            if batch:
                for cursor, event in batch:
                    yield (
                        f"id: {run_id}:{cursor[0]}:{cursor[1]}\n"
                        f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"
                    )
                continue
            if ended:
                yield "event: run-ended\ndata: {}\n\n"
                return
            if not caught_up:
                caught_up = True
                yield "event: caught-up\ndata: {}\n\n"
            try:
                notification = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                status = await run_in_threadpool(owned_run_status, run_id, user_id)
                if status is None:
                    return
                if status is not RunStatus.running:
                    ended = True
                    continue
                yield ": heartbeat\n\n"
                continue
            if notification is None:
                return


@router.get(
    "/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
        400: {"description": "Invalid Last-Event-ID"},
    },
)
def run_events(
    run_id: int,
    request: Request,
    user_id: Annotated[str, Depends(current_user_id)],
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    if not 0 < run_id <= 2147483647:
        raise HTTPException(404, "Run not found")
    status = owned_run_status(run_id, user_id)
    if status is None:
        raise HTTPException(404, "Run not found")
    runtime: TelemetryRuntime = request.app.state.telemetry
    return EventStreamResponse(
        stream(
            runtime.bus,
            run_id,
            user_id,
            parse_cursor(run_id, last_event_id),
            ended=status is not RunStatus.running,
        )
    )
