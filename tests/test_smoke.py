"""Contract smoke tests for the Python headless service.

These are the assertions the migration log calls "契约回归": they do not try to
cover every route, only the invariants that the Rust server guaranteed and that
the WebUI depends on — auth policy, the JSON envelope, 405 shapes, project
scoping, and the Agent chat transport (JSON + SSE frames).

Run with ``uv run pytest``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, projects
from llm_wiki_server.commands.project import path_norm
from llm_wiki_server.http.app import create_app

TEST_TOKEN = "contract-token"
TOKEN_HEADERS = {"x-llm-wiki-token": TEST_TOKEN}


@pytest.fixture
def settings(tmp_path: Path) -> config.Settings:
    config.invalidate_app_state_cache()
    return config.Settings(
        data_dir=tmp_path / "data",
        static_dir=None,
        no_browser=True,
        web_token=TEST_TOKEN,
    )


@pytest.fixture
def client(settings: config.Settings) -> TestClient:
    return TestClient(create_app(settings))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "wiki" / "concepts").mkdir(parents=True)
    (root / "wiki" / "concepts" / "agent-runtime.md").write_text(
        "---\ntitle: Agent Runtime\n---\n# Agent Runtime\n\nBackend agent substrate.\n",
        encoding="utf-8",
    )
    projects.set_current_project(str(root))
    projects.register_clip_project("Test Project", str(root))
    return root


# ── health / auth policy ─────────────────────────────────────────────────


def test_health_is_unauthenticated(client: TestClient) -> None:
    for path in ("/health", "/api/v1/health"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["authRequired"] is True
        assert body["agent"] == {"chat": True, "streaming": True, "streamProtocol": "sse"}


def test_api_requires_token(client: TestClient) -> None:
    assert client.get("/api/v1/state").status_code == 401
    assert client.get("/api/v1/state", headers=TOKEN_HEADERS).status_code == 200


def test_unauthorized_body_keeps_error_envelope(client: TestClient) -> None:
    body = client.get("/api/v1/state").json()
    assert body == {"ok": False, "error": "Unauthorized"}


# ── state ────────────────────────────────────────────────────────────────


def test_state_shallow_merge_and_deletes(client: TestClient) -> None:
    payload = {"a": 1, "nested": {"b": 2}}
    assert client.put("/api/v1/state", json=payload, headers=TOKEN_HEADERS).json()["ok"]

    merged = client.put(
        "/api/v1/state", json={"nested": {"c": 3}}, headers=TOKEN_HEADERS
    ).json()["state"]
    assert merged["a"] == 1
    assert merged["nested"] == {"c": 3}

    deleted = client.put(
        "/api/v1/state",
        json={"only": True, "deletes": ["a", "nested"]},
        headers=TOKEN_HEADERS,
    ).json()["state"]
    assert deleted["only"] is True
    assert "a" not in deleted
    assert "nested" not in deleted


# ── envelope shapes ──────────────────────────────────────────────────────


def test_unsupported_method_uses_json_envelope(client: TestClient) -> None:
    # Rust allows GET/POST/PATCH/DELETE/PUT on API paths and answers 405 for the
    # rest. (HEAD carries no body by HTTP rules, so only the status is asserted;
    # the JSON envelope itself is covered by the 401/404 assertions above.)
    response = client.request("HEAD", "/api/v1/state", headers=TOKEN_HEADERS)
    assert response.status_code == 405

    # A verb Rust knows but no route implements is a plain 404.
    missing = client.request("DELETE", "/api/v1/state", headers=TOKEN_HEADERS)
    assert missing.status_code == 404


def test_unknown_api_route_is_json_not_found(client: TestClient) -> None:
    response = client.get("/api/v1/not-a-route", headers=TOKEN_HEADERS)
    assert response.status_code == 404
    assert response.json()["ok"] is False


# ── fs bridge ────────────────────────────────────────────────────────────


def test_fs_exists_and_missing_path_validation(client: TestClient, project: Path) -> None:
    target = project / "wiki" / "concepts" / "agent-runtime.md"
    found = client.get(
        "/api/v1/fs/stat", params={"path": str(target)}, headers=TOKEN_HEADERS
    )
    assert found.status_code == 200
    assert found.json()["exists"] is True
    assert found.json()["isDirectory"] is False

    missing = client.get("/api/v1/fs/stat", headers=TOKEN_HEADERS)
    assert missing.status_code == 400


# ── projects + wiki pages ────────────────────────────────────────────────


def test_projects_list_includes_registered_project(
    client: TestClient, project: Path
) -> None:
    body = client.get("/api/v1/projects", headers=TOKEN_HEADERS).json()
    assert body["ok"] is True
    # Paths come back normalized to forward slashes, like the Rust BTreeMap key.
    assert any(item["path"] == path_norm(str(project)) for item in body["projects"])
    assert body["currentProject"]["path"] == path_norm(str(project))


def test_page_write_is_create_only(client: TestClient, project: Path) -> None:
    rel = "wiki/queries/new-page.md"
    first = client.post(
        "/api/v1/projects/current/pages/write",
        json={"path": rel, "content": "# New Page\n"},
        headers=TOKEN_HEADERS,
    )
    assert first.status_code == 200
    assert (project / rel).is_file()

    second = client.post(
        "/api/v1/projects/current/pages/write",
        json={"path": rel, "content": "# Overwrite\n"},
        headers=TOKEN_HEADERS,
    )
    assert second.status_code == 409

    forced = client.post(
        "/api/v1/projects/current/pages/write",
        json={"path": rel, "content": "# Overwrite\n", "allowOverwrite": True},
        headers=TOKEN_HEADERS,
    )
    assert forced.status_code == 200
    assert (project / rel).read_text(encoding="utf-8") == "# Overwrite\n"


# ── agent chat transport ─────────────────────────────────────────────────


def test_chat_is_token_protected(client: TestClient) -> None:
    response = client.post("/api/v1/projects/current/chat", json={"message": "hi"})
    assert response.status_code == 401


def test_chat_requires_message(client: TestClient, project: Path) -> None:
    response = client.post(
        "/api/v1/projects/current/chat", json={"message": "  "}, headers=TOKEN_HEADERS
    )
    assert response.status_code == 400
    assert response.json()["error"] == "message is required"


def test_chat_without_llm_config_answers_from_retrieval(
    client: TestClient, project: Path
) -> None:
    response = client.post(
        "/api/v1/projects/current/chat",
        json={"message": "agent runtime", "sessionId": "s1", "topK": 3},
        headers=TOKEN_HEADERS,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["sessionId"] == "s1"
    assert body["message"]["role"] == "assistant"
    assert body["message"]["content"]
    assert any(ref["path"] == "wiki/concepts/agent-runtime.md" for ref in body["references"])
    assert body["toolEvents"][0]["tool"] == "wiki.search"
    assert body["events"][0]["type"] == "agentStart"
    assert body["events"][-1]["type"] == "done"
    assert body["usage"]["referenceCount"] >= 1


def test_chat_streams_sse_frames(client: TestClient, project: Path) -> None:
    with client.stream(
        "POST",
        "/api/v1/projects/current/chat",
        json={"message": "agent runtime", "sessionId": "s2", "stream": True},
        headers=TOKEN_HEADERS,
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        payload = "".join(response.iter_text())

    assert "event: meta" in payload
    assert "event: agent" in payload
    assert "event: done" in payload
    terminal = payload.rsplit("event: done\ndata: ", 1)[1].strip()
    assert json.loads(terminal)["ok"] is True


def test_chat_cancel_reports_no_active_run(client: TestClient, project: Path) -> None:
    body = client.post(
        "/api/v1/projects/current/chat/s1/cancel", headers=TOKEN_HEADERS
    ).json()
    assert body == {"ok": True, "cancelled": False, "sessionId": "s1"}


def test_chat_turn_is_persisted_to_session(
    client: TestClient, project: Path, settings: config.Settings
) -> None:
    client.post(
        "/api/v1/projects/current/chat",
        json={"message": "agent runtime", "sessionId": "persist-me"},
        headers=TOKEN_HEADERS,
    )
    session_file = project / ".llm-wiki" / "agent-sessions" / "persist-me.json"
    assert session_file.is_file()
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert [message["role"] for message in stored["messages"]] == ["user", "assistant"]
