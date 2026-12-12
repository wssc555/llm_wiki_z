"""Per-project chat sessions — port of ``agent/session.rs``.

Only the in-memory map is bounded (128 sessions); session files stay on disk so
API/MCP callers can resume old conversations without the desktop UI keeping
every session hot. Turn history is capped at 40 messages.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_SESSION_MESSAGES = 40
MAX_CACHED_SESSIONS = 128


@dataclass(slots=True)
class AgentSessionMessage:
    role: str
    content: str
    timestamp: int

    def to_json(self) -> dict[str, Any]:
        return {"role": self.role, "content": self.content, "timestamp": self.timestamp}


@dataclass(slots=True)
class AgentSession:
    session_id: str = ""
    project_id: str = ""
    messages: list[AgentSessionMessage] = field(default_factory=list)
    updated_at: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "projectId": self.project_id,
            "messages": [message.to_json() for message in self.messages],
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_json(cls, data: Any) -> AgentSession | None:
        if not isinstance(data, dict):
            return None
        raw_messages = data.get("messages")
        messages: list[AgentSessionMessage] = []
        if isinstance(raw_messages, list):
            for item in raw_messages:
                if not isinstance(item, dict):
                    continue
                messages.append(
                    AgentSessionMessage(
                        role=str(item.get("role") or ""),
                        content=str(item.get("content") or ""),
                        timestamp=_as_int(item.get("timestamp")),
                    )
                )
        return cls(
            session_id=str(data.get("sessionId") or ""),
            project_id=str(data.get("projectId") or ""),
            messages=messages,
            updated_at=_as_int(data.get("updatedAt")),
        )


class AgentSessionStore:
    """Thread-safe session cache backed by ``.llm-wiki/agent-sessions/*.json``."""

    def __init__(self) -> None:
        self._sessions: dict[str, AgentSession] = {}
        self._lock = threading.Lock()

    def append_turn(
        self,
        project_path: str,
        project_id: str,
        session_id: str,
        user: str,
        assistant: str,
    ) -> None:
        now = now_ms()
        cache_key = session_cache_key(project_path, session_id)
        with self._lock:
            session = self._sessions.get(cache_key)
            if session is None:
                session = load_session(project_path, session_id) or AgentSession()
            session.session_id = session_id
            session.project_id = project_id
            session.messages.append(AgentSessionMessage("user", user, now))
            session.messages.append(AgentSessionMessage("assistant", assistant, now))
            if len(session.messages) > MAX_SESSION_MESSAGES:
                del session.messages[: len(session.messages) - MAX_SESSION_MESSAGES]
            session.updated_at = now
            self._sessions[cache_key] = session
            save_session(project_path, session)
            trim_session_cache(self._sessions)

    def recent_messages(
        self,
        project_path: str,
        session_id: str,
        limit: int,
    ) -> list[AgentSessionMessage]:
        cache_key = session_cache_key(project_path, session_id)
        with self._lock:
            session = self._sessions.get(cache_key)
            if session is None:
                session = load_session(project_path, session_id)
                if session is not None:
                    self._sessions[cache_key] = session
                    trim_session_cache(self._sessions)
        if session is None:
            session = load_session(project_path, session_id)
        if session is None:
            return []
        start = max(0, len(session.messages) - limit)
        return list(session.messages[start:])

    def list_sessions(self, project_path: str) -> list[AgentSession]:
        directory = Path(project_path) / ".llm-wiki" / "agent-sessions"
        try:
            entries = list(directory.iterdir())
        except OSError:
            return []
        sessions: list[AgentSession] = []
        for entry in entries:
            if entry.suffix != ".json":
                continue
            try:
                raw = entry.read_text(encoding="utf-8")
                parsed = AgentSession.from_json(json.loads(raw))
            except (OSError, ValueError):
                continue
            if parsed is not None:
                sessions.append(parsed)
        sessions.sort(key=lambda session: (session.updated_at, session.session_id), reverse=True)
        return sessions


def session_cache_key(project_path: str, session_id: str) -> str:
    return f"{normalize_project_path(project_path)}::{session_id}"


def normalize_project_path(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def trim_session_cache(cache: dict[str, AgentSession]) -> None:
    if len(cache) <= MAX_CACHED_SESSIONS:
        return
    ordered = sorted(cache.items(), key=lambda item: (item[1].updated_at, item[0]))
    for key, _ in ordered[: len(cache) - MAX_CACHED_SESSIONS]:
        cache.pop(key, None)


def now_ms() -> int:
    return int(time.time() * 1000)


def load_session(project_path: str, session_id: str) -> AgentSession | None:
    path = session_file(project_path, session_id)
    if path is None:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        return AgentSession.from_json(json.loads(raw))
    except (OSError, ValueError):
        return None


def save_session(project_path: str, session: AgentSession) -> None:
    path = session_file(project_path, session.session_id)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(session.to_json(), ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except OSError:
        # Rust propagates this as a String error; session persistence is
        # best-effort on the read path and must never fail a finished turn.
        return


def session_file(project_path: str, session_id: str) -> Path | None:
    sanitized = sanitize_session_id(session_id)
    if sanitized is None:
        return None
    return Path(project_path) / ".llm-wiki" / "agent-sessions" / f"{sanitized}.json"


def sanitize_session_id(session_id: str) -> str | None:
    trimmed = session_id.strip()
    if (
        not trimmed
        or "/" in trimmed
        or "\\" in trimmed
        or ".." in trimmed
        or len(trimmed) > 128
    ):
        return None
    return "".join(
        ch if (ch.isascii() and ch.isalnum()) or ch in "-_." else "_" for ch in trimmed
    )


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0
