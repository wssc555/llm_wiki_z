"""HTTP contract tests for the WebUI maintenance + skills routes.

Covers the endpoints added to replace desktop-only invoke commands:

* ``POST /projects/{id}/rebuild-index`` (replaces ``rebuild_wiki_index``)
* ``POST /projects/{id}/export-archive`` (writes zip into the app-root export dir)
* ``POST /projects/import-archive``      (body upload instead of file dialog)
* ``GET  /skills``                        (replaces ``agent_list_skills``)
* ``POST /dialog/open-folder``            (replaces ``open_project_folder``)
"""

from __future__ import annotations

import io
import json
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, projects
from llm_wiki_server.commands.project_maintenance import export_project_archive
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app
from llm_wiki_server.http import maintenance as maintenance_routes


def _client(monkeypatch: pytest.MonkeyPatch, project_path: Path):
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-maint-"))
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


def _make_project(root: Path) -> None:
    (root / "wiki/entities").mkdir(parents=True)
    (root / "wiki/index.md").write_text("# old", encoding="utf-8")
    (root / "wiki/entities/a.md").write_text(
        "---\ntype: entity\ntitle: Alpha\n---\nBody", encoding="utf-8"
    )


def _export_zip(project_path: Path) -> bytes:
    buffer = io.BytesIO()
    export_project_archive(str(project_path), buffer)
    return buffer.getvalue()


