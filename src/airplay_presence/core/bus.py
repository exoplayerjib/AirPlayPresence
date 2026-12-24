from __future__ import annotations

import logging
import queue
import threading
from typing import Callable, TypeVar

from .events import DomainEvent

log = logging.getLogger("airplay-presence")

T = TypeVar("T")
EventHandler = Callable[[DomainEvent], None]


class EventBus:
    """Thread-safe publish/subscribe bus with optional queued delivery.

    Direct subscribers run immediately on ``publish()`` (outside the bus lock)
    and any consumer queue registered via ``add_queue()`` receives every event
    in FIFO order so coordinator loops can process events on a single thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[type, list[Callable]] = {}
        self._wildcard: list[EventHandler] = []
        self._queues: list[queue.Queue[DomainEvent]] = []

    def subscribe(self, event_type: type[T], handler: Callable[[T], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.setdefault(event_type, []).append(handler)

        def unsubscribe() -> None:
            with self._lock:
                handlers = self._subscribers.get(event_type)
                if handlers and handler in handlers:
                    handlers.remove(handler)

        return unsubscribe

    def subscribe_all(self, handler: EventHandler) -> Callable[[], None]:
        with self._lock:
            self._wildcard.append(handler)

        def unsubscribe() -> None:
            with self._lock:
                if handler in self._wildcard:
                    self._wildcard.remove(handler)

        return unsubscribe

    def add_queue(self, target: queue.Queue[DomainEvent] | None = None) -> queue.Queue[DomainEvent]:
        q: queue.Queue[DomainEvent] = target if target is not None else queue.Queue()
        with self._lock:
            self._queues.append(q)
        return q

    def remove_queue(self, target: queue.Queue[DomainEvent]) -> None:
        with self._lock:
            if target in self._queues:
                self._queues.remove(target)

    def publish(self, event: DomainEvent) -> None:
        with self._lock:
            handlers = list(self._subscribers.get(type(event), ()))
            wildcards = list(self._wildcard)
            queues = list(self._queues)
        for q in queues:
            q.put(event)
        for handler in handlers:
            try:
                handler(event)
            except Exception:
                log.exception("event handler failed for %s", type(event).__name__)
        for handler in wildcards:
            try:
                handler(event)
            except Exception:
                log.exception("wildcard event handler failed for %s", type(event).__name__)
