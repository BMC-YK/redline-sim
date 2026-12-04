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
from app.bus.events import AgentStepEvent, Event, GateEvent, TelemetryEvent
from app.db.models import Action, ActionOrigin, AgentStep, Decision, Run, RunStatus, Telemetry
from app.db.session import SessionLocal

router = APIRouter(tags=["telemetry"])
HEARTBEAT_SECONDS = 15
# Agent steps and gate events are read from the database, not published on the bus, so an
# idle stream also checks for new rows this often (US-03: a step shows within 2 s).
POLL_SECONDS = 1.0
SEND_TIMEOUT_SECONDS = 10
REPLAY_BATCH_SIZE = 128
# (telemetry id, 0 = sample / 1 = its alert, agent step id, action id, decision id).
# Each source is replayed in id order; the browser orders the feed by time.
type Cursor = tuple[int, int, int, int, int]
START: Cursor = (0, 0, 0, 0, 0)
_ID = r"(0|[1-9][0-9]{0,18})"


def format_cursor(run_id: int, cursor: Cursor) -> str:
    return ":".join(str(part) for part in (run_id, *cursor))


def parse_cursor(run_id: int, value: str | None) -> Cursor:
    if value is None:
        return START
    # The three-part form is the one used before agent steps and gate events were streamed.
    match = re.fullmatch(rf"([1-9][0-9]{{0,9}}):{_ID}:([01])(?::{_ID}:{_ID}:{_ID})?", value)
    if match is None or int(match[1]) != run_id:
        raise HTTPException(400, "Invalid Last-Event-ID")
    cursor: Cursor = (
        int(match[2]),
        int(match[3]),
        int(match[4] or 0),
        int(match[5] or 0),
        int(match[6] or 0),
    )
    if any(part > 2**63 - 1 for part in cursor) or cursor[:2] == (0, 1):
        raise HTTPException(400, "Invalid Last-Event-ID")
    if cursor[0] == 0:
        return cursor  # agent or gate events arrived before any telemetry
    with SessionLocal() as db:
        row = db.get(Telemetry, cursor[0])
        if row is None or row.run_id != run_id or (cursor[1] and row.alert_threshold is None):
            raise HTTPException(400, "Invalid Last-Event-ID")
    return cursor


def replay_batch(run_id: int, cursor: Cursor) -> list[tuple[Cursor, Event]]:
    """The next events after ``cursor``, from one source at a time so the cursor only grows."""
    telemetry_id, part, step_id, action_id, decision_id = cursor
    events: list[tuple[Cursor, Event]] = []
    with SessionLocal() as db:
        rows = db.scalars(
            select(Telemetry)
            .where(Telemetry.run_id == run_id, Telemetry.id >= telemetry_id)
            .order_by(Telemetry.id)
            .limit(REPLAY_BATCH_SIZE)
        )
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
            rest = (step_id, action_id, decision_id)
            if (row.id, 0) > (telemetry_id, part):
                events.append(((row.id, 0, *rest), event))
            if row.alert_threshold is not None and (row.id, 1) > (telemetry_id, part):
                events.append(((row.id, 1, *rest), build_alert(event, row.alert_threshold)))
        if events:
            return events

        for step in db.scalars(
            select(AgentStep)
            .where(AgentStep.run_id == run_id, AgentStep.id > step_id)
            .order_by(AgentStep.id)
            .limit(REPLAY_BATCH_SIZE)
        ):
            events.append(
                (
                    (telemetry_id, part, step.id, action_id, decision_id),
                    AgentStepEvent(
                        run_id=run_id,
                        step_id=step.id,
                        agent=step.agent,
                        phase=str(step.args.get("phase", "")),
                        tool=step.tool,
                        summary=step.result_summary,
                        recorded_at=step.created_at,
                    ),
                )
            )
        if events:
            return events

        for action in db.scalars(
            select(Action)
            .where(
                Action.run_id == run_id,
                Action.origin == ActionOrigin.agent,
                Action.id > action_id,
            )
            .order_by(Action.id)
            .limit(REPLAY_BATCH_SIZE)
        ):
            events.append(
                (
                    (telemetry_id, part, step_id, action.id, decision_id),
                    GateEvent(
                        run_id=run_id,
                        action_id=action.id,
                        stage="proposed",
                        command=action.command,
                        risk=action.risk.value,
                        reasoning=action.reasoning,
                        recorded_at=action.created_at,
                    ),
                )
            )
        if events:
            return events

        for decision, action in db.execute(
            select(Decision, Action)
            .join(Action, Action.id == Decision.action_id)
            .where(
                Decision.run_id == run_id,
                Action.origin == ActionOrigin.agent,
                Decision.id > decision_id,
            )
            .order_by(Decision.id)
            .limit(REPLAY_BATCH_SIZE)
        ):
            events.append(
                (
                    (telemetry_id, part, step_id, action_id, decision.id),
                    GateEvent(
                        run_id=run_id,
                        action_id=action.id,
                        stage=decision.verdict.value,
                        command=action.command,
                        risk=action.risk.value,
                        reason=decision.reason,
                        recorded_at=decision.decided_at or decision.shown_at,
                    ),
                )
            )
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
    cursor: Cursor = START,
    *,
    ended: bool = False,
) -> AsyncGenerator[str, None]:
    caught_up = False
    idle = 0.0
    # Subscribe before reading. Notifications wake the stream, and the database
    # supplies ordered frames for both replay and live delivery.
    with bus.subscribe(run_id) as queue:
        yield ": connected\n\n"
        while True:
            # The next database read covers every event published so far, so clear the waiting
            # notifications first. Left to pile up (a busy run publishes dozens a second, more
            # than one per read while replaying), the queue fills and the bus drops the stream
            # as a slow subscriber, which the console shows as a reconnect gap.
            while not queue.empty():
                if queue.get_nowait() is None:
                    return
            batch = await run_in_threadpool(replay_batch, run_id, cursor)
            if batch:
                for cursor, event in batch:
                    yield (
                        f"id: {format_cursor(run_id, cursor)}\n"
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
                notification = await asyncio.wait_for(
                    queue.get(), min(POLL_SECONDS, HEARTBEAT_SECONDS)
                )
                idle = 0.0
            except TimeoutError:
                idle += min(POLL_SECONDS, HEARTBEAT_SECONDS)
                if idle < HEARTBEAT_SECONDS:
                    continue
                idle = 0.0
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