def _auth(settings: config.Settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


# ── rebuild-index ────────────────────────────────────────────────────────


def test_rebuild_index_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, settings = _client(monkeypatch, project_path)

    r = client.post(
        "/api/v1/projects/proj-1/rebuild-index", headers=_auth(settings)
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["pages"] == 1
    assert body["groups"] == 1
    assert "## entity" in (project_path / "wiki/index.md").read_text(encoding="utf-8")

    # Unknown project id keeps the JSON 404 envelope.
    r = client.post("/api/v1/projects/nope/rebuild-index", headers=_auth(settings))
    assert r.status_code == 404
    assert r.json() == {"ok": False, "error": "Unknown project: nope"}

    # GET is not allowed (Rust matches (method, suffix) pairs).
    r = client.get("/api/v1/projects/proj-1/rebuild-index", headers=_auth(settings))
    assert r.status_code in (404, 405)


# ── export-archive ───────────────────────────────────────────────────────


def test_export_archive_writes_zip_to_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, settings = _client(monkeypatch, project_path)
    export_dir = Path(tempfile.mkdtemp(prefix="llmwiki-export-"))
    monkeypatch.setattr(maintenance_routes, "EXPORT_DIR", export_dir)

    r = client.post(
        "/api/v1/projects/proj-1/export-archive", headers=_auth(settings)
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["filename"].startswith("demo.")
    assert body["filename"].endswith(".llmwiki.zip")
    written = Path(body["path"])
    assert written.is_file()
    assert written.parent == export_dir
    assert body["directory"] == str(export_dir)
    with zipfile.ZipFile(written) as archive:
        assert "wiki/index.md" in archive.namelist()

    # GET is no longer allowed (write operation is POST-only).
    r = client.get(
        "/api/v1/projects/proj-1/export-archive", headers=_auth(settings)
    )
    assert r.status_code in (404, 405)


def test_export_archive_requires_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, _settings = _client(monkeypatch, project_path)
    assert client.post("/api/v1/projects/proj-1/export-archive").status_code == 401


# ── import-archive ───────────────────────────────────────────────────────


def test_import_archive_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(source)
    client, settings = _client(monkeypatch, source)
    parent = Path(tempfile.mkdtemp(prefix="llmwiki-imp-")) / "into"
    parent.mkdir()

    payload = _export_zip(source)
    r = client.post(
        f"/api/v1/projects/import-archive?name=restored&destination={parent.as_posix()}",
        content=payload,
        headers={**_auth(settings), "Content-Type": "application/zip"},
    )
    assert r.status_code == 200
    imported = Path(r.json()["path"])
    assert imported == parent / "restored"
    assert (imported / "wiki/index.md").read_text(encoding="utf-8") == "# old"


def test_import_archive_validations(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(source)
    client, settings = _client(monkeypatch, source)
    parent = Path(tempfile.mkdtemp(prefix="llmwiki-imp-"))
    auth = _auth(settings)
    payload = _export_zip(source)

    # Missing query params.
    assert client.post(
        "/api/v1/projects/import-archive", content=payload, headers=auth
    ).status_code == 422
    # Relative destination.
    r = client.post(
        "/api/v1/projects/import-archive?name=x&destination=rel/path",
        content=payload,
        headers=auth,
    )
    assert r.status_code == 400
    # Not a zip.
    r = client.post(
        f"/api/v1/projects/import-archive?name=x&destination={parent.as_posix()}",
        content=b"not a zip",
        headers=auth,
    )
    assert r.status_code == 400
    # Archive without the project marker.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("random.txt", "no marker")
    r = client.post(
        f"/api/v1/projects/import-archive?name=x&destination={parent.as_posix()}",
        content=buffer.getvalue(),
        headers=auth,
    )
    assert r.status_code == 400
    # Second import into the same target collides.
    r = client.post(
        f"/api/v1/projects/import-archive?name=dup&destination={parent.as_posix()}",
        content=payload,
        headers=auth,
    )
    assert r.status_code == 200
    r = client.post(
        f"/api/v1/projects/import-archive?name=dup&destination={parent.as_posix()}",
        content=payload,
        headers=auth,
    )
    assert r.status_code == 409
    # Empty upload.
    r = client.post(
        f"/api/v1/projects/import-archive?name=x&destination={parent.as_posix()}",
        content=b"",
        headers=auth,
    )
    assert r.status_code == 422


def test_import_archive_requires_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(source)
    client, _settings = _client(monkeypatch, source)
    r = client.post("/api/v1/projects/import-archive?name=x&destination=/tmp", content=b"z")
    assert r.status_code == 401


# ── skills ───────────────────────────────────────────────────────────────


def test_skills_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, settings = _client(monkeypatch, project_path)
    auth = _auth(settings)

    r = client.get(f"/api/v1/skills?path={project_path.as_posix()}", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["skills"] == []  # no skill roots populated in the fixture

    r = client.get("/api/v1/skills", headers=auth)
    assert r.status_code == 400


def test_skills_finds_project_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    skill_dir = project_path / ".llm-wiki/skills/greet"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: Greet\ndescription: Says hi\n---\nHi there",
        encoding="utf-8",
    )
    client, settings = _client(monkeypatch, project_path)

    r = client.get(f"/api/v1/skills?path={project_path.as_posix()}", headers=_auth(settings))
    assert r.status_code == 200
    skills: list[dict[str, Any]] = r.json()["skills"]
    assert len(skills) == 1
    assert skills[0]["id"] == "greet"
    assert skills[0]["name"] == "Greet"
    assert skills[0]["description"] == "Says hi"
    assert skills[0]["source"] == "project"


# ── open-folder ──────────────────────────────────────────────────────────


def test_open_folder_validations(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, settings = _client(monkeypatch, project_path)
    auth = _auth(settings)

    # Non-existent directory → 404 (does not explode the process).
    r = client.post(
        "/api/v1/dialog/open-folder",
        json={"path": str(project_path / "does-not-exist")},
        headers=auth,
    )
    assert r.status_code == 404
    # Relative path → 400.
    r = client.post(
        "/api/v1/dialog/open-folder", json={"path": "relative/path"}, headers=auth
    )
    assert r.status_code == 400


def test_open_folder_invalid_body(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, settings = _client(monkeypatch, project_path)
    r = client.post("/api/v1/dialog/open-folder", json={}, headers=_auth(settings))
    assert r.status_code in (400, 422)


def test_import_archive_envelope_untouched_by_wildcard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """import-archive must stay reachable: the project wildcard would 404 it."""
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    _make_project(project_path)
    client, settings = _client(monkeypatch, project_path)
    r = client.post("/api/v1/projects/import-archive", content=b"x", headers=_auth(settings))
    # Not 404 "Not found" from the wildcard dispatcher — it reaches the handler.
    assert r.status_code != 404
    assert json.loads(r.text).get("error") != "Not found"
