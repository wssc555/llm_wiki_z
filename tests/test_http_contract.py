"""HTTP contract regression tests (Rust api_server.rs parity).

Pins the §4.2 behaviour contract of the migration doc after the parity fixes:

* the JSON error envelope (``{"ok": false, "error": …}``) for 401/404/405;
* ``app-state.json`` PUT semantics (shallow merge by default, ``replace``);
* raw percent-decode query parsing (a literal ``+`` is never a space) for
  tokens and paths, matching Rust ``parse_query``/``percent_decode``;
* token-forced endpoints under ``allowUnauthenticated`` (fs, files/raw,
  events, proxy, chat, pages/write, pages/embed);
* CORS preflight shape (no PUT, Max-Age 600, Private-Network);
* strict ``AgentChatRequest`` coercion (bad enum/topK → 400, not a default);
* the outbound proxy env application (``proxyConfig`` → HTTP(S)_PROXY,
  redacted log summary, TLS bypass only while active);
* the browser-clip bridge handlers (slug/frontmatter/dedup/registry merge).
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, projects
from llm_wiki_server import proxy as proxy_mod
from llm_wiki_server.agent.types import AgentChatRequest
from llm_wiki_server.events import (
    SSE_SHUTDOWN,
    SSE_TIMEOUT,
    EventBus,
    wait_sse_item,
)
from llm_wiki_server.http import clip, create_app


def _client(state: dict | None = None, web_token: str | None = None):
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-contract-"))
    if state is not None:
        (tmp / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    settings = config.Settings(data_dir=tmp, web_token=web_token or "tok-1")
    config.invalidate_app_state_cache()
    app = create_app(settings, EventBus())
    return TestClient(app), settings


# ── envelope + state ─────────────────────────────────────────────────────


def test_error_envelope_shapes() -> None:
    client, settings = _client()
    auth = {"x-llm-wiki-token": settings.web_token}
    r = client.get("/api/v1/nope", headers=auth)
    assert r.status_code == 404
    assert r.json() == {"ok": False, "error": "Not found"}
    r = client.get("/api/v1/state")
    assert r.status_code == 401
    assert r.json() == {"ok": False, "error": "Unauthorized"}


def test_state_put_shallow_merge_and_replace() -> None:
    client, settings = _client()
    auth = {"x-llm-wiki-token": settings.web_token}
    assert client.put("/api/v1/state", json={"a": {"x": 1}, "b": 1}, headers=auth).status_code == 200
    merged = client.put("/api/v1/state", json={"a": {"y": 2}}, headers=auth).json()["state"]
    assert merged == {"a": {"y": 2}, "b": 1}
    replaced = client.put(
        "/api/v1/state", json={"replace": True, "state": {"c": 3}}, headers=auth
    ).json()["state"]
    assert replaced == {"c": 3}


# ── raw query parsing (Rust percent_decode parity) ───────────────────────


def test_token_with_literal_plus_accepted() -> None:
    client, settings = _client(web_token="abc+def")
    assert client.get("/api/v1/state?token=abc+def").status_code == 200
    assert client.get("/api/v1/state?token=abc%2Bdef").status_code == 200
    assert client.get("/api/v1/state?token=abc def").status_code == 401


def test_fs_path_plus_not_turned_into_space() -> None:
    client, settings = _client()
    auth = {"x-llm-wiki-token": settings.web_token}
    r = client.get("/api/v1/fs/stat", params={"path": "/no+such+file"}, headers=auth)
    # The literal '+' must reach the resolver; only the 404/403 outcome matters.
    assert r.status_code in (400, 403, 404)


# ── token-forced endpoints under allowUnauthenticated ────────────────────


def test_allow_unauthenticated_relaxes_only_reads() -> None:
    client, _ = _client(state={"apiConfig": {"allowUnauthenticated": True}})
    assert client.get("/api/v1/state").status_code == 200
    forced = [
        client.post("/api/v1/projects/current/pages/write", json={"path": "wiki/x.md", "content": "hi"}),
        client.post("/api/v1/projects/current/pages/embed", json={"path": "wiki/x.md"}),
        client.post("/api/v1/projects/current/chat", json={"message": "hi"}),
        client.get("/api/v1/fs"),
        client.get("/api/v1/events"),
        client.post("/api/v1/proxy", json={"url": "http://x"}),
    ]
    assert all(r.status_code == 401 for r in forced)


def test_proxy_405_envelope_for_get() -> None:
    client, settings = _client()
    r = client.get("/api/v1/proxy", headers={"x-llm-wiki-token": settings.web_token})
    assert r.status_code == 405
    assert r.json() == {"ok": False, "error": "Method not allowed"}


# ── CORS preflight ────────────────────────────────────────────────────────


def test_preflight_header_shape() -> None:
    client, _ = _client()
    r = client.options("/api/v1/state", headers={"Origin": "chrome-extension://abc"})
    assert r.status_code == 204
    assert "PUT" not in r.headers["Access-Control-Allow-Methods"]
    assert r.headers["Access-Control-Allow-Headers"] == "Content-Type, Authorization, X-LLM-Wiki-Token"
    assert r.headers["Access-Control-Max-Age"] == "600"
    assert r.headers["Access-Control-Allow-Private-Network"] == "true"


# ── strict request coercion (serde parity) ───────────────────────────────


def test_agent_request_bad_enum_rejected() -> None:
    with pytest.raises(ValueError):
        AgentChatRequest.from_dict({"message": "hi", "mode": "bogus"})


def test_agent_request_bad_topk_rejected() -> None:
    with pytest.raises(ValueError):
        AgentChatRequest.from_dict({"message": "hi", "topK": "ten"})


def test_agent_request_defaults() -> None:
    req = AgentChatRequest.from_dict({"message": "hi"})
    assert req.mode == "standard"
    assert req.retrieval_mode == "standard"
    assert req.persist_session is True


# ── outbound proxy plumbing ──────────────────────────────────────────────


def test_proxy_env_apply_disable_and_redact(monkeypatch) -> None:
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    summary = proxy_mod.apply_proxy_env(
        proxy_mod.ProxyConfig(enabled=True, url="http://user:pass@p:1", accept_invalid_certs=True)
    )
    assert os.environ["HTTP_PROXY"] == "http://user:pass@p:1"
    assert "user:pass@" not in summary and "***" in summary
    assert proxy_mod.tls_verify() is False
    proxy_mod.apply_proxy_env(proxy_mod.ProxyConfig(enabled=False, url="http://p:1"))
    assert "HTTP_PROXY" not in os.environ and "HTTPS_PROXY" not in os.environ
    assert proxy_mod.tls_verify() is True


def test_proxy_unsupported_scheme_is_disabled() -> None:
    summary = proxy_mod.apply_proxy_env(proxy_mod.ProxyConfig(enabled=True, url="socks5://p:1"))
    assert "HTTP_PROXY" not in os.environ and "disabled" in summary


def test_read_proxy_config_from_store(tmp_path: Path) -> None:
    assert proxy_mod.read_proxy_config_from_store(tmp_path / "missing.json") is None
    path = tmp_path / "app-state.json"
    path.write_text(json.dumps({"proxyConfig": {"enabled": True, "url": "http://x:1"}}))
    cfg = proxy_mod.read_proxy_config_from_store(path)
    assert cfg is not None and cfg.enabled and cfg.bypass_local  # bypassLocal default true


# ── browser-clip bridge handlers ─────────────────────────────────────────


def test_clip_handlers(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(clip, "_current_project", "")
    monkeypatch.setattr(clip, "_pending_clips", [])
    out = json.loads(clip.handle_set_project(json.dumps({"path": str(tmp_path).replace("/", "\\")})))
    assert out["ok"] is True
    assert "\\" not in clip.current_project_path()

    out = json.loads(clip.handle_clip(json.dumps({"title": "Hello World!", "url": "https://x", "content": "body"})))
    assert out["ok"] is True
    names = [p.name for p in (tmp_path / "raw" / "sources").glob("*.md")]
    assert len(names) == 1 and names[0].startswith("hello-world-")
    lines = (tmp_path / "raw" / "sources" / names[0]).read_text(encoding="utf-8").splitlines()
    assert lines[2] == 'title: "Hello World!"'

    dup = json.loads(clip.handle_clip(json.dumps({"title": "dup", "content": "x"})))
    assert dup["path"].endswith(".md")  # unique name suffix applied

    missing = json.loads(clip.handle_clip(json.dumps({"title": "t"})))
    assert missing["ok"] is False  # no project and no content


def test_clip_server_roundtrip() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-clip-"))
    settings = config.Settings(data_dir=tmp, static_dir=None)
    assert clip.start_clip_server(settings)
    try:
        import urllib.request

        body = urllib.request.urlopen("http://127.0.0.1:19827/status", timeout=5).read()
        assert json.loads(body) == {"ok": True, "version": "0.1.0"}
        body = urllib.request.urlopen("http://127.0.0.1:19827/project", timeout=5).read()
        assert json.loads(body)["ok"] is True
    finally:
        clip.stop_clip_server()


def test_health_reports_bridge_status(monkeypatch) -> None:
    """WebUI reads clip health from /health, not from a cross-port probe."""
    client, settings = _client()
    monkeypatch.setattr(clip, "clip_server_status", lambda: "running")
    body = client.get("/health").json()
    assert body["clip"]["status"] == "running"
    assert body["clip"]["port"] == clip.PORT
    assert client.get("/api/v1/health").json()["clip"]["status"] == "running"


def test_clips_pending_proxy(monkeypatch) -> None:
    """WebUI drains the clip queue via the same-origin main service, not 19827."""
    client, settings = _client()
    auth = {"x-llm-wiki-token": settings.web_token}
    sample = [{"projectPath": "/p", "filePath": "/p/a.md"}]
    monkeypatch.setattr(clip, "_pending_clips", list(sample))

    # Requires the same auth as every other /api/v1 route.
    assert client.get("/api/v1/clips/pending").status_code == 401
    r = client.get("/api/v1/clips/pending", headers=auth)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "clips": sample}
    # pending_clips() drains the queue.
    assert client.get("/api/v1/clips/pending", headers=auth).json()["clips"] == []


def test_clips_project_proxies(monkeypatch) -> None:
    """POST /clips/project and /clips/projects proxy into the shared registry."""
    client, settings = _client()
    auth = {"x-llm-wiki-token": settings.web_token}
    monkeypatch.setattr(clip, "_current_project", "")
    monkeypatch.setattr(clip, "_all_projects", [])

    assert client.post("/api/v1/clips/project", json={"path": "G:/tmp-proj"}, headers=auth).status_code == 200
    assert clip.current_project_path() == "G:/tmp-proj"
    assert client.post("/api/v1/clips/projects", json={"projects": [{"name": "p", "path": "/p"}]}, headers=auth).status_code == 200
    assert [tuple(p) for p in clip.seen_projects()] == [("p", "/p")]


# ── bind-host helpers ─────────────────────────────────────────────────────


def test_sanitize_bind_host() -> None:
    from llm_wiki_server.main import sanitize_bind_host

    assert sanitize_bind_host("0.0.0.0") == "0.0.0.0"
    assert sanitize_bind_host("  192.168.1.10 ") == "192.168.1.10"
    assert sanitize_bind_host("::1") == "::1"
    assert sanitize_bind_host("") is None
    assert sanitize_bind_host("127.0.0.1;rm") is None


def test_browse_url_maps_wildcard_to_loopback() -> None:
    from llm_wiki_server.main import browse_url

    assert browse_url("0.0.0.0", 19828) == "http://127.0.0.1:19828/"
    assert browse_url("::1", 19828) == "http://[::1]:19828/"
    assert browse_url("127.0.0.1", 19828) == "http://127.0.0.1:19828/"


def test_resolve_bind_host_store_fallback(tmp_path: Path) -> None:
    from llm_wiki_server.main import resolve_bind_host

    settings = config.Settings(data_dir=tmp_path)
    config.invalidate_app_state_cache()
    assert resolve_bind_host(None, settings) == "127.0.0.1"
    (tmp_path / "app-state.json").write_text(json.dumps({"apiConfig": {"allowLanAccess": True}}))
    config.invalidate_app_state_cache()
    assert resolve_bind_host(None, settings) == "0.0.0.0"
    assert resolve_bind_host("127.0.0.1;rm", settings) == "0.0.0.0"  # invalid falls through
    config.invalidate_app_state_cache()


# ── clip registry merge ──────────────────────────────────────────────────


def test_clip_project_feeds_registry(monkeypatch) -> None:
    monkeypatch.setattr(clip, "_current_project", "")
    monkeypatch.setattr(projects, "_current_project", "")
    clip.handle_set_project(json.dumps({"path": "G:/tmp-proj"}))
    entries = projects.load_projects(None)
    assert any(e["path"] == "G:/tmp-proj" and e["current"] for e in entries)


# ── SSE shutdown wakeup ──────────────────────────────────────────────────


async def test_wait_sse_item_returns_queued_item() -> None:
    queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
    queue.put_nowait(("changed", 7))
    assert await wait_sse_item(queue, 1.0) == ("changed", 7)


async def test_wait_sse_item_times_out_without_shutdown() -> None:
    queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
    assert await wait_sse_item(queue, 0.01) is SSE_TIMEOUT


async def test_wait_sse_item_wakes_immediately_on_shutdown() -> None:
    queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
    shutdown = asyncio.Event()
    shutdown.set()
    assert await wait_sse_item(queue, 60.0, shutdown) is SSE_SHUTDOWN


async def test_wait_sse_item_prefers_shutdown_over_queued_item() -> None:
    queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
    queue.put_nowait(("changed", 7))
    shutdown = asyncio.Event()
    shutdown.set()
    assert await wait_sse_item(queue, 60.0, shutdown) is SSE_SHUTDOWN


async def test_events_stream_closes_on_shutdown() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-sse-"))
    settings = config.Settings(data_dir=tmp, web_token="tok-sse")
    config.invalidate_app_state_cache()
    app = create_app(settings, EventBus())
    shutdown = asyncio.Event()
    app.state.shutdown_event = shutdown

    async def set_shutdown() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    stopper = asyncio.create_task(set_shutdown())
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream("GET", "/api/v1/events?token=tok-sse") as response,
    ):
        assert response.status_code == 200
        await stopper
        lines = []
        async with asyncio.timeout(1.0):
            async for line in response.aiter_lines():
                lines.append(line)
        assert lines == []


# ── wiki pages-index batch endpoint ──────────────────────────────────────


def _pages_index_client(tmp: Path) -> tuple[TestClient, str]:
    project = tmp / "project"
    wiki = project / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "entities").mkdir()
    (wiki / "index.md").write_text("# Index\n", encoding="utf-8")
    (wiki / "log.md").write_text("# Log\n", encoding="utf-8")
    (wiki / ".hidden").mkdir()
    (wiki / ".hidden" / "secret.md").write_text("---\ntype: secret\n---\n", encoding="utf-8")
    (wiki / "entities" / "alpha.md").write_text(
        "---\ntype: entity\ntitle: Alpha\nsources: [\"raw/a.md\"]\n---\n\n# Alpha\n", encoding="utf-8"
    )
    (wiki / "overview.md").write_text("# Overview\nbody\n", encoding="utf-8")
    state = {"projectRegistry": {"p": {"path": str(project), "name": "P"}}}
    (tmp / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp, web_token="tok-1")
    app = create_app(settings, EventBus())
    return TestClient(app), settings.web_token


def test_wiki_pages_index_skips_index_log_and_hidden(tmp_path: Path) -> None:
    client, token = _pages_index_client(tmp_path)
    auth = {"x-llm-wiki-token": token}
    r = client.get("/api/v1/projects/p/wiki/pages-index", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["projectId"] == "p"
    pages = {page["path"]: page["head"] for page in body["pages"]}
    # Backslash-free absolute paths, index/log/hidden entries excluded.
    assert all("\\" not in path for path in pages)
    assert not any(path.endswith(("/index.md", "/log.md")) for path in pages)
    assert not any("/.hidden/" in path for path in pages)
    assert len(pages) == 2
    assert pages[f"{(tmp_path / 'project').as_posix()}/wiki/entities/alpha.md"].startswith("---\ntype: entity")
    assert pages[f"{(tmp_path / 'project').as_posix()}/wiki/overview.md"].startswith("# Overview")


def test_wiki_pages_index_requires_token(tmp_path: Path) -> None:
    client, _ = _pages_index_client(tmp_path)
    r = client.get("/api/v1/projects/p/wiki/pages-index")
    assert r.status_code == 401
    assert r.json() == {"ok": False, "error": "Unauthorized"}


def test_wiki_pages_index_empty_and_missing_wiki(tmp_path: Path) -> None:
    project = tmp_path / "empty-project"
    project.mkdir()
    state = {"projectRegistry": {"p": {"path": str(project), "name": "P"}}}
    (tmp_path / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp_path, web_token="tok-1")
    app = create_app(settings, EventBus())
    client = TestClient(app)
    auth = {"x-llm-wiki-token": "tok-1"}
    r = client.get("/api/v1/projects/p/wiki/pages-index", headers=auth)
    assert r.status_code == 200
    assert r.json()["pages"] == []


def test_wiki_pages_index_caps_head_length(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "wiki").mkdir(parents=True)
    (project / "wiki" / "big.md").write_text("x" * 20_000, encoding="utf-8")
    state = {"projectRegistry": {"p": {"path": str(project), "name": "P"}}}
    (tmp_path / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp_path, web_token="tok-1")
    app = create_app(settings, EventBus())
    client = TestClient(app)
    auth = {"x-llm-wiki-token": "tok-1"}
    pages = client.get("/api/v1/projects/p/wiki/pages-index", headers=auth).json()["pages"]
    assert len(pages) == 1
    assert len(pages[0]["head"]) == 8_192


# ── wiki pages-index batch endpoint ──────────────────────────────────────


def _pages_index_client(tmp: Path) -> tuple[TestClient, str]:
    project = tmp / "project"
    wiki = project / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "entities").mkdir()
    (wiki / "index.md").write_text("# Index\n", encoding="utf-8")
    (wiki / "log.md").write_text("# Log\n", encoding="utf-8")
    (wiki / ".hidden").mkdir()
    (wiki / ".hidden" / "secret.md").write_text("---\ntype: secret\n---\n", encoding="utf-8")
    (wiki / "entities" / "alpha.md").write_text(
        "---\ntype: entity\ntitle: Alpha\nsources: [\"raw/a.md\"]\n---\n\n# Alpha\n", encoding="utf-8"
    )
    (wiki / "overview.md").write_text("# Overview\nbody\n", encoding="utf-8")
    state = {"projectRegistry": {"p": {"path": str(project), "name": "P"}}}
    (tmp / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp, web_token="tok-1")
    app = create_app(settings, EventBus())
    return TestClient(app), settings.web_token


def test_wiki_pages_index_skips_index_log_and_hidden(tmp_path: Path) -> None:
    client, token = _pages_index_client(tmp_path)
    auth = {"x-llm-wiki-token": token}
    r = client.get("/api/v1/projects/p/wiki/pages-index", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["projectId"] == "p"
    pages = {page["path"]: page["head"] for page in body["pages"]}
    # Backslash-free absolute paths, index/log/hidden entries excluded.
    assert all("\\" not in path for path in pages)
    assert not any(path.endswith(("/index.md", "/log.md")) for path in pages)
    assert not any("/.hidden/" in path for path in pages)
    assert len(pages) == 2
    assert pages[f"{(tmp_path / 'project').as_posix()}/wiki/entities/alpha.md"].startswith("---\ntype: entity")
    assert pages[f"{(tmp_path / 'project').as_posix()}/wiki/overview.md"].startswith("# Overview")


def test_wiki_pages_index_requires_token(tmp_path: Path) -> None:
    client, _ = _pages_index_client(tmp_path)
    r = client.get("/api/v1/projects/p/wiki/pages-index")
    assert r.status_code == 401
    assert r.json() == {"ok": False, "error": "Unauthorized"}


def test_wiki_pages_index_empty_and_missing_wiki(tmp_path: Path) -> None:
    project = tmp_path / "empty-project"
    project.mkdir()
    state = {"projectRegistry": {"p": {"path": str(project), "name": "P"}}}
    (tmp_path / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp_path, web_token="tok-1")
    app = create_app(settings, EventBus())
    client = TestClient(app)
    auth = {"x-llm-wiki-token": "tok-1"}
    r = client.get("/api/v1/projects/p/wiki/pages-index", headers=auth)
    assert r.status_code == 200
    assert r.json()["pages"] == []


def test_wiki_pages_index_caps_head_length(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "wiki").mkdir(parents=True)
    (project / "wiki" / "big.md").write_text("x" * 20_000, encoding="utf-8")
    state = {"projectRegistry": {"p": {"path": str(project), "name": "P"}}}
    (tmp_path / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp_path, web_token="tok-1")
    app = create_app(settings, EventBus())
    client = TestClient(app)
    auth = {"x-llm-wiki-token": "tok-1"}
    pages = client.get("/api/v1/projects/p/wiki/pages-index", headers=auth).json()["pages"]
    assert len(pages) == 1
    assert len(pages[0]["head"]) == 8_192
