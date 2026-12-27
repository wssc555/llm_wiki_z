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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

USAGE_DB_FILENAME = "usage.sqlite3"

DEFAULT_RETENTION_DAYS = 30
DAY_MS = 24 * 60 * 60 * 1000
ROLLING_WINDOW_MS = 60_000
ALLOWED_METRIC_WINDOW_MS = (60_000, 300_000, 3_600_000)
MAX_TIMESERIES_BUCKETS = 2_000
MAX_TIMESERIES_RANGE_MS = 366 * DAY_MS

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
  ended_at_ms     INTEGER,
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
    "ended_at_ms",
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


def parse_iso_ms(value: Any) -> int | None:
    """Parse an ISO-8601 timestamp (the persisted ``ended_at`` form)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(parsed.timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def _valid_ended_at_ms(ended_at_ms: Any, started_at_ms: Any) -> int | None:
    try:
        ended = int(ended_at_ms)
        started = int(started_at_ms)
    except (TypeError, ValueError):
        return None
    if ended <= 0 or ended < started:
        return None
    return ended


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
            self._migrate_completion_time()
            self._conn.commit()

    def _migrate_completion_time(self) -> None:
        """Add + backfill ``ended_at_ms`` without fabricating missing completion times."""
        columns = {
            str(row[1])
            for row in self._conn.execute("PRAGMA table_info(llm_usage_logs)").fetchall()
        }
        if "ended_at_ms" not in columns:
            self._conn.execute("ALTER TABLE llm_usage_logs ADD COLUMN ended_at_ms INTEGER")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_ended_at_ms ON llm_usage_logs(ended_at_ms DESC)"
        )
        rows = self._conn.execute(
            "SELECT id, started_at_ms, ended_at FROM llm_usage_logs WHERE ended_at_ms IS NULL"
        ).fetchall()
        for row in rows:
            parsed = parse_iso_ms(row["ended_at"])
            valid = _valid_ended_at_ms(parsed, row["started_at_ms"])
            if valid is not None:
                self._conn.execute(
                    "UPDATE llm_usage_logs SET ended_at_ms = ? WHERE id = ?",
                    (valid, int(row["id"])),
                )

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
            "ended_at_ms",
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
        normalized: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            if item.get("ended_at_ms") is None:
                parsed = parse_iso_ms(item.get("ended_at"))
                item["ended_at_ms"] = _valid_ended_at_ms(parsed, item.get("started_at_ms"))
            else:
                item["ended_at_ms"] = _valid_ended_at_ms(
                    item.get("ended_at_ms"), item.get("started_at_ms")
                )
            normalized.append(item)
        values = [tuple(row.get(col) for col in columns) for row in normalized]
        with self._lock:
            self._conn.executemany(sql, values)
            self._conn.commit()
        return len(values)

    def _filter_clauses(
        self,
        *,
        source: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        status: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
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
        return clauses, params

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
        filter_clauses, filter_params = self._filter_clauses(
            source=source, provider=provider, model=model, status=status
        )
        clauses.extend(filter_clauses)
        params.extend(filter_params)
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
    ) -> dict[str, Any]:
        """Aggregate completed requests whose completion time falls in the window.

        Long requests only enter the rolling window when they finish; rows with
        a missing/invalid completion time stay in totals/list but never enter
        a timed window (no fabricated completion timeline).
        """
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        window = int(window_ms)
        if window <= 0:
            raise ValueError("window_ms must be positive")
        cutoff = now - window
        token_expr = "(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0))"
        with self._lock:
            window_row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(" + token_expr + "), 0) "
                "FROM llm_usage_logs WHERE ended_at_ms IS NOT NULL "
                "AND ended_at_ms > ? AND ended_at_ms <= ?",
                (cutoff, now),
            ).fetchone()
            totals_row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(" + token_expr + "), 0) FROM llm_usage_logs"
            ).fetchone()
        count = int(window_row[0] or 0)
        tokens = int(window_row[1] or 0)
        scale = 60_000.0 / window
        return {
            "rpm": round(count * scale, 2),
            "tpm": round(tokens * scale, 2),
            "requestsInWindow": count,
            "tokensInWindow": tokens,
            "windowMs": window,
            "totalRequests": int(totals_row[0] or 0),
            "totalTokens": int(totals_row[1] or 0),
        }

    def query_timeseries(
        self,
        *,
        bucket_ms: int,
        start_ms: int,
        end_ms: int,
        bucket_origin_ms: int | None = None,
        source: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, int]]:
        """Completion-time token/request buckets.

        Buckets align to epoch multiples by default. When ``bucket_origin_ms``
        is provided it must equal ``start_ms`` and buckets start at that point.
        """
        bucket = int(bucket_ms)
        start = int(start_ms)
        end = int(end_ms)
        if bucket <= 0:
            raise ValueError("bucketMs must be positive")
        if start >= end:
            raise ValueError("startMs must be less than endMs")
        if end - start > MAX_TIMESERIES_RANGE_MS:
            raise ValueError("time range exceeds maximum")
        origin: int | None = None
        if bucket_origin_ms is not None:
            origin = int(bucket_origin_ms)
            if origin != start:
                raise ValueError("bucketOriginMs must equal startMs")
            first_bucket = start
            last_bucket = start + ((end - 1 - start) // bucket) * bucket
        else:
            first_bucket = (start // bucket) * bucket
            last_bucket = ((end - 1) // bucket) * bucket
        if (last_bucket - first_bucket) // bucket + 1 > MAX_TIMESERIES_BUCKETS:
            raise ValueError("too many buckets")
        clauses = ["ended_at_ms IS NOT NULL", "ended_at_ms >= ?", "ended_at_ms < ?"]
        params: list[Any] = [start, end]
        filter_clauses, filter_params = self._filter_clauses(
            source=source, provider=provider, model=model, status=status
        )
        clauses.extend(filter_clauses)
        params.extend(filter_params)
        token_expr = "(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0))"
        if origin is not None:
            sql = (
                "SELECT ((ended_at_ms - ?) / ?) AS bucket_index, COUNT(*), "
                "COALESCE(SUM(" + token_expr + "), 0) "
                "FROM llm_usage_logs WHERE " + " AND ".join(clauses) +
                " GROUP BY bucket_index ORDER BY bucket_index"
            )
            query_params: list[Any] = [start, bucket, *params]
        else:
            sql = (
                "SELECT ended_at_ms - (ended_at_ms % ?) AS bucket_start, COUNT(*), "
                "COALESCE(SUM(" + token_expr + "), 0) "
                "FROM llm_usage_logs WHERE " + " AND ".join(clauses) +
                " GROUP BY bucket_start ORDER BY bucket_start"
            )
            query_params = [bucket, *params]
        with self._lock:
            rows = self._conn.execute(sql, query_params).fetchall()
        if origin is not None:
            counts = {
                first_bucket + int(row[0]) * bucket: (int(row[1] or 0), int(row[2] or 0))
                for row in rows
            }
        else:
            counts = {int(row[0]): (int(row[1] or 0), int(row[2] or 0)) for row in rows}
        buckets: list[dict[str, int]] = []
        cursor = first_bucket
        while cursor < end:
            requests, tokens = counts.get(cursor, (0, 0))
            buckets.append({
                "bucketStart": cursor,
                "requests": requests,
                "tokens": tokens,
            })
            cursor += bucket
        return buckets

    def cleanup_expired(
        self,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        now_ms: int | None = None,
    ) -> int:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = now - max(0, int(retention_days)) * DAY_MS
        return self.delete_before(cutoff)
