"""Supervise a drill until cleanup confirms it is safe to release the target."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.bus.event_bus import EventBus
from app.bus.events import Event
from app.commands.base import Command
from app.db.models import (
    Action,
    ActionOrigin,
    ActionStatus,
    ApprovalPolicy,
    Responder,
    RunMode,
    RunMutation,
    RunStatus,
)
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate, lock_target_writes
from app.referee.journal import can_dispatch, mark_dispatched, operation_id
from app.responders.budgets import ToolCallBudget, default_tool_calls_cap
from app.responders.contracts import ResponderResult
from app.runner import run_lock

log = logging.getLogger(__name__)
RUNNER_QUEUE_CAPACITY = 4096


class RunnerUnavailable(Exception):
    pass


class Traffic(Protocol):
    async def start(self, run_id: int) -> None: ...
    async def stop(self, run_id: int) -> None: ...


class Referee(Protocol):
    async def recovered(self, run_id: int) -> bool: ...
    async def quiesce(self, run_id: int) -> bool: ...
    async def restore(self, run_id: int, owner: str) -> bool:
        """Persist verified baseline evidence before returning success."""
        ...

    async def grade(self, run_id: int) -> bool: ...

    async def verify_reset(self, run_id: int | None) -> bool:
        """After an environment reset: check the target is at baseline and record the result
        on the run it ended, if any."""
        ...


@dataclass(frozen=True)
class RunnerServices:
    gate: ApprovalGate
    traffic: Traffic
    responders: Mapping[Responder, Callable[[int], Awaitable[ResponderResult | None]]]
    referee: Referee
    # Supply the actual strategy instance for configured/custom responders.
    responder_budgets: Mapping[Responder, ToolCallBudget] = field(default_factory=dict)

    def tool_calls_cap(self, responder: Responder) -> int | None:
        budget = self.responder_budgets.get(responder)
        cap = budget.max_tool_calls if budget is not None else default_tool_calls_cap(responder)
        if cap is not None and cap < 0:
            raise ValueError("Tool-call cap must be nonnegative")
        return cap

    # Writes the run's postmortem after grading (the Scribe's ``write``). Optional.
    postmortem: Callable[[int], Awaitable[object]] | None = None


class ScenarioRunner:
    def __init__(
        self,
        bus: EventBus,
        services: RunnerServices | None = None,
        timeout: float = 300,
        cleanup_timeout: float = 30,
        poll_interval: float = 0.25,
        lead_in: float = 0.0,
        settle: float = 0.0,
    ) -> None:
        self.bus = bus
        self.lead_in = lead_in
        self.settle = settle
        self.services = services
        if services is not None:
            services.gate.require_reservation = True
        self.timeout = timeout
        self.cleanup_timeout = cleanup_timeout
        self.poll_interval = poll_interval
        self.owner = uuid4().hex
        self._tasks: set[asyncio.Task[None]] = set()
        self._starts: set[asyncio.Task[int]] = set()
        self._children: dict[int, set[asyncio.Task[Any]]] = {}
        self._closing = False

    async def start(
        self,
        spec_id: int,
        user_id: str,
        responder: Responder,
        seed: int,
        *,
        mode: RunMode = RunMode.training,
        approval_policy: ApprovalPolicy = ApprovalPolicy.manual,
        benchmark_id: int | None = None,
    ) -> int:
        services = self.services
        if self._closing:
            raise RunnerUnavailable("Runner is shutting down")
        if services is None or responder not in services.responders:
            raise RunnerUnavailable("Runner integrations are not configured")
        task = asyncio.create_task(
            self._start_owned(
                spec_id, user_id, responder, seed, services, mode, approval_policy, benchmark_id
            )
        )
        self._starts.add(task)
        task.add_done_callback(self._start_done)
        return await asyncio.shield(task)

    def _start_done(self, task: asyncio.Task[int]) -> None:
        self._starts.discard(task)
        if not task.cancelled():
            task.exception()

    async def _start_owned(
        self,
        spec_id: int,
        user_id: str,
        responder: Responder,
        seed: int,
        services: RunnerServices,
        mode: RunMode,
        approval_policy: ApprovalPolicy,
        benchmark_id: int | None,
    ) -> int:
        run_id, command_count, deadline = await run_in_threadpool(
            run_lock.claim,
            spec_id,
            user_id,
            responder,
            seed,
            self.owner,
            self.timeout,
            mode=mode,
            approval_policy=approval_policy,
            benchmark_id=benchmark_id,
            tool_calls_cap=services.tool_calls_cap(responder),
        )
        remaining = max(0, (deadline - datetime.now(UTC)).total_seconds())
        task = asyncio.create_task(
            self._supervise(run_id, command_count, responder, services, remaining)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return run_id

    def _track_child(self, run_id: int, task: asyncio.Task[Any]) -> None:
        self._children.setdefault(run_id, set()).add(task)

        def done(completed: asyncio.Task[Any]) -> None:
            children = self._children[run_id]
            children.discard(completed)
            if not children:
                self._children.pop(run_id)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(done)

    async def _work(
        self, run_id: int, command_count: int, responder: Responder, services: RunnerServices
    ) -> RunStatus:
        if self._closing or await run_in_threadpool(run_lock.stopping, run_id, self.owner):
            return RunStatus.stopped
        # The runner must never be dropped as a slow subscriber: it only reads while it waits.
        with self.bus.subscribe(run_id, capacity=RUNNER_QUEUE_CAPACITY) as events:
            await services.traffic.start(run_id)
            held: list[Event] = []
            if not await self._lead_in(run_id, events, held):
                return RunStatus.stopped
            for sequence in range(command_count):
                if await run_in_threadpool(run_lock.stopping, run_id, self.owner):
                    return RunStatus.stopped
                if not await run_in_threadpool(self._inject, run_id, sequence, services.gate):
                    return RunStatus.stopped
            if await run_in_threadpool(run_lock.stopping, run_id, self.owner, running=True):
                return RunStatus.stopped
            while (event := held.pop(0) if held else await events.get()) is not None:
                if event.type == "alert":
                    if await run_in_threadpool(run_lock.stopping, run_id, self.owner):
                        return RunStatus.stopped
                    result = await services.responders[responder](run_id)
                    if result is not None:
                        await run_in_threadpool(run_lock.record_result, run_id, self.owner, result)
                    # Strategies may return after proposing a fix. Keep manual approvals open
                    # while the supervisor still owns the run and its deadline; one left
                    # undecided past its 20 s is denied here (there is no background timer).
                    while await run_in_threadpool(self._has_pending_actions, run_id, services.gate):
                        await asyncio.sleep(self.poll_interval)
                    if not await services.referee.recovered(run_id):
                        return RunStatus.unresolved
                    # Keep traffic on a little longer so the console's readings settle back to
                    # baseline before the run ends. Scoring times mitigation from the fix itself.
                    await self._pause(run_id, self.settle)
                    return RunStatus.recovered
            log.warning("Run %s lost its event subscription before the first alert", run_id)
            return RunStatus.unresolved

    @staticmethod
    def _has_pending_actions(run_id: int, gate: ApprovalGate) -> bool:
        with SessionLocal.begin() as db:
            gate.expire_pending(db, run_id)
            return (
                db.scalar(
                    select(Action.id)
                    .where(Action.run_id == run_id, Action.status == ActionStatus.pending)
                    .limit(1)
                )
                is not None
            )

    async def _supervise(
        self,
        run_id: int,
        command_count: int,
        responder: Responder,
        services: RunnerServices,
        remaining: float,
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + remaining
        work = asyncio.create_task(self._work(run_id, command_count, responder, services))
        self._track_child(run_id, work)
        outcome = RunStatus.unresolved
        try:
            try:
                while True:
                    if self._closing or await run_in_threadpool(
                        run_lock.stopping, run_id, self.owner
                    ):
                        outcome = RunStatus.stopped
                        break
                    time_left = deadline - loop.time()
                    if time_left <= 0:
                        outcome = RunStatus.timed_out
                        break
                    done, _ = await asyncio.wait({work}, timeout=min(time_left, self.poll_interval))
                    if done:
                        if not work.cancelled():
                            outcome = work.result()
                        break
            except Exception:
                log.exception("Run %s failed during execution", run_id)

            await run_in_threadpool(run_lock.begin_cleanup, run_id, self.owner, outcome)
            if not work.done():
                work.cancel()
            if not await self._bounded_cleanup(run_id, work, services):
                await run_in_threadpool(run_lock.require_recovery, run_id, self.owner)
                return
            await run_in_threadpool(run_lock.finish, run_id, self.owner)
            await self._grade(run_id, services)
        except Exception:
            # The durable reservation is retained when cleanup or finalization is uncertain.
            log.exception("Run %s requires environment recovery", run_id)
            await run_in_threadpool(run_lock.require_recovery, run_id, self.owner)
        finally:
            if not work.done():
                work.cancel()

    async def _bounded_cleanup(
        self, run_id: int, work: asyncio.Task[RunStatus] | None, services: RunnerServices
    ) -> bool:
        async def cleanup() -> bool:
            if work is not None:
                await asyncio.gather(work, return_exceptions=True)
            await run_in_threadpool(self._cancel_pending, run_id, services.gate)
            await services.traffic.stop(run_id)
            return await services.referee.quiesce(run_id) and await services.referee.restore(
                run_id, self.owner
            )

        task = asyncio.create_task(cleanup())
        self._track_child(run_id, task)
        try:
            done, _ = await asyncio.wait({task}, timeout=self.cleanup_timeout)
            return task.result() if done and not task.cancelled() else False
        finally:
            if not task.done():
                task.cancel()

    async def recover(self, run_id: int, previous_owner: str) -> bool:
        """Operator-only hook. The previous worker must be shut down first."""
        services = self.services
        if services is None:
            raise RuntimeError("Runner integrations are not configured")
        if any(not task.done() for task in self._children.get(run_id, ())):
            return False
        await run_in_threadpool(run_lock.take_for_recovery, run_id, previous_owner, self.owner)
        try:
            if await self._bounded_cleanup(run_id, None, services):
                await run_in_threadpool(run_lock.finish, run_id, self.owner)
                await self._grade(run_id, services)
                return True
        except Exception:
            log.exception("Recovery for run %s failed", run_id)
        await run_in_threadpool(run_lock.require_recovery, run_id, self.owner)
        return False

    async def _grade(self, run_id: int, services: RunnerServices) -> None:
        try:
            await services.referee.grade(run_id)
        except Exception:
            log.exception("Grading for run %s remains pending", run_id)
        if services.postmortem is None:
            return
        try:
            await services.postmortem(run_id)
        except Exception:
            # A missing postmortem never affects the run's outcome or the environment lock.
            log.exception("Postmortem for run %s was not written", run_id)

    async def _lead_in(
        self, run_id: int, events: "asyncio.Queue[Event | None]", held: list[Event]
    ) -> bool:
        """Let traffic run on the healthy store first. False if the run was stopped meanwhile.

        Keeps reading the bus while it waits: at one telemetry window a second, an unread
        subscription fills up within the lead-in and the bus drops it as a slow subscriber,
        which used to end the run unresolved right after injection. Alerts are kept for later.
        """
        loop = asyncio.get_running_loop()
        until = loop.time() + self.lead_in
        next_check = loop.time() + self.poll_interval
        while (left := until - loop.time()) > 0:
            batch: list[Event | None] = []
            try:
                batch.append(await asyncio.wait_for(events.get(), min(self.poll_interval, left)))
            except TimeoutError:
                pass
            # Drain everything already queued in one go.
            while not events.empty():
                batch.append(events.get_nowait())
            for event in batch:
                if event is None:
                    log.warning("Run %s lost its event subscription during the lead-in", run_id)
                    return False
                if event.type == "alert":
                    held.append(event)
            # Check for a stop on a timer, not per event: telemetry rarely pauses.
            if loop.time() >= next_check:
                next_check = loop.time() + self.poll_interval
                if await run_in_threadpool(run_lock.stopping, run_id, self.owner):
                    return False
        return True

    async def _pause(self, run_id: int, seconds: float) -> None:
        """Wait, ending early if the run is stopped."""
        loop = asyncio.get_running_loop()
        until = loop.time() + seconds
        while (left := until - loop.time()) > 0:
            await asyncio.sleep(min(self.poll_interval, left))
            if await run_in_threadpool(run_lock.stopping, run_id, self.owner):
                return

    def _inject(self, run_id: int, sequence: int, gate: ApprovalGate) -> bool:
        with SessionLocal.begin() as db:
            intent = mark_dispatched(db, run_id, self.owner, sequence)
        if intent is None:
            return False

        with SessionLocal.begin() as db:
            lock_target_writes(db, run_id)
            # Stop or recovery can win between the journal commit and admission.
            if not can_dispatch(db, run_id, self.owner):
                return False
            name, settings = intent
            command = Command.from_saved(
                name, {**settings, "operation_id": operation_id(run_id, sequence, "apply")}
            )
            action = gate.submit(db, run_id, command, ActionOrigin.system)
            if action.status is ActionStatus.executed:
                item = db.get(RunMutation, (run_id, sequence))
                assert item is not None
                item.applied_at = datetime.now(UTC)
        if action.status is not ActionStatus.executed:
            raise RuntimeError("Scenario command did not execute")
        return True

    @staticmethod
    def _cancel_pending(run_id: int, gate: ApprovalGate) -> None:
        with SessionLocal.begin() as db:
            lock_target_writes(db, run_id)
            gate.cancel_pending(db, run_id)

    async def shutdown(self) -> None:
        # Give supervisors time to verify baseline before the process exits.
        self._closing = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cleanup_timeout
        if self._starts:
            await asyncio.wait(tuple(self._starts), timeout=self.cleanup_timeout)
        if self._tasks:
            await asyncio.wait(tuple(self._tasks), timeout=max(0, deadline - loop.time()))

    def active_tasks(self) -> set[asyncio.Task[Any]]:
        """Work that may still use the application-owned adapters after shutdown."""
        tasks: set[asyncio.Task[Any]] = {*self._starts, *self._tasks}
        for children in self._children.values():
            tasks.update(children)
        return {task for task in tasks if not task.done()}
