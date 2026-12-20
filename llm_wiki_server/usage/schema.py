"""SQLite persistence for LLM usage logs.

A dedicated ``usage.sqlite3`` next to ``app-state.json`` keeps the global
(app-level) log independent from project switching. One connection is shared
behind a lock (``check_same_thread=False``): the recorder writes from a single
background task and API reads go through ``asyncio.to_thread``, so every
operation is serialized.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

USAGE_DB_FILENAME = "usage.sqlite3"

DEFAULT_RETENTION_DAYS = 30
DAY_MS = 24 * 60 * 60 * 1000
ROLLING_WINDOW_MS = 60_000

DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 500

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS llm_usage_logs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at      TEXT    NOT NULL,
  started_at_ms   INTEGER NOT NULL,
  ended_at        TEXT,
  source          TEXT    NOT NULL,
  provider        TEXT    NOT NULL,
  model           TEXT    NOT NULL,
  request_kind    TEXT    NOT NULL,
  stream          INTEGER NOT NULL DEFAULT 0,
  status          TEXT    NOT NULL,
  duration_ms     INTEGER,
  first_token_ms  INTEGER,
  input_tokens    INTEGER,
  output_tokens   INTEGER,
  token_source    TEXT    NOT NULL,
  request_body    TEXT,
  response_body   TEXT,
  error           TEXT,
  created_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_started_ms ON llm_usage_logs(started_at_ms DESC);
CREATE INDEX IF NOT EXISTS idx_usage_provider_model ON llm_usage_logs(provider, model);
"""

LIST_COLUMNS = (
    "id",
    "started_at",
    "started_at_ms",
    "ended_at",
    "source",
    "provider",
    "model",
    "request_kind",
    "stream",
    "status",
    "duration_ms",
    "first_token_ms",
    "input_tokens",
    "output_tokens",
    "token_source",
    "error",
)

DETAIL_COLUMNS = LIST_COLUMNS + ("request_body", "response_body", "created_at")


class UsageStore:
    """Thin synchronous wrapper around the usage SQLite database."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if self.path.parent and not self.path.parent.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # WAL is best-effort (some filesystems reject it).
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock, contextlib.suppress(sqlite3.Error):
            self._conn.close()

    def insert_many(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        columns = (
            "started_at",
            "started_at_ms",
            "ended_at",
            "source",
            "provider",
            "model",
            "request_kind",
            "stream",
            "status",
            "duration_ms",
            "first_token_ms",
            "input_tokens",
            "output_tokens",
            "token_source",
            "request_body",
            "response_body",
            "error",
            "created_at",
        )
        placeholders = ", ".join("?" for _ in columns)
        sql = (
            f"INSERT INTO llm_usage_logs ({', '.join(columns)}) VALUES ({placeholders})"
        )
        values = [tuple(row.get(col) for col in columns) for row in rows]
        with self._lock:
            self._conn.executemany(sql, values)
            self._conn.commit()
        return len(values)

    def query_logs(
        self,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        source: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        status: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if start_ms is not None:
            clauses.append("started_at_ms >= ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("started_at_ms <= ?")
            params.append(int(end_ms))
        if source:
            clauses.append("source = ?")
            params.append(source)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        if model:
            clauses.append("model = ?")
            params.append(model)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        select_cols = ", ".join(LIST_COLUMNS)
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM llm_usage_logs{where}", params
                ).fetchone()[0]
            )
            cursor = self._conn.execute(
                f"SELECT {select_cols} FROM llm_usage_logs{where} "
                "ORDER BY started_at_ms DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            )
            rows = [dict(row) for row in cursor.fetchall()]
        return rows, total

    def get_log(self, log_id: int) -> dict[str, Any] | None:
        select_cols = ", ".join(DETAIL_COLUMNS)
        with self._lock:
            row = self._conn.execute(
                f"SELECT {select_cols} FROM llm_usage_logs WHERE id = ?", (int(log_id),)
            ).fetchone()
        return dict(row) if row is not None else None

    def delete_before(self, cutoff_ms: int) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM llm_usage_logs WHERE started_at_ms < ?", (int(cutoff_ms),)
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def distinct_facets(self) -> dict[str, list[str]]:
        with self._lock:
            providers = [
                row[0]
                for row in self._conn.execute(
                    "SELECT DISTINCT provider FROM llm_usage_logs ORDER BY provider"
                ).fetchall()
            ]
            models = [
                row[0]
                for row in self._conn.execute(
                    "SELECT DISTINCT model FROM llm_usage_logs ORDER BY model"
                ).fetchall()
            ]
        return {"providers": providers, "models": models}

    def rolling_metrics(
        self, now_ms: int | None = None, window_ms: int = ROLLING_WINDOW_MS
    ) -> dict[str, int]:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = now - int(window_ms)
        token_expr = "(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0))"
        with self._lock:
            window_row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(" + token_expr + "), 0) "
                "FROM llm_usage_logs WHERE started_at_ms > ? AND started_at_ms <= ?",
                (cutoff, now),
            ).fetchone()
            totals_row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(" + token_expr + "), 0) FROM llm_usage_logs"
            ).fetchone()
        return {
            "rpm": int(window_row[0] or 0),
            "tpm": int(window_row[1] or 0),
            "totalRequests": int(totals_row[0] or 0),
            "totalTokens": int(totals_row[1] or 0),
        }

    def cleanup_expired(
        self,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        now_ms: int | None = None,
    ) -> int:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = now - max(0, int(retention_days)) * DAY_MS
        return self.delete_before(cutoff)
