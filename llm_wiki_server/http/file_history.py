"""File version history routes for the WebUI.

HTTP surface for the six ``#[tauri::command]`` file-history commands the
desktop build exposed (``file_history.rs``, ported in
``commands/file_history.py``). Without these routes the browser transport
raises ``WebUiUnsupportedError`` — visible as the broken "文件版本历史"
card on Settings → Maintenance and the editor's history panel.

``GET  /api/v1/projects/{id}/file-history/settings`` → ``{"ok":true,"settings":{...}}``
``POST /api/v1/projects/{id}/file-history/settings`` → ``{"ok":true,"settings":{...}}``
``GET  /api/v1/projects/{id}/file-history/stats``    → ``{"ok":true,"stats":{...}}``
``POST /api/v1/projects/{id}/file-history/clear``    → ``{"ok":true}``
``GET  /api/v1/projects/{id}/file-history/entries``  → ``{"ok":true,"entries":[...]}``
``POST /api/v1/projects/{id}/file-history/restore``  → ``{"ok":true,"content":"..."}``

Registered before ``api.router`` so the concrete paths win over the
``{rest:path}`` project wildcard (route order matters — see ``app.py``).
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..commands import file_history
from ..errors import ApiError
from . import security
from .body import read_body_limited

API_PREFIX = "/api/v1"

router = APIRouter()


def _resolve_project(request: Request, project_id: str) -> dict:
    from .. import projects

    try:
        return projects.resolve_project(request.app.state.settings, project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err


def _call_error(err: RuntimeError) -> ApiError:
    # The command layer raises RuntimeError carrying the Rust message text;
    # every raise site is a caller/path problem (no .llm-wiki, path outside
    # the project, oversized file, missing entry), so 400 fits.
    return ApiError(400, str(err))


@router.get(f"{API_PREFIX}/projects/{{project_id}}/file-history/settings")
async def get_file_history_settings(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    try:
        settings = await file_history.get_file_history_settings(project["path"])
    except RuntimeError as err:
        raise _call_error(err) from err
    return JSONResponse({"ok": True, "settings": settings})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/file-history/settings")
async def set_file_history_settings(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await _read_json(request)
    settings_payload = body.get("settings")
    if not isinstance(settings_payload, dict):
        raise ApiError(400, "Invalid JSON: missing field `settings`")
    try:
        saved = await file_history.set_file_history_settings(
            project["path"], settings_payload
        )
    except RuntimeError as err:
        raise _call_error(err) from err
    return JSONResponse({"ok": True, "settings": saved})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/file-history/stats")
async def get_file_history_stats(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    try:
        stats = await file_history.get_file_history_stats(project["path"])
    except RuntimeError as err:
        raise _call_error(err) from err
    return JSONResponse({"ok": True, "stats": stats})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/file-history/clear")
async def clear_file_history(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    try:
        await file_history.clear_file_history(project["path"])
    except RuntimeError as err:
        raise _call_error(err) from err
    return JSONResponse({"ok": True})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/file-history/entries")
async def list_file_history(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    file_path = security.raw_query_param(request, "path")
    if not file_path:
        raise ApiError(400, "Missing path query parameter")
    try:
        entries = await file_history.list_file_history(project["path"], file_path)
    except RuntimeError as err:
        raise _call_error(err) from err
    return JSONResponse({"ok": True, "entries": entries})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/file-history/restore")
async def restore_file_history(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await _read_json(request)
    file_path = body.get("path") or body.get("filePath")
    entry_id = body.get("entryId") or body.get("entry_id")
    if not isinstance(file_path, str) or not isinstance(entry_id, str):
        raise ApiError(400, "Invalid JSON: expected `path` and `entryId`")
    try:
        content = await file_history.restore_file_history(
            project["path"], file_path, entry_id
        )
    except RuntimeError as err:
        raise _call_error(err) from err
    return JSONResponse({"ok": True, "content": content})


async def _read_json(request: Request) -> dict:
    raw = await read_body_limited(request)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(400, f"Invalid JSON: {err}") from err
    if not isinstance(parsed, dict):
        raise ApiError(400, "JSON body must be an object")
    return parsed
