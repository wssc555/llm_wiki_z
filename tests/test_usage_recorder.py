"""Unit tests for UsageRecorder queueing, batching and failure counting."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from llm_wiki_server import config, usage
from llm_wiki_server.usage.recorder import UsageEvent, UsageRecorder, build_row
from llm_wiki_server.usage.schema import UsageStore


def _event(started_at_ms: int, **overrides) -> UsageEvent:
    values = dict(
        source="agent",
        provider="openai",
        model="gpt-4o",
        started_at_ms=started_at_ms,
        request_kind="chat",
        stream=False,
        status="ok",
        duration_ms=120,
        request_body={"messages": [{"role": "user", "content": "hello"}]},
        response_body='{"choices":[{"message":{"content":"hi"}}],"usage":{"prompt_tokens":10,"completion_tokens":2}}',
    )
    values.update(overrides)
    return UsageEvent(**values)


def test_build_row_resolves_usage_and_redacts() -> None:
    event = _event(
        1_800_000_000_000,
        request_body={
            "messages": [{"role": "user", "content": "hello"}],
            "api_key": "secret",
        },
        first_token_ms=42,
    )
    row = build_row(event)
    assert row["started_at"] == "2027-01-15T08:00:00.000Z"
    assert row["input_tokens"] == 10
    assert row["output_tokens"] == 2
    assert row["token_source"] == "api"
    assert row["first_token_ms"] == 42
    assert "secret" not in row["request_body"]
    assert len(row["response_body"] or "") > 0


async def test_record_is_non_blocking_and_batches(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    recorder = UsageRecorder(store, batch_size=2, flush_interval=0.02)

    events = [_event(1_800_000_000_000 + i * 1000) for i in range(5)]
    start = time.monotonic()
    for event in events:
        recorder.record(event)
    elapsed = time.monotonic() - start
    assert elapsed < 0.05

    await recorder.flush()
    rows, total = store.query_logs(limit=10)
    assert total == 5
    assert recorder.dropped_count == 0
    assert {row["started_at_ms"] for row in rows} == {e.started_at_ms for e in events}
    await recorder.stop()
    store.close()


async def test_queue_overflow_drops_oldest(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    recorder = UsageRecorder(store, max_queue_size=2, batch_size=10, flush_interval=1.0)
    await recorder.start()
    # Fill the queue before the worker task gets a chance to run.
    for i in range(4):
        recorder.record(_event(1_800_000_000_000 + i * 1000, duration_ms=i))
    assert recorder.dropped_count == 2
    await recorder.flush()
    rows, total = store.query_logs(limit=10)
    assert total == 2
    stored = {row["started_at_ms"] for row in rows}
    # Oldest two were discarded; the newest two survive.
    assert stored == {1_800_000_002_000, 1_800_000_003_000}
    await recorder.stop()
    store.close()


async def test_write_failure_increments_dropped_count(tmp_path: Path) -> None:
    class BrokenStore(UsageStore):
        def insert_many(self, rows):  # type: ignore[override]
            raise RuntimeError("disk full")

    store = BrokenStore(tmp_path / "usage.sqlite3")
    recorder = UsageRecorder(store, batch_size=1, flush_interval=0.01)
    await recorder.start()
    recorder.record(_event(1_800_000_000_000))
    recorder.record(_event(1_800_000_001_000))
    await recorder.flush()
    assert recorder.dropped_count == 2
    await recorder.stop()
    store.close()


async def test_stop_flushes_pending_events(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    recorder = UsageRecorder(store, batch_size=50, flush_interval=5.0)
    await recorder.start()
    for i in range(3):
        recorder.record(_event(1_800_000_000_000 + i * 1000))
    await recorder.stop()
    _, total = store.query_logs()
    assert total == 3
    store.close()


async def test_daily_cleanup_loop_removes_expired_rows(
    tmp_path: Path, monkeypatch
) -> None:
    """start_usage() spawns the retention sweep; it re-runs on the interval."""
    settings = config.Settings(data_dir=tmp_path, web_token="tok-test")
    usage.configure_usage(settings)  # startup sweep + opens the store
    store = usage.get_store()
    assert store is not None

    fresh_ms = int(time.time() * 1000)
    old_ms = fresh_ms - 60 * 24 * 3600 * 1000  # 60 days old, past the 30-day window
    store.insert_many([build_row(_event(old_ms)), build_row(_event(fresh_ms))])

    monkeypatch.setattr(usage, "CLEANUP_INTERVAL_S", 0.01)
    try:
        await usage.start_usage()
        for _ in range(50):
            _, total = store.query_logs()
            if total == 1:
                break
            await asyncio.sleep(0.02)
        rows, total = store.query_logs()
        assert total == 1
        assert rows[0]["started_at_ms"] == fresh_ms
    finally:
        await usage.stop_usage()
        assert usage._daily_cleanup_task is None
        usage.reset_usage()
