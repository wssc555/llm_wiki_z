"""HTTP contract tests for the usage log API (/api/v1/usage/*)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, usage
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app
from llm_wiki_server.usage.recorder import UsageEvent, build_row


def _make_client(monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True):
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-usage-"))
    state = {"apiConfig": {"enabled": enabled, "token": "api-token"}}
    (tmp / config.APP_STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp, web_token="web-token")
    app = create_app(settings, EventBus())
    return TestClient(app), settings, tmp


def _auth(settings: config.Settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


def _seed(now_ms: int) -> int:
    store = usage.get_store()
    assert store is not None
    rows = [
        build_row(
            UsageEvent(
                source="agent",
                provider="openai",
                model="gpt-4o",
                started_at_ms=now_ms - 5_000,
                duration_ms=300,
                first_token_ms=80,
                request_body={"messages": [{"role": "user", "content": "hi"}], "api_key": "secret"},
                response_body='{"usage":{"prompt_tokens":10,"completion_tokens":4}}',
                usage_input=10,
                usage_output=4,
            )
        ),
        build_row(
            UsageEvent(
                source="proxy",
                provider="anthropic",
                model="claude",
                started_at_ms=now_ms - 90_000,
                status="error",
                error="boom",
                request_body=None,
            )
        ),
    ]
    store.insert_many(rows)
    return rows[0]["started_at_ms"]  # type: ignore[return-value]


def test_usage_api_requires_auth_and_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings, _ = _make_client(monkeypatch)
    try:
        r = client.get("/api/v1/usage/logs")
        assert r.status_code == 401
        r = client.get("/api/v1/usage/metrics")
        assert r.status_code == 401
        r = client.get("/api/v1/usage/logs", headers=_auth(settings))
        assert r.status_code == 200
    finally:
        usage.reset_usage()

    client_off, settings_off, _ = _make_client(monkeypatch, enabled=False)
    try:
        r = client_off.get("/api/v1/usage/logs", headers=_auth(settings_off))
        assert r.status_code == 503
        assert r.json()["ok"] is False
    finally:
        usage.reset_usage()


def test_usage_api_list_detail_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings, _ = _make_client(monkeypatch)
    try:
        now_ms = int(__import__("time").time() * 1000)
        target_ms = _seed(now_ms)

        r = client.get("/api/v1/usage/logs", headers=_auth(settings))
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["total"] == 2
        assert len(body["logs"]) == 2
        assert "request_body" not in body["logs"][0]
        assert body["logs"][0]["first_token_ms"] == 80
        assert body["logs"][0]["input_tokens"] == 10
        assert body["logs"][0]["output_tokens"] == 4

        # Millisecond range filtering.
        r = client.get(
            "/api/v1/usage/logs",
            params={"startMs": target_ms, "endMs": target_ms},
            headers=_auth(settings),
        )
        assert r.json()["total"] == 1
        log_id = r.json()["logs"][0]["id"]

        # Source / provider / status filters.
        r = client.get(
            "/api/v1/usage/logs", params={"source": "proxy"}, headers=_auth(settings)
        )
        assert r.json()["total"] == 1
        r = client.get(
            "/api/v1/usage/logs", params={"status": "error"}, headers=_auth(settings)
        )
        assert r.json()["total"] == 1
        r = client.get(
            "/api/v1/usage/logs", params={"source": "nope"}, headers=_auth(settings)
        )
        assert r.status_code == 400
        r = client.get(
            "/api/v1/usage/logs", params={"limit": "abc"}, headers=_auth(settings)
        )
        assert r.status_code == 400

        # Detail exposes redacted bodies.
        r = client.get(f"/api/v1/usage/logs/{log_id}", headers=_auth(settings))
        assert r.status_code == 200
        detail = r.json()["log"]
        assert "secret" not in detail["request_body"]
        assert "<redacted>" in detail["request_body"]
        assert detail["response_body"] is not None

        assert client.get("/api/v1/usage/logs/999999", headers=_auth(settings)).status_code == 404
        assert client.get("/api/v1/usage/logs/abc", headers=_auth(settings)).status_code == 400

        # Metrics: only the recent request is inside the 60s rolling window.
        r = client.get("/api/v1/usage/metrics", headers=_auth(settings))
        assert r.status_code == 200
        metrics = r.json()
        assert metrics["ok"] is True
        assert metrics["rpm"] == 1
        assert metrics["tpm"] == 14
        assert metrics["totalRequests"] == 2
        assert metrics["totalTokens"] == 14
        assert metrics["droppedCount"] == 0
        assert metrics["inFlight"] == 0
        assert metrics["requestsInWindow"] == 1
        assert metrics["tokensInWindow"] == 14

        # Longer windows normalize per minute and reject unsupported values.
        r = client.get(
            "/api/v1/usage/metrics",
            params={"windowMs": 300_000},
            headers=_auth(settings),
        )
        assert r.status_code == 200
        assert r.json()["rpm"] == round(1 / 5, 2)
        assert r.json()["tpm"] == round(14 / 5, 2)
        assert client.get(
            "/api/v1/usage/metrics", params={"windowMs": 1234}, headers=_auth(settings)
        ).status_code == 400

        # Timeseries: epoch-aligned buckets, full-range aggregation and filters.
        base = (now_ms // 60_000) * 60_000
        r = client.get(
            "/api/v1/usage/timeseries",
            params={"bucketMs": 60_000, "startMs": base - 120_000, "endMs": base + 60_000},
            headers=_auth(settings),
        )
        assert r.status_code == 200
        body = r.json()
        assert len(body["buckets"]) == 3
        assert any(bucket["requests"] == 1 and bucket["tokens"] == 14 for bucket in body["buckets"])
        assert all(
            bucket["bucketStart"] % 60_000 == 0 for bucket in body["buckets"]
        )
        r = client.get(
            "/api/v1/usage/timeseries",
            params={
                "bucketMs": 60_000,
                "startMs": base - 120_000,
                "endMs": base + 60_000,
                "source": "proxy",
            },
            headers=_auth(settings),
        )
        assert all(bucket["requests"] == 0 for bucket in r.json()["buckets"])
        assert client.get(
            "/api/v1/usage/timeseries",
            params={"bucketMs": 0, "startMs": base, "endMs": base + 1000},
            headers=_auth(settings),
        ).status_code == 400
        assert client.get(
            "/api/v1/usage/timeseries",
            params={"bucketMs": 60_000, "startMs": base, "endMs": base + 60_000},
            headers=_auth(settings),
        ).status_code == 200

        # Explicit bucketOriginMs anchors preset ranges at the request start.
        origin = base - 7_123  # deliberately not aligned to any preset bucket
        presets = (
            (24 * 3_600_000, 7_200_000, 12),
            (72 * 3_600_000, 86_400_000, 3),
            (168 * 3_600_000, 86_400_000, 7),
        )
        for span_ms, bucket_ms, expected_buckets in presets:
            r = client.get(
                "/api/v1/usage/timeseries",
                params={
                    "bucketMs": bucket_ms,
                    "startMs": origin,
                    "endMs": origin + span_ms,
                    "bucketOriginMs": origin,
                },
                headers=_auth(settings),
            )
            assert r.status_code == 200
            origin_buckets = r.json()["buckets"]
            assert len(origin_buckets) == expected_buckets
            assert [bucket["bucketStart"] for bucket in origin_buckets] == [
                origin + index * bucket_ms for index in range(expected_buckets)
            ]
        r = client.get(
            "/api/v1/usage/timeseries",
            params={
                "bucketMs": 7_200_000,
                "startMs": origin,
                "endMs": origin + 24 * 3_600_000,
            },
            headers=_auth(settings),
        )
        assert r.status_code == 200
        epoch_buckets = r.json()["buckets"]
        assert len(epoch_buckets) in (12, 13)
        assert all(
            bucket["bucketStart"] % 7_200_000 == 0 for bucket in epoch_buckets
        )
        assert client.get(
            "/api/v1/usage/timeseries",
            params={
                "bucketMs": 60_000,
                "startMs": base,
                "endMs": base + 120_000,
                "bucketOriginMs": base + 1,
            },
            headers=_auth(settings),
        ).status_code == 400
        assert client.get(
            "/api/v1/usage/timeseries",
            params={
                "bucketMs": 1_000,
                "startMs": base,
                "endMs": base + 2_001_000,
                "bucketOriginMs": base,
            },
            headers=_auth(settings),
        ).status_code == 400
        # Zero is a valid origin (no truthiness confusion).
        r = client.get(
            "/api/v1/usage/timeseries",
            params={
                "bucketMs": 1_000,
                "startMs": 0,
                "endMs": 2_000,
                "bucketOriginMs": 0,
            },
            headers=_auth(settings),
        )
        assert r.status_code == 200
        assert [bucket["bucketStart"] for bucket in r.json()["buckets"]] == [0, 1_000]

        # Invalid detail id still returns JSON envelope (no Starlette 422).
        r = client.get("/api/v1/usage/metrics", params={"x": 1}, headers=_auth(settings))
        assert r.status_code == 200
    finally:
        usage.reset_usage()


def test_usage_api_timeseries_origin_without_store(monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings, _ = _make_client(monkeypatch)
    try:
        start = 1_800_000_001_234
        r = client.get(
            "/api/v1/usage/timeseries",
            params={
                "bucketMs": 7_200_000,
                "startMs": start,
                "endMs": start + 24 * 3_600_000,
                "bucketOriginMs": start,
            },
            headers=_auth(settings),
        )
        assert r.status_code == 200
        buckets = r.json()["buckets"]
        assert [bucket["bucketStart"] for bucket in buckets] == [
            start + index * 7_200_000 for index in range(12)
        ]
        assert all(bucket["requests"] == 0 and bucket["tokens"] == 0 for bucket in buckets)
    finally:
        usage.reset_usage()


def test_usage_api_route_not_shadowed_by_api_wildcard(monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings, _ = _make_client(monkeypatch)
    try:
        r = client.get("/api/v1/usage/logs", headers=_auth(settings))
        assert r.status_code == 200
        assert r.json()["logs"] == []
        r = client.get("/api/v1/usage/metrics", headers=_auth(settings))
        assert r.json() == {
            "ok": True,
            "rpm": 0,
            "tpm": 0,
            "requestsInWindow": 0,
            "tokensInWindow": 0,
            "windowMs": 60_000,
            "windowMinutes": 1.0,
            "metricScope": "completion",
            "inFlight": 0,
            "totalRequests": 0,
            "totalTokens": 0,
            "droppedCount": 0,
        }
    finally:
        usage.reset_usage()
