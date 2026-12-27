"""Unit tests for the SQLite usage store."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from llm_wiki_server.usage.recorder import iso_from_ms
from llm_wiki_server.usage.schema import UsageStore

LEGACY_SCHEMA_SQL = """
CREATE TABLE llm_usage_logs (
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
CREATE INDEX idx_usage_started_ms ON llm_usage_logs(started_at_ms DESC);
"""


def _row(
    started_at_ms: int,
    *,
    duration_ms: int | None = 1000,
    source: str = "agent",
    provider: str = "openai",
    model: str = "gpt-4o",
    status: str = "ok",
    input_tokens: int | None = 10,
    output_tokens: int | None = 5,
    request_body: str | None = '{"ok":1}',
    response_body: str | None = "raw",
) -> dict:
    ended_at_ms = started_at_ms + duration_ms if duration_ms is not None else None
    return {
        "started_at": iso_from_ms(started_at_ms),
        "started_at_ms": started_at_ms,
        "ended_at": iso_from_ms(ended_at_ms) if ended_at_ms is not None else None,
        "ended_at_ms": ended_at_ms,
        "source": source,
        "provider": provider,
        "model": model,
        "request_kind": "chat",
        "stream": 0,
        "status": status,
        "duration_ms": duration_ms,
        "first_token_ms": None,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "token_source": "api",
        "request_body": request_body,
        "response_body": response_body,
        "error": None,
        "created_at": "2026-12-20T00:00:01.000Z",
    }


def test_schema_insert_query_and_filtering(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    base = 1_800_000_000_000
    store.insert_many(
        [
            _row(base, source="agent", provider="openai", model="gpt-4o"),
            _row(base + 1000, source="proxy", provider="anthropic", model="claude"),
            _row(base + 2000, source="embedding", provider="google", model="embed", input_tokens=4, output_tokens=0),
        ]
   )

    # Milliseconds filtering is inclusive on both ends.
    rows, total = store.query_logs(start_ms=base, end_ms=base + 1000)
    assert total == 2
    assert [row["started_at_ms"] for row in rows] == [base + 1000, base]

    rows, total = store.query_logs(source="proxy")
    assert total == 1 and rows[0]["provider"] == "anthropic"
    assert "request_body" not in rows[0]

    rows, total = store.query_logs(provider="openai", model="gpt-4o", status="ok")
    assert total == 1 and rows[0]["model"] == "gpt-4o"

    rows, total = store.query_logs(status="error")
    assert total == 0 and rows == []

    # Pagination preserves newest-first order.
    page, total = store.query_logs(limit=1, offset=1)
    assert total == 3
    assert page[0]["started_at_ms"] == base + 1000

    # Detail keeps bodies.
    detail = store.get_log(page[0]["id"])
    assert detail is not None
    assert detail["request_body"] == '{"ok":1}'
    assert store.get_log(999_999) is None
    store.close()


def test_rolling_60s_rpm_tpm(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    store.insert_many(
        [
            _row(now - 1_000, duration_ms=500, input_tokens=100, output_tokens=50),
            # Long request: started 61s ago, completed 59s ago -> enters on completion.
            _row(now - 61_000, duration_ms=2_000, input_tokens=10, output_tokens=5),
            # Ends exactly on the open left boundary -> outside window.
            _row(now - 60_000, duration_ms=0, input_tokens=70, output_tokens=30),
            # Ends too old -> outside window.
            _row(now - 120_000, duration_ms=1_000, input_tokens=200, output_tokens=100),
        ]
    )
    metrics = store.rolling_metrics(now_ms=now)
    assert metrics["rpm"] == 2
    assert metrics["tpm"] == 165
    assert metrics["requestsInWindow"] == 2
    assert metrics["tokensInWindow"] == 165
    assert metrics["totalRequests"] == 4
    assert metrics["totalTokens"] == 565
    store.close()


def test_rolling_window_normalizes_per_minute(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    store.insert_many([
        _row(now - 10_000, duration_ms=1000, input_tokens=50, output_tokens=50),
    ])
    five_minutes = store.rolling_metrics(now_ms=now, window_ms=300_000)
    assert five_minutes["rpm"] == 0.2
    assert five_minutes["tpm"] == 20.0
    hour = store.rolling_metrics(now_ms=now, window_ms=3_600_000)
    assert hour["rpm"] == round(1 / 60, 2)
    assert hour["tpm"] == round(100 / 60, 2)
    store.close()


def test_rolling_window_keeps_rows_without_completion_time_out(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    store.insert_many([
        _row(now - 10_000, duration_ms=None, input_tokens=99, output_tokens=1),
        _row(now - 10_000, duration_ms=100, input_tokens=1, output_tokens=1),
    ])
    metrics = store.rolling_metrics(now_ms=now)
    assert metrics["rpm"] == 1
    assert metrics["tpm"] == 2
    assert metrics["totalRequests"] == 2
    assert metrics["totalTokens"] == 102
    store.close()


def test_completion_time_backfill_and_timeseries(tmp_path: Path) -> None:
    path = tmp_path / "usage.sqlite3"
    store = UsageStore(path)
    base = 1_800_000_000_000
    store.insert_many([
        _row(base, duration_ms=1000, input_tokens=10, output_tokens=5),
        _row(base + 60_000, duration_ms=1000, source="proxy", input_tokens=20, output_tokens=None),
    ])
    store.close()
    # Re-open exercises migration/backfill idempotence and timeseries buckets.
    store = UsageStore(path)
    buckets = store.query_timeseries(
        bucket_ms=60_000, start_ms=base, end_ms=base + 120_000
    )
    assert [bucket["bucketStart"] for bucket in buckets] == [base, base + 60_000]
    assert buckets[0]["requests"] == 1 and buckets[0]["tokens"] == 15
    assert buckets[1]["requests"] == 1 and buckets[1]["tokens"] == 20
    filtered = store.query_timeseries(
        bucket_ms=60_000, start_ms=base, end_ms=base + 120_000, source="proxy"
    )
    assert filtered[0]["requests"] == 0 and filtered[0]["tokens"] == 0
    assert filtered[1]["requests"] == 1 and filtered[1]["tokens"] == 20
    store.close()


def test_timeseries_bucket_origin_and_epoch_alignment(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    base = 1_800_000_001_234  # deliberately not aligned to the bucket size
    store.insert_many([
        _row(base, duration_ms=1_000, input_tokens=10, output_tokens=0),
        _row(base + 60_000, duration_ms=1_000, input_tokens=20, output_tokens=0),
        _row(base + 90_000, duration_ms=1_000, input_tokens=30, output_tokens=0),
    ])

    origin_buckets = store.query_timeseries(
        bucket_ms=60_000,
        start_ms=base,
        end_ms=base + 120_000,
        bucket_origin_ms=base,
    )
    assert [bucket["bucketStart"] for bucket in origin_buckets] == [base, base + 60_000]
    assert [bucket["requests"] for bucket in origin_buckets] == [1, 2]
    assert [bucket["tokens"] for bucket in origin_buckets] == [10, 50]

    # Omitting the origin preserves the legacy epoch-aligned buckets.
    epoch_buckets = store.query_timeseries(
        bucket_ms=60_000,
        start_ms=base,
        end_ms=base + 120_000,
    )
    assert len(epoch_buckets) == 3
    assert all(
        bucket["bucketStart"] % 60_000 == 0 for bucket in epoch_buckets
    )
    assert sum(bucket["requests"] for bucket in epoch_buckets) == 3

    # The origin must equal start_ms and respects the bucket cap.
    with pytest.raises(ValueError):
        store.query_timeseries(
            bucket_ms=60_000,
            start_ms=base,
            end_ms=base + 120_000,
            bucket_origin_ms=base + 1,
        )
    with pytest.raises(ValueError):
        store.query_timeseries(
            bucket_ms=1_000,
            start_ms=base,
            end_ms=base + 2_001_000,
            bucket_origin_ms=base,
        )

    # Zero is a valid origin (no truthiness confusion).
    zero_buckets = store.query_timeseries(
        bucket_ms=1_000,
        start_ms=0,
        end_ms=2_000,
        bucket_origin_ms=0,
    )
    assert [bucket["bucketStart"] for bucket in zero_buckets] == [0, 1_000]
    store.close()


def test_rolling_metrics_admits_long_requests_on_completion(tmp_path: Path) -> None:
    """Exactly-60s and >60s requests enter the window when they finish."""
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    store.insert_many([
        # Exactly 60 seconds long, completing exactly at ``now``.
        _row(now - 60_000, duration_ms=60_000, input_tokens=10, output_tokens=0),
        # 90 seconds long, completed 1s ago: start-time windowing would miss it.
        _row(now - 91_000, duration_ms=90_000, input_tokens=20, output_tokens=0),
        # Completing exactly on the open left boundary stays outside.
        _row(now - 120_000, duration_ms=60_000, input_tokens=40, output_tokens=0),
    ])
    metrics = store.rolling_metrics(now_ms=now)
    assert metrics["requestsInWindow"] == 2
    assert metrics["tokensInWindow"] == 30
    assert metrics["rpm"] == 2
    assert metrics["tpm"] == 30
    store.close()


def test_invalid_completion_time_stays_out_of_windows(tmp_path: Path) -> None:
    """Completion times before the start never enter a timed window."""
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    store.insert_many([
        # ended_at before started_at: invalid, rejected at insert.
        _row(now - 1_000, duration_ms=-5_000, input_tokens=10, output_tokens=0),
        # Valid row for contrast.
        _row(now - 2_000, duration_ms=1_000, input_tokens=5, output_tokens=0),
    ])
    rows, total = store.query_logs()
    assert total == 2
    invalid = [row for row in rows if row["started_at_ms"] == now - 1_000]
    assert invalid and invalid[0]["ended_at_ms"] is None
    metrics = store.rolling_metrics(now_ms=now)
    assert metrics["requestsInWindow"] == 1
    assert metrics["totalRequests"] == 2
    store.close()


def test_legacy_schema_backfill_migration(tmp_path: Path) -> None:
    """Reopening a pre-``ended_at_ms`` database backfills valid times only."""
    path = tmp_path / "usage.sqlite3"
    base = 1_800_000_000_000
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA_SQL)
    columns = (
        "started_at, started_at_ms, ended_at, source, provider, model, "
        "request_kind, stream, status, duration_ms, input_tokens, "
        "output_tokens, token_source, created_at"
    )
    conn.execute(
        f"INSERT INTO llm_usage_logs ({columns}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (iso_from_ms(base), base, iso_from_ms(base + 1_000), "agent", "openai",
         "gpt-4o", "chat", 0, "ok", 1_000, 10, 5, "api", iso_from_ms(base)),
    )
    # Unparseable ended_at: the backfill must refuse to fabricate a time.
    conn.execute(
        f"INSERT INTO llm_usage_logs ({columns}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (iso_from_ms(base + 60_000), base + 60_000, "not-a-date", "agent", "openai",
         "gpt-4o", "chat", 0, "ok", 1_000, 20, 0, "api", iso_from_ms(base + 60_000)),
    )
    # Missing ended_at entirely: stays NULL.
    conn.execute(
        f"INSERT INTO llm_usage_logs ({columns}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (iso_from_ms(base + 120_000), base + 120_000, None, "agent", "openai",
         "gpt-4o", "chat", 0, "ok", 1_000, 40, 0, "api", iso_from_ms(base + 120_000)),
    )
    conn.commit()
    conn.close()

    store = UsageStore(path)
    with store._lock:
        stored = {
            row["started_at_ms"]: row["ended_at_ms"]
            for row in store._conn.execute(
                "SELECT started_at_ms, ended_at_ms FROM llm_usage_logs"
            ).fetchall()
        }
    assert stored[base] == base + 1_000
    assert stored[base + 60_000] is None
    assert stored[base + 120_000] is None
    metrics = store.rolling_metrics(now_ms=base + 60_000)
    assert metrics["requestsInWindow"] == 1
    assert metrics["totalRequests"] == 3
    store.close()

    # Reopening is idempotent and does not fabricate the missing times.
    reopened = UsageStore(path)
    with reopened._lock:
        again = {
            row["started_at_ms"]: row["ended_at_ms"]
            for row in reopened._conn.execute(
                "SELECT started_at_ms, ended_at_ms FROM llm_usage_logs"
            ).fetchall()
        }
    assert again == stored
    reopened.close()


def test_cleanup_expired(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    day = 86_400_000
    store.insert_many([_row(now - 40 * day), _row(now - 5 * day)])
    assert store.cleanup_expired(retention_days=30, now_ms=now) == 1
    rows, total = store.query_logs()
    assert total == 1 and rows[0]["started_at_ms"] == now - 5 * day
    store.close()
