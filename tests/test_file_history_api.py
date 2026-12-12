"""HTTP contract tests for the WebUI file-history routes.

Covers the endpoints that replace the desktop ``file_history.rs`` invoke
commands (Settings → Maintenance history card, editor version panel):

* ``GET/POST /projects/{id}/file-history/settings``
* ``GET  /projects/{id}/file-history/stats``
* ``POST /projects/{id}/file-history/clear``
* ``GET  /projects/{id}/file-history/entries?path=…``
* ``POST /projects/{id}/file-history/restore``
"""

from __future__ import annotations

import tempfile
import urllib.parse
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, projects
from llm_wiki_server.commands import file_history
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app


def _client(monkeypatch: pytest.MonkeyPatch, project_path: Path):
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-hist-"))
    settings = config.Settings(data_dir=tmp, web_token="tok-1")
    config.invalidate_app_state_cache()
    app = create_app(settings, EventBus())
    project = {
        "id": "proj-1",
        "name": "demo",
        "path": str(project_path),
        "current": True,
    }
    monkeypatch.setattr(projects, "load_projects", lambda _s: [project])
    return TestClient(app), settings


def _make_project(root: Path) -> Path:
    (root / ".llm-wiki").mkdir(parents=True)
    (root / "wiki").mkdir(parents=True)
    return root


