"""HTTP contract tests for the external source-import routes.

Covers the endpoints backing 原始资料 → 导入文件夹 (sources-view →
importSourceFolder), which must reach folders OUTSIDE every known project —
the generic ``/fs`` bridge rejects those by design:

* ``GET  /api/v1/import-source/tree``                  — read-only tree listing
* ``POST /api/v1/projects/{id}/sources/import-folder`` — validated batch copy

Both id shapes are exercised: the UUID id hits the concrete route registered
before ``api.router``; a slash-containing project path id must resolve through
api.py's ``{rest:path}`` wildcard dispatcher (``sources/import-folder``
suffix).
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, projects
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app, source_import


def _client(monkeypatch: pytest.MonkeyPatch, project_path: Path):
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-import-"))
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


def _auth(settings: config.Settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


def _external_folder() -> Path:
    root = Path(tempfile.mkdtemp(prefix="llmwiki-src-"))
    (root / "keep.md").write_text("# keep", encoding="utf-8")
    (root / "nested").mkdir()
    (root / "nested/notes.md").write_text("notes", encoding="utf-8")
    (root / ".hidden").mkdir()
    (root / ".hidden/idea.md").write_text("hidden idea", encoding="utf-8")
    (root / ".cache").mkdir()
    (root / ".cache/stale.txt").write_text("cache", encoding="utf-8")
    return root


# ── tree listing ─────────────────────────────────────────────────────────


def test_tree_lists_hidden_entries_with_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    external = _external_folder()

    r = client.get(
        "/api/v1/import-source/tree",
        params={"path": str(external)},
        headers=_auth(settings),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True

    nodes = {node["name"]: node for node in body["nodes"]}
    # Hidden entries are included (folder import legitimately carries them).
    assert set(nodes) == {"keep.md", "nested", ".hidden", ".cache"}
    # Directories first, then files.
    assert list(nodes) == sorted(nodes, key=lambda n: (not nodes[n]["is_dir"], n))

    keep = nodes["keep.md"]
    assert keep["is_dir"] is False
    assert keep["size"] == len(b"# keep")
    assert keep["path"].replace("\\", "/").endswith("/keep.md")

    nested_children = {child["name"] for child in nodes["nested"]["children"]}
    assert nested_children == {"notes.md"}
    assert nodes[".cache"]["children"][0]["name"] == "stale.txt"

    # Windows path spelling is normalised to forward slashes.
    for node in nodes.values():
        assert "\\" not in node["path"]


def test_tree_rejects_relative_and_missing_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)

    r = client.get(
        "/api/v1/import-source/tree",
        params={"path": "relative/folder"},
        headers=_auth(settings),
    )
    assert r.status_code == 400

    r = client.get("/api/v1/import-source/tree", headers=_auth(settings))
    assert r.status_code == 400

    r = client.get(
        "/api/v1/import-source/tree",
        params={"path": str(project_path / "does-not-exist")},
        headers=_auth(settings),
    )
    assert r.status_code == 404

    # An existing FILE is not a directory.
    existing_file = project_path / "plain.txt"
    existing_file.write_text("x", encoding="utf-8")
    r = client.get(
        "/api/v1/import-source/tree",
        params={"path": str(existing_file)},
        headers=_auth(settings),
    )
    assert r.status_code == 400


def test_tree_requires_token(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    r = client.get("/api/v1/import-source/tree", params={"path": str(project_path)})
    assert r.status_code == 401


def test_import_roots_allowlist_blocks_other_directories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    allowed = _external_folder()
    denied = _external_folder()
    monkeypatch.setenv(source_import.IMPORT_ROOTS_ENV, str(allowed))

    ok = client.get(
        "/api/v1/import-source/tree",
        params={"path": str(allowed)},
        headers=_auth(settings),
    )
    assert ok.status_code == 200

    blocked = client.get(
        "/api/v1/import-source/tree",
        params={"path": str(denied)},
        headers=_auth(settings),
    )
    assert blocked.status_code == 403

    copy = client.post(
        "/api/v1/projects/proj-1/sources/import-folder",
        json={
            "sourceFolder": str(denied),
            "folderName": "nope",
            "files": ["keep.md"],
        },
        headers=_auth(settings),
    )
    assert copy.status_code == 403


# ── batch copy ───────────────────────────────────────────────────────────


def test_import_folder_copies_selected_files(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    external = _external_folder()

    r = client.post(
        "/api/v1/projects/proj-1/sources/import-folder",
        json={
            "sourceFolder": str(external),
            "folderName": "imported",
            "files": ["keep.md", "nested/notes.md", ".hidden/idea.md"],
        },
        headers=_auth(settings),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["projectId"] == "proj-1"
    assert body["skipped"] == []
    assert [Path(p) for p in body["imported"]] == [
        project_path / "raw" / "sources" / "imported" / "keep.md",
        project_path / "raw" / "sources" / "imported" / "nested" / "notes.md",
        project_path / "raw" / "sources" / "imported" / ".hidden" / "idea.md",
    ]

    copied_root = project_path / "raw" / "sources" / "imported"
    assert (copied_root / "keep.md").read_text(encoding="utf-8") == "# keep"
    assert (copied_root / "nested" / "notes.md").read_text(encoding="utf-8") == "notes"
    assert (copied_root / ".hidden" / "idea.md").read_text(encoding="utf-8") == "hidden idea"


def test_import_folder_reports_per_file_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    external = _external_folder()

    r = client.post(
        "/api/v1/projects/proj-1/sources/import-folder",
        json={
            "sourceFolder": str(external),
            "folderName": "imported",
            "files": ["keep.md", "nested/vanished.md"],
        },
        headers=_auth(settings),
    )
    assert r.status_code == 200
    body = r.json()
    assert [Path(p) for p in body["imported"]] == [
        project_path / "raw" / "sources" / "imported" / "keep.md"
    ]
    assert len(body["skipped"]) == 1
    assert body["skipped"][0]["name"] == "nested/vanished.md"
    assert body["skipped"][0]["reason"] == "copy-failed"


def test_import_folder_rejects_project_scoped_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    (project_path / "raw/sources").mkdir(parents=True)
    client, settings = _client(monkeypatch, project_path)

    for source in (project_path, project_path / "raw/sources"):
        r = client.post(
            "/api/v1/projects/proj-1/sources/import-folder",
            json={
                "sourceFolder": str(source),
                "folderName": "imported",
                "files": ["keep.md"],
            },
            headers=_auth(settings),
        )
        assert r.status_code == 400
        assert "Cannot import the project folder" in r.json()["error"]

    # A parent of the project is equally rejected (the project must never be
    # copied into itself).
    parent = project_path.parent
    r = client.post(
        "/api/v1/projects/proj-1/sources/import-folder",
        json={
            "sourceFolder": str(parent),
            "folderName": "imported",
            "files": [project_path.name],
        },
        headers=_auth(settings),
    )
    assert r.status_code == 400


def test_import_folder_rejects_path_escapes(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    external = _external_folder()

    for files in (
        ["../escape.txt"],
        ["nested/../../escape.txt"],
        ["a\\b.txt"],
        ["C:/boot.log"],
        ["/absolute.txt"],
        ["nested//notes.md"],
        [""],
    ):
        r = client.post(
            "/api/v1/projects/proj-1/sources/import-folder",
            json={
                "sourceFolder": str(external),
                "folderName": "imported",
                "files": files,
            },
            headers=_auth(settings),
        )
        assert r.status_code == 400, files

    r = client.post(
        "/api/v1/projects/proj-1/sources/import-folder",
        json={
            "sourceFolder": str(external),
            "folderName": "nested/folder",
            "files": ["keep.md"],
        },
        headers=_auth(settings),
    )
    assert r.status_code == 400


def test_import_folder_resolves_through_wildcard_for_path_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    external = _external_folder()

    # A slash-containing project path id must resolve through api.py's
    # `{rest:path}` wildcard dispatch (single-segment FastAPI route params
    # never match it).
    r = client.post(
        f"/api/v1/projects/{project_path.as_posix()}/sources/import-folder",
        json={
            "sourceFolder": str(external),
            "folderName": "imported",
            "files": ["keep.md"],
        },
        headers=_auth(settings),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert (project_path / "raw/sources/imported/keep.md").exists()

    # Wrong method on the wildcard suffix stays a JSON 404.
    r = client.get(
        f"/api/v1/projects/{project_path.as_posix()}/sources/import-folder",
        headers=_auth(settings),
    )
    assert r.status_code == 404


def test_import_folder_validates_request_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = Path(tempfile.mkdtemp(prefix="llmwiki-proj-"))
    client, settings = _client(monkeypatch, project_path)
    external = _external_folder()
    url = "/api/v1/projects/proj-1/sources/import-folder"

    # Missing sourceFolder.
    r = client.post(url, json={"files": ["keep.md"]}, headers=_auth(settings))
    assert r.status_code == 400

    # sourceFolder must be absolute.
    r = client.post(
        url,
        json={"sourceFolder": "relative", "files": ["keep.md"]},
        headers=_auth(settings),
    )
    assert r.status_code == 400

    # Unknown source folder.
    r = client.post(
        url,
        json={
            "sourceFolder": str(external / "nope"),
            "folderName": "imported",
            "files": ["keep.md"],
        },
        headers=_auth(settings),
    )
    assert r.status_code == 404

    # Empty / non-string files.
    r = client.post(
        url,
        json={"sourceFolder": str(external), "folderName": "imported", "files": []},
        headers=_auth(settings),
    )
    assert r.status_code == 400
    r = client.post(
        url,
        json={"sourceFolder": str(external), "folderName": "imported", "files": [42]},
        headers=_auth(settings),
    )
    assert r.status_code == 400

    # Unknown project id keeps the JSON 404 envelope.
    r = client.post(
        "/api/v1/projects/unknown-id/sources/import-folder",
        json={"sourceFolder": str(external), "folderName": "imported", "files": ["keep.md"]},
        headers=_auth(settings),
    )
    assert r.status_code == 404

    # No token.
    r = client.post(
        url,
        json={"sourceFolder": str(external), "folderName": "imported", "files": ["keep.md"]},
    )
    assert r.status_code == 401
