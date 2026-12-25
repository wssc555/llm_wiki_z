"""End-to-end hook tests with mocked HTTP transports (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, usage
from llm_wiki_server.agent.provider import LlmClient, LlmConfig, ProviderError
from llm_wiki_server.commands import page_embedding
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import api as http_api
from llm_wiki_server.http import create_app


def _configure(tmp_path: Path) -> config.Settings:
    settings = config.Settings(data_dir=tmp_path, web_token="tok-test")
    usage.configure_usage(settings)
    return settings


async def _drain():
    recorder = usage.get_recorder()
    assert recorder is not None
    await recorder.flush()
    return usage.get_store()


AI_SSE = (
    b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
    b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":3}}\n\n'
    b"data: [DONE]\n\n"
)


# ── Hook A: agent provider ───────────────────────────────────────────────


async def test_provider_non_stream_records_usage(tmp_path: Path) -> None:
    _configure(tmp_path)
    captured: list[dict] = []
    from llm_wiki_server.usage.inflight import inflight_request_count

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        # The request is registered in flight while the upstream call runs.
        assert inflight_request_count() == 1
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = LlmConfig(provider="openai", api_key="sk-test", model="gpt-4o")
        llm = LlmClient(cfg, client=http)
        assert await llm.generate_text("sys", "user") == "hello"
        await http.aclose()

        # Non-streaming body must never carry stream_options.
        assert "stream_options" not in captured[0]

        store = await _drain()
        rows, total = store.query_logs()
        assert total == 1
        row = rows[0]
        assert row["source"] == "agent"
        assert row["provider"] == "openai"
        assert row["model"] == "gpt-4o"
        assert row["stream"] == 0
        assert row["status"] == "ok"
        assert row["input_tokens"] == 10
        assert row["output_tokens"] == 2
        assert row["token_source"] == "api"
        assert row["first_token_ms"] is None
        assert row["duration_ms"] is not None
        detail = store.get_log(row["id"])
        assert detail is not None
        assert "sk-test" not in (detail["request_body"] or "")
        assert "sk-test" not in json.dumps(captured[0])
        # Completion releases the in-flight registration.
        assert inflight_request_count() == 0
    finally:
        usage.reset_usage()


async def test_provider_error_status_is_recorded(tmp_path: Path) -> None:
    _configure(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "upstream down"}})

    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = LlmConfig(provider="openai", api_key="sk-test", model="gpt-4o")
        llm = LlmClient(cfg, client=http)
        with pytest.raises(ProviderError):
            await llm.generate_text("sys", "user")
        await http.aclose()

        store = await _drain()
        rows, total = store.query_logs()
        assert total == 1
        assert rows[0]["status"] == "error"
        assert rows[0]["error"]
        from llm_wiki_server.usage.inflight import inflight_request_count
        assert inflight_request_count() == 0
    finally:
        usage.reset_usage()


async def test_provider_stream_records_first_token_and_usage(tmp_path: Path) -> None:
    _configure(tmp_path)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=AI_SSE,
            headers={"content-type": "text/event-stream"},
        )

    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = LlmConfig(provider="openai", api_key="sk-test", model="gpt-4o")
        llm = LlmClient(cfg, client=http)
        text = await llm.generate_text_stream("sys", "user")
        await http.aclose()
        assert text == "Hello"

        # Streaming OpenAI-like body asks for usage in the final chunk.
        assert captured[0]["stream_options"] == {"include_usage": True}

        store = await _drain()
        rows, total = store.query_logs()
        assert total == 1
        row = rows[0]
        assert row["stream"] == 1
        assert row["status"] == "ok"
        assert row["first_token_ms"] is not None
        assert row["input_tokens"] == 8
        assert row["output_tokens"] == 3
        assert row["token_source"] == "api"
        detail = store.get_log(row["id"])
        assert detail is not None
        assert "Hel" in (detail["response_body"] or "")
    finally:
        usage.reset_usage()


async def test_provider_stream_retries_without_include_usage_on_4xx(tmp_path: Path) -> None:
    _configure(tmp_path)
    attempts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        attempts.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": "unknown field stream_options"})
        return httpx.Response(
            200,
            content=AI_SSE,
            headers={"content-type": "text/event-stream"},
        )

    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = LlmConfig(
            provider="custom",
            api_key="sk-test",
            model="gateway-model",
            custom_endpoint="https://gateway.example.com/v1",
        )
        llm = LlmClient(cfg, client=http)
        text = await llm.generate_text_stream("sys", "user")
        await http.aclose()
        assert text == "Hello"
        assert len(attempts) == 2
        assert "stream_options" in attempts[0]
        assert "stream_options" not in attempts[1]

        store = await _drain()
        rows, _ = store.query_logs()
        assert rows[0]["status"] == "ok"
        assert rows[0]["model"] == "gateway-model"
        assert rows[0]["input_tokens"] == 8
        assert rows[0]["output_tokens"] == 3
    finally:
        usage.reset_usage()


async def test_provider_stream_does_not_retry_on_auth_error(tmp_path: Path) -> None:
    """401/403/429 are real failures — the stream_options fallback must not re-send."""
    _configure(tmp_path)
    attempts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content))
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = LlmConfig(provider="openai", api_key="sk-bad", model="gpt-4o")
        llm = LlmClient(cfg, client=http)
        with pytest.raises(ProviderError):
            await llm.generate_text_stream("sys", "user")
        await http.aclose()
        assert len(attempts) == 1

        store = await _drain()
        rows, total = store.query_logs()
        assert total == 1
        assert rows[0]["status"] == "error"
        assert rows[0]["error"]
        from llm_wiki_server.usage.inflight import inflight_request_count
        assert inflight_request_count() == 0
    finally:
        usage.reset_usage()


async def test_provider_stream_cancel_records_cancelled_with_partial_stats(tmp_path: Path) -> None:
    _configure(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        # Two chunks so the second arrives only if the consumer keeps reading.
        return httpx.Response(
            200,
            content=AI_SSE,
            headers={"content-type": "text/event-stream"},
        )

    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = LlmConfig(provider="openai", api_key="sk-test", model="gpt-4o")
        llm = LlmClient(cfg, client=http)
        gen = llm.iter_text_stream("sys", "user")
        assert await gen.__anext__() == "Hel"
        await gen.aclose()
        await http.aclose()

        store = await _drain()
        rows, total = store.query_logs()
        assert total == 1
        row = rows[0]
        assert row["status"] == "cancelled"
        assert row["first_token_ms"] is not None
        detail = store.get_log(row["id"])
        assert detail is not None
        assert "Hel" in (detail["response_body"] or "")
        from llm_wiki_server.usage.inflight import inflight_request_count
        # Cancellation and client disconnects must still release the count.
        assert inflight_request_count() == 0
    finally:
        usage.reset_usage()


# ── Hook B: upstream proxy ───────────────────────────────────────────────


class _FakeUpstream:
    def __init__(self, status_code: int, headers: dict[str, str], chunks: list[bytes]) -> None:
        self.status_code = status_code
        self.headers = headers
        self._chunks = chunks

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


class _FakeProxyClient:
    upstream: _FakeUpstream | None = None

    def __init__(self, *args, **kwargs) -> None:
        pass

    def build_request(self, *args, **kwargs):
        return object()

    async def send(self, request, stream: bool = True):
        assert _FakeProxyClient.upstream is not None
        return _FakeProxyClient.upstream

    async def aclose(self) -> None:
        return None


def _proxy_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    settings = _configure(tmp_path)
    app = create_app(settings, EventBus())
    monkeypatch.setattr(http_api.httpx, "AsyncClient", _FakeProxyClient)
    return TestClient(app), settings


def test_proxy_llm_stream_records_event(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _FakeProxyClient.upstream = _FakeUpstream(
        200,
        {"content-type": "text/event-stream"},
        [AI_SSE[i : i + 40] for i in range(0, len(AI_SSE), 40)],
    )
    test_client, settings = _proxy_client(monkeypatch, tmp_path)
    try:
        with test_client as client:
            payload = {
                "url": "https://api.openai.com/v1/chat/completions",
                "method": "POST",
                "headers": {"Authorization": "Bearer sk-secret", "Content-Type": "application/json"},
                "body": json.dumps(
                    {
                        "model": "gpt-4o",
                        "stream": True,
                        "messages": [{"role": "user", "content": "hi"}],
                    }
                ),
            }
            response = client.post(
                "/api/v1/proxy",
                json=payload,
                headers={"x-llm-wiki-token": settings.web_token},
            )
            assert response.status_code == 200
            assert response.content == AI_SSE
            assert "sk-secret" not in json.dumps(payload["body"])
            recorder = usage.get_recorder()
            assert recorder is not None
            # Flush inside the client lifespan so the background writer lands.
            client.portal.call(recorder.flush)

            store = usage.get_store()
            assert store is not None
            rows, total = store.query_logs()
            assert total == 1
            row = rows[0]
            assert row["source"] == "proxy"
            assert row["provider"] == "openai"
            assert row["model"] == "gpt-4o"
            assert row["stream"] == 1
            assert row["status"] == "ok"
            assert row["first_token_ms"] is not None
            assert row["input_tokens"] == 8
            assert row["output_tokens"] == 3
            assert row["token_source"] == "api"
    finally:
        usage.reset_usage()


def test_proxy_non_llm_traffic_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _FakeProxyClient.upstream = _FakeUpstream(
        200, {"content-type": "application/json"}, [b'{"ok":true}']
    )
    test_client, settings = _proxy_client(monkeypatch, tmp_path)
    try:
        with test_client as client:
            payload = {
                "url": "https://example.com/api/weather",
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"city": "Paris"}),
            }
            response = client.post(
                "/api/v1/proxy",
                json=payload,
                headers={"x-llm-wiki-token": settings.web_token},
            )
            assert response.status_code == 200
            recorder = usage.get_recorder()
            assert recorder is not None
            client.portal.call(recorder.flush)
            store = usage.get_store()
            assert store is not None
            _, total = store.query_logs()
            assert total == 0
    finally:
        usage.reset_usage()


def test_proxy_binary_encoding_stores_placeholder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _FakeProxyClient.upstream = _FakeUpstream(
        200,
        {"content-type": "text/event-stream", "content-encoding": "br"},
        [b"\x1b\x00compressed-bytes"],
    )
    test_client, settings = _proxy_client(monkeypatch, tmp_path)
    try:
        with test_client as client:
            payload = {
                "url": "https://api.openai.com/v1/chat/completions",
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps(
                    {
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "hello there"}],
                    }
                ),
            }
            response = client.post(
                "/api/v1/proxy",
                json=payload,
                headers={"x-llm-wiki-token": settings.web_token},
            )
            assert response.status_code == 200
            recorder = usage.get_recorder()
            assert recorder is not None
            client.portal.call(recorder.flush)
            store = usage.get_store()
            assert store is not None
            rows, total = store.query_logs()
            assert total == 1
            row = rows[0]
            assert row["status"] == "ok"
            assert row["input_tokens"] and row["input_tokens"] > 0
            assert row["token_source"] == "estimated"
            detail = store.get_log(row["id"])
            assert detail is not None
            assert detail["response_body"] == "<binary: br>"
    finally:
        usage.reset_usage()


# ── Hook C: embedding ────────────────────────────────────────────────────


async def test_embedding_batch_records_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(tmp_path)

    class _FakeResponse:
        status_code = 200
        text = json.dumps({"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, url, headers=None, json=None):
            return _FakeResponse()

    monkeypatch.setattr(page_embedding, "_client", lambda endpoint: _FakeClient())
    settings = page_embedding.coerce_embedding_config(
        {
            "enabled": True,
            "endpoint": "https://api.openai.com/v1/embeddings",
            "apiKey": "sk-test",
            "model": "text-embedding-3-small",
        }
    )
    try:
        vectors = await page_embedding.fetch_embedding_batch(["hello world"], settings)
        assert vectors == [[0.1, 0.2]]

        store = await _drain()
        rows, total = store.query_logs()
        assert total == 1
        row = rows[0]
        assert row["source"] == "embedding"
        assert row["request_kind"] == "embedding"
        assert row["provider"] == "openai"
        assert row["model"] == "text-embedding-3-small"
        assert row["output_tokens"] == 0
        assert row["input_tokens"] and row["input_tokens"] > 0
        assert row["token_source"] == "estimated"
        assert row["first_token_ms"] is None
        assert row["status"] == "ok"
        detail = store.get_log(row["id"])
        assert detail is not None
        assert "sk-test" not in (detail["request_body"] or "")
    finally:
        usage.reset_usage()
