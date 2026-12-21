"""HTTP contract tests for ``GET /api/v1/dialog/directories``.

The browser-side fallback folder picker (headless/cloud installs without
tkinter) navigates the server filesystem through this endpoint:

* ``path`` empty → the server user's home directory
* listing a directory → its subdirectories + the resolved path + the parent
* bad input → the JSON error envelope (400 relative, 404 missing/file)
* ``/drives`` → Windows-only drive view (400 elsewhere)
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app
from llm_wiki_server.http.dialog import DRIVES_PATH


def _client() -> tuple[TestClient, config.Settings]:
    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-dialog-"))
    settings = config.Settings(data_dir=tmp, web_token="tok-1")
    config.invalidate_app_state_cache()
    app = create_app(settings, EventBus())
    return TestClient(app), settings


def _auth(settings: config.Settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


def test_empty_path_lists_home() -> None:
    client, settings = _client()
    r = client.get("/api/v1/dialog/directories", headers=_auth(settings))
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == str(Path.home())
    assert isinstance(body["directories"], list)


def test_lists_subdirectories_with_parent() -> None:
    client, settings = _client()
    root = Path(tempfile.mkdtemp(prefix="llmwiki-picker-"))
    (root / "alpha").mkdir()
    (root / "beta").mkdir()
    (root / "notes.txt").write_text("not a dir", encoding="utf-8")

    r = client.get(
        "/api/v1/dialog/directories",
        params={"path": str(root)},
        headers=_auth(settings),
    )
    assert r.status_code == 200
    body = r.json()
    names = [entry["name"] for entry in body["directories"]]
    assert names == ["alpha", "beta"]  # files skipped, case-insensitive order
    for entry in body["directories"]:
        assert Path(entry["path"]).is_absolute()
    # parent chain ends at None only at the filesystem root; here it must
    # simply be a directory string (or /drives for a Windows temp root).
    assert body["parent"] is None or Path(body["parent"]).is_absolute() or body["parent"] == DRIVES_PATH


def test_missing_path_404_envelope() -> None:
    client, settings = _client()
    missing = Path(tempfile.mkdtemp(prefix="llmwiki-miss-")) / "nope"
    r = client.get(
        "/api/v1/dialog/directories",
        params={"path": str(missing)},
        headers=_auth(settings),
    )
    assert r.status_code == 404
    body = r.json()
    assert body["ok"] is False
    assert "error" in body


def test_relative_path_400() -> None:
    client, settings = _client()
    r = client.get(
        "/api/v1/dialog/directories",
        params={"path": "relative/path"},
        headers=_auth(settings),
    )
    assert r.status_code == 400


def test_file_path_404() -> None:
    client, settings = _client()
    root = Path(tempfile.mkdtemp(prefix="llmwiki-file-"))
    target = root / "plain.txt"
    target.write_text("x", encoding="utf-8")
    r = client.get(
        "/api/v1/dialog/directories",
        params={"path": str(target)},
        headers=_auth(settings),
    )
    assert r.status_code == 404


@pytest.mark.skipif(
    __import__("sys").platform != "win32", reason="drive view is Windows-only"
)
def test_drives_view_on_windows() -> None:
    client, settings = _client()
    r = client.get(
        "/api/v1/dialog/directories",
        params={"path": DRIVES_PATH},
        headers=_auth(settings),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["parent"] is None
    assert len(body["directories"]) >= 1


@pytest.mark.skipif(
    __import__("sys").platform == "win32", reason="drive view is Windows-only"
)
def test_drives_view_rejected_elsewhere() -> None:
    client, settings = _client()
    r = client.get(
        "/api/v1/dialog/directories",
        params={"path": DRIVES_PATH},
        headers=_auth(settings),
    )
    assert r.status_code == 400
