import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from app.bus.events import Event

type Subscription = asyncio.Queue[Event | None]


class EventBus:
    """Run-scoped fan-out on the application's event loop."""

    def __init__(self) -> None:
        self._subscriptions: dict[int, set[Subscription]] = {}

    @contextmanager
    def subscribe(self, run_id: int, capacity: int = 128) -> Iterator[Subscription]:
        queue: Subscription = asyncio.Queue(maxsize=capacity)
        self._subscriptions.setdefault(run_id, set()).add(queue)
        try:
            yield queue
        finally:
            self._remove(run_id, queue)

    def _remove(self, run_id: int, queue: Subscription) -> None:
        queues = self._subscriptions.get(run_id)
        if queues is not None:
            queues.discard(queue)
            if not queues:
                del self._subscriptions[run_id]

    def publish(self, event: Event) -> None:
        for queue in tuple(self._subscriptions.get(event.run_id, ())):
            if queue.full():
                self._remove(event.run_id, queue)
                self._disconnect(queue)
            else:
                queue.put_nowait(event)

    def close(self) -> None:
        for queues in self._subscriptions.values():
            for queue in queues:
                self._disconnect(queue)
        self._subscriptions.clear()

    @staticmethod
    def _disconnect(queue: Subscription) -> None:
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)
