import asyncio
from collections.abc import Collection, Iterator
from contextlib import contextmanager

from app.bus.events import Event

type Subscription = asyncio.Queue[Event | None]


class EventBus:
    """Run-scoped fan-out on the application's event loop.

    Every subscriber gets its own queue and its own copy of each event, so what one subscriber
    asks for never changes what another receives. A subscriber that only cares about some event
    types names them, and the rest never enter its queue.
    """

    def __init__(self) -> None:
        # run id -> {queue: the event types it wants, or None for all of them}
        self._subscriptions: dict[int, dict[Subscription, frozenset[str] | None]] = {}

    @contextmanager
    def subscribe(
        self, run_id: int, capacity: int = 128, types: Collection[str] | None = None
    ) -> Iterator[Subscription]:
        queue: Subscription = asyncio.Queue(maxsize=capacity)
        wanted = frozenset(types) if types is not None else None
        self._subscriptions.setdefault(run_id, {})[queue] = wanted
        try:
            yield queue
        finally:
            self._remove(run_id, queue)

    def _remove(self, run_id: int, queue: Subscription) -> None:
        queues = self._subscriptions.get(run_id)
        if queues is not None:
            queues.pop(queue, None)
            if not queues:
                del self._subscriptions[run_id]

    def publish(self, event: Event) -> None:
        for queue, wanted in tuple(self._subscriptions.get(event.run_id, {}).items()):
            if wanted is not None and event.type not in wanted:
                continue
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
