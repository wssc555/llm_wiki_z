"""Turn cancellation — port of ``agent/cancel.rs``.

The registry is backend-owned so UI disconnects, API clients, and MCP clients
all observe the same run cancellation semantics. Keys normalize ``/`` and ``\\``
to ``_`` so a project id that is a path cannot forge another project's key.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator

CANCELLED_MESSAGE = "Agent turn cancelled"


class AgentTurnCancelled(Exception):
    """Raised when a cancellation token is already set (Rust: ``Err(String)``)."""

    def __init__(self, message: str = CANCELLED_MESSAGE) -> None:
        super().__init__(message)


class AgentCancellationToken:
    """One run's flag; dropping the token unregisters it, like Rust's ``Drop``."""

    def __init__(self, event: asyncio.Event | threading.Event, key: str, registry: dict) -> None:
        self._event = event
        self._key = key
        self._registry = registry
        self._closed = False

    @property
    def key(self) -> str:
        return self._key

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self.is_cancelled():
            raise AgentTurnCancelled

    async def cancelled(self) -> None:
        """Await until the token trips (a thread-owned flag waits off-loop)."""
        event = self._event
        if isinstance(event, asyncio.Event):
            await event.wait()
            return
        await asyncio.to_thread(event.wait)

    def finish(self) -> None:
        """Normal completion path; ``close`` is the safety net."""
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._registry.pop(self._key, None)


class AgentCancellationRegistry:
    """Map of ``project::session::run`` to an active flag."""

    def __init__(self) -> None:
        self._tokens: dict[str, asyncio.Event | threading.Event] = {}
        self._lock = threading.Lock()

    def start(self, project_id: str, session_id: str, run_id: str) -> AgentCancellationToken:
        event = asyncio.Event()
        key = cancel_key(project_id, session_id, run_id)
        with self._lock:
            self._tokens[key] = event
        return AgentCancellationToken(event, key, self._tokens)

    def cancel(
        self,
        project_id: str,
        session_id: str,
        run_id: str | None = None,
    ) -> bool:
        prefix = f"{normalize_key(project_id)}::{normalize_key(session_id)}::"
        with self._lock:
            if run_id is not None:
                event = self._tokens.get(cancel_key(project_id, session_id, run_id))
            else:
                event = next(
                    (value for key, value in self._tokens.items() if key.startswith(prefix)),
                    None,
                )
        if event is None:
            return False
        _set_event(event)
        return True

    def finish(self, project_id: str, session_id: str, run_id: str) -> None:
        with self._lock:
            self._tokens.pop(cancel_key(project_id, session_id, run_id), None)

    def active_keys(self) -> Iterator[str]:
        with self._lock:
            return iter(tuple(self._tokens))


def _set_event(event: asyncio.Event | threading.Event) -> None:
    # ``asyncio.Event.set`` is only safe from the owning loop; cancellation is
    # requested from an HTTP handler on that same loop, so a plain set matches
    # Rust's ``AtomicBool::store``.
    event.set()


def cancel_key(project_id: str, session_id: str, run_id: str) -> str:
    return (
        f"{normalize_key(project_id)}::{normalize_key(session_id)}::{normalize_key(run_id)}"
    )


def normalize_key(value: str) -> str:
    return value.replace("\\", "_").replace("/", "_")
