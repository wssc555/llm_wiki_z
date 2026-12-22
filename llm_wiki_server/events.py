"""SSE event bus — the Python counterpart of ``host::EventBroadcaster``.

Rust semantics that must survive the port:

* emission is fire-and-forget: zero subscribers never fails a request;
* each subscriber has a bounded queue (``SSE_QUEUE_CAPACITY = 64``) and a slow
  consumer drops events instead of blocking the producer;
* ``/api/v1/events`` sends an SSE comment heartbeat every 10 s so proxies and
  browsers keep the connection open;
* event names are part of the contract (``file-sync://changed`` etc.), so they
  are declared here rather than spelled inline at call sites.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

SSE_QUEUE_CAPACITY = 64
SSE_HEARTBEAT_INTERVAL = 10.0

EVENT_FILE_SYNC_CHANGED = "file-sync://changed"
EVENT_FILE_SYNC_QUEUE_UPDATED = "file-sync://queue-updated"

# Background ingest worker (docs/plans/2026-12-22-background-ingest-worker-design.md §4.4)
EVENT_INGEST_QUEUE_UPDATED = "ingest://queue-updated"
EVENT_INGEST_TRACE = "ingest://trace"
EVENT_INGEST_STATUS = "ingest://status"
EVENT_SCHEDULED_IMPORT_STATUS = "scheduled-import://status"


class EventBus:
    """Fan-out broadcaster usable from both threads and the event loop."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, Any]]] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the serving loop so worker threads can publish into it."""
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[tuple[str, Any]]:
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=SSE_QUEUE_CAPACITY)
        with self._lock:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[tuple[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def emit(self, event: str, payload: Any) -> None:
        """Publish an event; safe to call from a non-loop thread.

        Matches Rust: when a subscriber's queue is full the event is dropped for
        that subscriber, never for the others, and never raises.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._publish(event, payload)
        else:
            loop.call_soon_threadsafe(self._publish, event, payload)

    def _publish(self, event: str, payload: Any) -> None:
        with self._lock:
            queues = list(self._subscribers)
        for queue in queues:
            try:
                queue.put_nowait((event, payload))
            except asyncio.QueueFull:
                continue

    def close(self) -> None:
        with self._lock:
            self._subscribers.clear()


def format_sse(event: str, payload: Any) -> str:
    """Render one SSE frame. ``data`` is always single-line JSON."""
    import json

    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n"


#: Sentinels returned by :func:`wait_sse_item`.
SSE_TIMEOUT = object()
SSE_SHUTDOWN = object()


def app_shutdown_event(app: Any) -> asyncio.Event | None:
    """Server-scoped shutdown signal, set before uvicorn drains connections."""
    return getattr(app.state, "shutdown_event", None)


async def wait_sse_item(
    queue: asyncio.Queue[tuple[str, Any]],
    wait_timeout: float,
    shutdown: asyncio.Event | None = None,
) -> Any:
    """Wait for one queued SSE item, a heartbeat timeout, or server shutdown.

    A plain ``wait_for(queue.get())`` cannot be interrupted until its timeout,
    which is longer than uvicorn's graceful-shutdown window. Waiting on both
    tasks lets an SSE stream close immediately on Ctrl+C instead of being
    force-cancelled after five seconds (which logs an ASGI traceback).
    """
    if shutdown is None:
        try:
            return await asyncio.wait_for(queue.get(), wait_timeout)
        except TimeoutError:
            return SSE_TIMEOUT

    get_task = asyncio.ensure_future(queue.get())
    stop_task = asyncio.ensure_future(shutdown.wait())
    try:
        done, _ = await asyncio.wait(
            {get_task, stop_task}, timeout=wait_timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if stop_task in done:
            return SSE_SHUTDOWN
        if get_task in done:
            return get_task.result()
        return SSE_TIMEOUT
    finally:
        for task in (get_task, stop_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(get_task, stop_task, return_exceptions=True)
