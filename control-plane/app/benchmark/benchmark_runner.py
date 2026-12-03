# Runs an unattended sweep of drills (chosen specs x responders x repeats)
# through the same ScenarioRunner every other run uses, one at a time, since
# the environment has exactly one reservation slot. Collects each drill's
# Score via its Run row; GET /benchmarks reads those back directly.

import asyncio
import logging

from starlette.concurrency import run_in_threadpool

from app.db.models import ApprovalPolicy, Benchmark, BenchmarkStatus, Responder, RunMode
from app.db.session import SessionLocal
from app.runner import run_lock
from app.runner.run_lock import EnvironmentBusy
from app.runner.runner import ScenarioRunner

log = logging.getLogger(__name__)


def _read_sweep(benchmark_id: int) -> tuple[list[int], list[Responder], int]:
    with SessionLocal() as db:
        benchmark = db.get(Benchmark, benchmark_id)
        assert benchmark is not None
        return benchmark.spec_ids, benchmark.responders, benchmark.repeats


def _write_status(benchmark_id: int, status: BenchmarkStatus) -> None:
    with SessionLocal.begin() as db:
        benchmark = db.get(Benchmark, benchmark_id, with_for_update=True)
        assert benchmark is not None
        benchmark.status = status


class BenchmarkRunner:
    def __init__(
        self,
        runner: ScenarioRunner,
        poll_interval: float = 0.25,
        start_timeout: float | None = None,
    ) -> None:
        self.runner = runner
        self.poll_interval = poll_interval
        # Long enough for any one ordinary run to time out and clean up.
        self.start_timeout = (
            start_timeout
            if start_timeout is not None
            else runner.timeout + 2 * runner.cleanup_timeout
        )
        self._tasks: set[asyncio.Task[None]] = set()

    # Fire-and-forget entry point for the API: tracks the task so it can't be
    # garbage-collected mid-sweep, and surfaces any unexpected exception to
    # the log instead of silently dropping it.
    def launch(self, benchmark_id: int, user_id: str) -> None:
        task = asyncio.create_task(self.run(benchmark_id, user_id))
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def run(self, benchmark_id: int, user_id: str) -> None:
        spec_ids, responders, repeats = await run_in_threadpool(_read_sweep, benchmark_id)
        await run_in_threadpool(_write_status, benchmark_id, BenchmarkStatus.running)

        try:
            # Same seed across responders for a given repeat, so every
            # responder faces the identical randomized drill for that repeat.
            for seed in range(repeats):
                for spec_id in spec_ids:
                    for responder in responders:
                        run_id = await self._start_with_retry(
                            spec_id, user_id, responder, seed, benchmark_id
                        )
                        await self._await_completion(run_id)
        except Exception:
            log.exception("Benchmark %s failed", benchmark_id)
            await run_in_threadpool(_write_status, benchmark_id, BenchmarkStatus.failed)
            return
        await run_in_threadpool(_write_status, benchmark_id, BenchmarkStatus.completed)

    async def _start_with_retry(
        self, spec_id: int, user_id: str, responder: Responder, seed: int, benchmark_id: int
    ) -> int:
        # The single environment slot may briefly belong to an ordinary
        # training run; wait it out instead of failing the whole sweep. Give
        # up (failing the benchmark via run()) if the slot is stuck in
        # recovery_required, since only an operator can free it, or if it
        # stays busy past start_timeout.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.start_timeout
        while True:
            try:
                return await self.runner.start(
                    spec_id,
                    user_id,
                    responder,
                    seed,
                    mode=RunMode.benchmark,
                    approval_policy=ApprovalPolicy.auto,
                    benchmark_id=benchmark_id,
                )
            except EnvironmentBusy:
                await run_in_threadpool(run_lock.raise_if_recovery_required)
                if loop.time() >= deadline:
                    raise TimeoutError(
                        f"Environment still busy after {self.start_timeout}s"
                    ) from None
                await asyncio.sleep(self.poll_interval)

    # RecoveryRequired propagates to run(), which marks the whole benchmark
    # failed rather than polling a stuck run forever.
    async def _await_completion(self, run_id: int) -> None:
        while await run_in_threadpool(run_lock.outcome, run_id) is None:
            await asyncio.sleep(self.poll_interval)
