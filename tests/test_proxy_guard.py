"""Security guards for `/proxy` targets and chunked request bodies."""

from __future__ import annotations

import json
import socket
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app

TOKEN = "proxy-test-token"
AUTH = {"x-llm-wiki-token": TOKEN}


def _client(state: dict | None = None) -> TestClient:
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-proxy-"))
    payload = {"apiConfig": {"token": TOKEN, **(state or {})}}
    (tmp / "app-state.json").write_text(json.dumps(payload), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp, web_token=TOKEN)
    return TestClient(create_app(settings, EventBus()))


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def getaddrinfo(host: str, port: object, *args: object, **kwargs: object):
        ip = "169.254.169.254" if host == "metadata.example" else host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9000/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://metadata.example/latest",
    ],
)
def test_proxy_rejects_private_and_link_local_targets(
    fake_dns: None, url: str
) -> None:
    client = _client()
    response = client.post("/api/v1/proxy", json={"url": url}, headers=AUTH)
    assert response.status_code == 403, response.text


def test_proxy_allow_private_opt_in(
    fake_dns: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client({"proxyAllowPrivate": True})

    async def fail_send(self, request, **kwargs):
        raise httpx.ConnectError("stubbed", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fail_send)
    response = client.post(
        "/api/v1/proxy", json={"url": "http://127.0.0.1:9000/"}, headers=AUTH
    )
    assert response.status_code == 502, response.text


def test_proxy_rejects_non_string_body() -> None:
    client = _client({"proxyAllowPrivate": True})
    response = client.post(
        "/api/v1/proxy",
        json={"url": "http://127.0.0.1:9000/", "body": {"not": "a string"}},
        headers=AUTH,
    )
    assert response.status_code == 400, response.text


class _StubWorkerManager:
    """authorize() mirrors the real manager's header contract."""

    def __init__(self, instance: str = "inst-1", generation: str = "1") -> None:
        self.instance = instance
        self.generation = generation

    def authorize(self, token, instance, generation) -> bool:
        return bool(token) and instance == self.instance and str(generation) == self.generation


_WORKER_HEADERS = {
    "x-llm-wiki-worker-token": "worker-credential",
    "x-llm-wiki-worker-instance": "inst-1",
    "x-llm-wiki-worker-generation": "1",
}


def test_proxy_private_target_allowed_for_trusted_worker_token(
    fake_dns: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker's own headless LLM/embedding calls reach local endpoints."""
    client = _client()
    client.app.state.ingest_worker = _StubWorkerManager()

    async def fail_send(self, request, **kwargs):
        raise httpx.ConnectError("stubbed", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fail_send)
    response = client.post(
        "/api/v1/proxy",
        json={"url": "http://127.0.0.1:9000/"},
        headers={**AUTH, **_WORKER_HEADERS},
    )
    # Guard passed; the failure comes from the stubbed upstream connection.
    assert response.status_code == 502, response.text


def test_proxy_private_guard_still_applies_without_worker_headers(
    fake_dns: None,
) -> None:
    client = _client()
    client.app.state.ingest_worker = _StubWorkerManager()
    response = client.post(
        "/api/v1/proxy",
        json={"url": "http://127.0.0.1:9000/"},
        headers=AUTH,
    )
    assert response.status_code == 403, response.text


def test_proxy_private_guard_applies_to_forged_worker_token(
    fake_dns: None,
) -> None:
    client = _client()
    client.app.state.ingest_worker = _StubWorkerManager(instance="other")
    response = client.post(
        "/api/v1/proxy",
        json={"url": "http://127.0.0.1:9000/"},
        headers={**AUTH, **_WORKER_HEADERS},
    )
    assert response.status_code == 403, response.text


def test_chunked_body_over_limit_is_rejected() -> None:
    client = _client()
    limit = 1024 * 1024

    def chunks():
        yield b'{"state":{"x":"'
        yield b"a" * (limit + 1)
        yield b'"}}'

    response = client.put(
        "/api/v1/state",
        content=chunks(),
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert response.status_code == 413, response.text
    assert response.json()["ok"] is False
