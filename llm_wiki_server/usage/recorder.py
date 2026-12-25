"""Non-blocking usage event recorder with batched SQLite writes.

Hooks call :meth:`UsageRecorder.record` with an in-memory :class:`UsageEvent`.
A single background task resolves token counts, redacts payloads and batch
writes rows every ``flush_interval`` seconds or ``batch_size`` events. Any
failure is swallowed and counted in ``dropped_count`` — usage logging must
never affect an LLM request.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import redact, tokens
from .schema import UsageStore

logger = logging.getLogger(__name__)

DEFAULT_MAX_QUEUE_SIZE = 1000
DEFAULT_BATCH_SIZE = 50
DEFAULT_FLUSH_INTERVAL = 0.5


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_from_ms(ms: int) -> str:
    return (
        datetime.fromtimestamp(ms / 1000.0, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@dataclass(slots=True)
class UsageEvent:
    """One completed (or failed/cancelled) LLM request."""

    source: str
    provider: str
    model: str
    started_at_ms: int
    request_kind: str = "chat"
    stream: bool = False
    status: str = "ok"
    duration_ms: int | None = None
    first_token_ms: int | None = None
    request_body: Any = None
    response_body: str | None = None
    usage_input: int | None = None
    usage_output: int | None = None
    completion_text: str | None = None
    error: str | None = None


def build_row(event: UsageEvent) -> dict[str, Any]:
    """Convert an event into a DB row (redaction + token resolution)."""
    usage_hint: tuple[int | None, int | None] | None = None
    if event.usage_input is not None or event.usage_output is not None:
        usage_hint = (event.usage_input, event.usage_output)

    completion_text = event.completion_text
    if usage_hint is None and event.response_body:
        analyzed_usage, analyzed_text = tokens.analyze_response_text(event.response_body)
        if analyzed_usage is not None:
            usage_hint = analyzed_usage
        if completion_text is None:
            completion_text = analyzed_text
    elif completion_text is None and event.response_body:
        _, analyzed_text = tokens.analyze_response_text(event.response_body)
        completion_text = analyzed_text

    input_tokens, output_tokens, token_source = tokens.resolve_usage(
        event.provider,
        event.request_body,
        model=event.model,
        usage_hint=usage_hint,
        completion_text=completion_text,
        response_text=event.response_body,
        request_kind=event.request_kind,
    )

    started_at = iso_from_ms(event.started_at_ms)
    ended_at_ms = (
        int(event.started_at_ms) + int(event.duration_ms)
        if event.duration_ms is not None and int(event.duration_ms) >= 0
        else None
    )
    ended_at = iso_from_ms(ended_at_ms) if ended_at_ms is not None else None
    return {
        "started_at": started_at,
        "started_at_ms": int(event.started_at_ms),
        "ended_at": ended_at,
        "ended_at_ms": ended_at_ms,
        "source": event.source,
        "provider": event.provider or "unknown",
        "model": event.model or "",
        "request_kind": event.request_kind,
        "stream": 1 if event.stream else 0,
        "status": event.status,
        "duration_ms": event.duration_ms,
        "first_token_ms": event.first_token_ms,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "token_source": token_source,
        "request_body": redact.redact_request_body(event.request_body),
        "response_body": redact.redact_response_body(event.response_body),
        "error": redact.redact_error(event.error),
        "created_at": iso_from_ms(now_ms()),
    }


class UsageRecorder:
    """Queue + background batch writer for :class:`UsageEvent`."""

    def __init__(
        self,
        store: UsageStore,
        *,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
    ) -> None:
        self.store = store
        self.batch_size = max(1, batch_size)
        self.flush_interval = max(0.01, flush_interval)
        self._queue: asyncio.Queue[UsageEvent | None] = asyncio.Queue(maxsize=max_queue_size)
        self.dropped_count = 0
        self._worker: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._busy = False

    # -- public API --------------------------------------------------------

    def record(self, event: UsageEvent) -> None:
        """Enqueue an event without blocking; drops the oldest entry if full."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._record_sync(event)
            return
        if self._stopping:
            self.dropped_count += 1
            return
        if self._worker is None or self._worker.done() or self._loop is not loop:
            self._loop = loop
            self._worker = loop.create_task(self._run(), name="usage-recorder")
        self._idle.clear()
        self._enqueue(event)

    def _enqueue(self, event: UsageEvent) -> None:
        try:
            self._queue.put_nowait(event)
            return
        except asyncio.QueueFull:
            pass
        # Full: discard the oldest item and keep the newest record.
        self.dropped_count += 1
        try:
            self._queue.get_nowait()
            self._queue.task_done()
        except asyncio.QueueEmpty:  # pragma: no cover - race safety
            pass
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:  # pragma: no cover - race safety
            self.dropped_count += 1

    def _record_sync(self, event: UsageEvent) -> None:
        """Fallback for callers without a running loop (sync tests/scripts)."""
        try:
            self.store.insert_many([build_row(event)])
        except Exception:  # noqa: BLE001
            logger.exception("[usage] failed to persist usage event")
            self.dropped_count += 1

    async def start(self) -> None:
        self._stopping = False
        loop = asyncio.get_running_loop()
        self._loop = loop
        if self._worker is None or self._worker.done():
            self._worker = loop.create_task(self._run(), name="usage-recorder")

    async def stop(self) -> None:
        """Flush queued events and stop the background task."""
        self._stopping = True
        worker = self._worker
        if worker is None or worker.done():
            # Drain synchronously if events were queued without a worker.
            pending: list[UsageEvent] = []
            while not self._queue.empty():
                item = self._queue.get_nowait()
                self._queue.task_done()
                if item is not None:
                    pending.append(item)
            if pending:
                await self._flush(pending)
            self._worker = None
            self._idle.set()
            return
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)
        with contextlib.suppress(asyncio.CancelledError):  # pragma: no cover
            await worker
        self._worker = None
        self._idle.set()

    async def flush(self) -> None:
        """Wait until every queued event has been written (tests / shutdown)."""
        while not self._idle.is_set():
            await self._idle.wait()

    # -- worker ------------------------------------------------------------

    def _take_ready_batch(self) -> list[UsageEvent] | None:
        """Drain currently queued events (called by worker before sleeping)."""
        batch: list[UsageEvent] = []
        while len(batch) < self.batch_size:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._queue.task_done()
            if item is None:
                self._stopping = True
                break
            batch.append(item)
        return batch or None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                batch = self._take_ready_batch()
                if batch is None:
                    if self._stopping:
                        break
                    first = await self._queue.get()
                    self._queue.task_done()
                    if first is None:
                        self._stopping = True
                        break
                    batch = [first]
                    deadline = loop.time() + self.flush_interval
                    while len(batch) < self.batch_size:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        try:
                            item = await asyncio.wait_for(self._queue.get(), timeout=remaining)
                        except TimeoutError:
                            break
                        self._queue.task_done()
                        if item is None:
                            self._stopping = True
                            break
                        batch.append(item)
                self._busy = True
                try:
                    await self._flush(batch)
                finally:
                    self._busy = False
                if self._queue.empty() and not self._busy:
                    self._idle.set()
                if self._stopping and self._queue.empty():
                    break
        except asyncio.CancelledError:  # pragma: no cover - shutdown race
            raise
        except Exception:  # pragma: no cover - defensive
            logger.exception("[usage] recorder worker crashed")
        finally:
            self._idle.set()

    async def _flush(self, batch: list[UsageEvent]) -> None:
        rows: list[dict[str, Any]] = []
        for event in batch:
            try:
                rows.append(build_row(event))
            except Exception:  # noqa: BLE001 - malformed event must not stall queue
                logger.exception("[usage] failed to build usage row")
                self.dropped_count += 1
        if not rows:
            return
        try:
            await asyncio.to_thread(self._write_rows, rows)
        except Exception:  # noqa: BLE001 - SQLite failure must not break callers
            logger.exception("[usage] failed to write %d usage rows", len(rows))
            self.dropped_count += len(rows)

    def _write_rows(self, rows: list[dict[str, Any]]) -> None:
        self.store.insert_many(rows)