def _auth(settings: config.Settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


def _entries_url(project_path: Path, file: Path) -> str:
    quoted = urllib.parse.quote(str(file))
    return f"/api/v1/projects/proj-1/file-history/entries?path={quoted}"


def _seed_history(project_path: Path, target: Path) -> None:
    # History is disabled by default; flip it on the same way the UI does.
    (project_path / ".llm-wiki" / "history-settings.json").write_text(
        '{"enabled": true, "maxVersionsPerFile": 10}', encoding="utf-8"
    )
    target.write_text("version one", encoding="utf-8")
    file_history.record_file_version(target, "human", "test")
    target.write_text("version two", encoding="utf-8")
    file_history.record_file_version(target, "human", "test")


def test_settings_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = _make_project(Path(tempfile.mkdtemp(prefix="llmwiki-proj-")))
    client, settings = _client(monkeypatch, project_path)
    auth = _auth(settings)

    # Defaults when no settings file exists.
    r = client.get("/api/v1/projects/proj-1/file-history/settings", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["settings"] == {"enabled": False, "maxVersionsPerFile": 10}

    # Save + read back.
    r = client.post(
        "/api/v1/projects/proj-1/file-history/settings",
        json={"settings": {"enabled": True}},
        headers=auth,
    )
    assert r.status_code == 200
    assert r.json()["settings"] == {"enabled": True, "maxVersionsPerFile": 10}

    r = client.get("/api/v1/projects/proj-1/file-history/settings", headers=auth)
    assert r.json()["settings"]["enabled"] is True

    # Invalid settings shape → 400 with the Rust-port message.
    r = client.post(
        "/api/v1/projects/proj-1/file-history/settings",
        json={"settings": {"enabled": "yes"}},
        headers=auth,
    )
    assert r.status_code == 400

    # Unknown project id keeps the JSON 404 envelope.
    r = client.get("/api/v1/projects/nope/file-history/settings", headers=auth)
    assert r.status_code == 404
    assert r.json() == {"ok": False, "error": "Unknown project: nope"}

    # Resolve by project path (URL-encoded) works too.
    quoted_root = urllib.parse.quote(str(project_path))
    r = client.get(f"/api/v1/projects/{quoted_root}/file-history/settings", headers=auth)
    assert r.status_code == 200
    assert r.json()["settings"]["enabled"] is True


def test_slash_path_project_hits_wildcard(monkeypatch: pytest.MonkeyPatch) -> None:
    """POSIX project paths contain `/`, which decodes to extra URL segments.

    The concrete ``{project_id}`` routes cannot match those; the wildcard
    dispatcher must pick them up (same mechanism as rebuild-index).
    """
    project_path = _make_project(Path(tempfile.mkdtemp(prefix="llmwiki-proj-")))
    client, settings = _client(monkeypatch, project_path)
    auth = _auth(settings)

    quoted = urllib.parse.quote(str(project_path).replace("\\", "/"), safe="")
    r = client.get(f"/api/v1/projects/{quoted}/file-history/settings", headers=auth)
    assert r.status_code == 200
    assert r.json()["settings"] == {"enabled": False, "maxVersionsPerFile": 10}

    r = client.get(f"/api/v1/projects/{quoted}/file-history/stats", headers=auth)
    assert r.status_code == 200
    assert r.json()["stats"] == {"bytes": 0, "files": 0, "entries": 0}

    # Wrong verb on the wildcard stays a 404, not an accidental mutation.
    r = client.get(f"/api/v1/projects/{quoted}/file-history/clear", headers=auth)
    assert r.status_code == 404


def test_settings_missing_metadata_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    bare = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, bare)
    r = client.get("/api/v1/projects/proj-1/file-history/settings", headers=_auth(settings))
    assert r.status_code == 400
    # Message comes from the Rust-port command layer (lstat error text).
    assert r.json()["ok"] is False
    assert r.json()["error"]


def test_stats_and_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = _make_project(Path(tempfile.mkdtemp(prefix="llmwiki-proj-")))
    target = project_path / "wiki" / "note.md"
    _seed_history(project_path, target)
    client, settings = _client(monkeypatch, project_path)
    auth = _auth(settings)

    r = client.get("/api/v1/projects/proj-1/file-history/stats", headers=auth)
    assert r.status_code == 200
    stats = r.json()["stats"]
    assert stats == {"bytes": r.json()["stats"]["bytes"], "files": 1, "entries": 2}
    assert stats["bytes"] > 0

    r = client.get(_entries_url(project_path, target), headers=auth)
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert [entry["content"] for entry in entries] == ["version two", "version one"]
    assert entries[0]["tool"] == "test"
    assert entries[0]["path"].endswith("note.md")

    # Missing query parameter.
    r = client.get("/api/v1/projects/proj-1/file-history/entries", headers=auth)
    assert r.status_code == 400
    # Path outside the project.
    r = client.get(
        f"/api/v1/projects/proj-1/file-history/entries?path={urllib.parse.quote(str(project_path.parent / 'elsewhere.md'))}",
        headers=auth,
    )
    assert r.status_code == 400


def test_restore_and_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = _make_project(Path(tempfile.mkdtemp(prefix="llmwiki-proj-")))
    target = project_path / "wiki" / "note.md"
    _seed_history(project_path, target)
    client, settings = _client(monkeypatch, project_path)
    auth = _auth(settings)

    entries = client.get(_entries_url(project_path, target), headers=auth).json()[
        "entries"
    ]
    oldest = entries[-1]

    # Dirty the file with un-recorded content so the restore must back it up.
    target.write_text("dirty edit", encoding="utf-8")

    r = client.post(
        "/api/v1/projects/proj-1/file-history/restore",
        json={"path": str(target), "entryId": oldest["id"]},
        headers=auth,
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert target.read_text(encoding="utf-8") == "version one"

    # Restore backs up the overwritten content first — newest entry is now it.
    entries_after = client.get(_entries_url(project_path, target), headers=auth).json()[
        "entries"
    ]
    assert entries_after[0]["tool"] == "before.history.restore"
    assert entries_after[0]["content"] == "dirty edit"

    # Unknown entry id → 400.
    r = client.post(
        "/api/v1/projects/proj-1/file-history/restore",
        json={"path": str(target), "entryId": "no-such-id"},
        headers=auth,
    )
    assert r.status_code == 400
    assert r.json()["error"] == "History entry not found"

    # Clear empties the store; stats drop to zero.
    r = client.post("/api/v1/projects/proj-1/file-history/clear", headers=auth)
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    stats = client.get(
        "/api/v1/projects/proj-1/file-history/stats", headers=auth
    ).json()["stats"]
    assert stats == {"bytes": 0, "files": 0, "entries": 0}
    assert not (project_path / ".llm-wiki" / "history").exists()


def test_routes_need_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = _make_project(Path(tempfile.mkdtemp(prefix="llmwiki-proj-")))
    client, _settings = _client(monkeypatch, project_path)
    assert (
        client.get("/api/v1/projects/proj-1/file-history/settings").status_code == 401
    )
    assert client.post("/api/v1/projects/proj-1/file-history/clear").status_code == 401
