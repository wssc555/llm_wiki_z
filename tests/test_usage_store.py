"""Unit tests for the SQLite usage store."""

from __future__ import annotations

from pathlib import Path

from llm_wiki_server.usage.schema import UsageStore


def _row(
    started_at_ms: int,
    *,
    source: str = "agent",
    provider: str = "openai",
    model: str = "gpt-4o",
    status: str = "ok",
    input_tokens: int | None = 10,
    output_tokens: int | None = 5,
    request_body: str | None = '{"ok":1}',
    response_body: str | None = "raw",
) -> dict:
    return {
        "started_at": "2026-12-20T00:00:00.000Z",
        "started_at_ms": started_at_ms,
        "ended_at": "2026-12-20T00:00:01.000Z",
        "source": source,
        "provider": provider,
        "model": model,
        "request_kind": "chat",
        "stream": 0,
        "status": status,
        "duration_ms": 1000,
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
            _row(now - 1_000, input_tokens=100, output_tokens=50),  # inside window
            _row(now - 30_000, input_tokens=10, output_tokens=5),  # inside window
            _row(now - 60_001, input_tokens=70, output_tokens=30),  # outside window
        ]
    )
    metrics = store.rolling_metrics(now_ms=now)
    assert metrics["rpm"] == 2
    assert metrics["tpm"] == 165
    assert metrics["totalRequests"] == 3
    assert metrics["totalTokens"] == 265
    store.close()


def test_cleanup_expired(tmp_path: Path) -> None:
    store = UsageStore(tmp_path / "usage.sqlite3")
    now = 1_800_000_000_000
    day = 86_400_000
    store.insert_many([_row(now - 40 * day), _row(now - 5 * day)])
    assert store.cleanup_expired(retention_days=30, now_ms=now) == 1
    rows, total = store.query_logs()
    assert total == 1 and rows[0]["started_at_ms"] == now - 5 * day
    store.close()
