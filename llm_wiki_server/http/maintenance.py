"""Project maintenance routes for the WebUI.

Browser replacements for the desktop-only file dialogs the Rust commands
relied on: export writes the archive into the app-root ``export/`` directory
(the browser cannot be handed a server-side save path), and import uploads
the archive via request body.

``POST /api/v1/projects/{id}/rebuild-index``  → ``{"ok":true,"pages":N,"groups":N}``
``POST /api/v1/projects/{id}/export-archive`` → ``{"ok":true,"filename":...,"path":...,"directory":...}``
``POST /api/v1/projects/import-archive``      → ``{"ok":true,"path":"..."}``

Registered before ``api.router`` so the concrete paths win over the
``{rest:path}`` project wildcard (route order matters — see ``app.py``).
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..commands import project_maintenance
from ..errors import ApiError
from .body import read_body_limited

API_PREFIX = "/api/v1"

router = APIRouter()

IMPORT_NAME_MAX = 120

# Source layout: <root>/llm_wiki_server/http/maintenance.py -> <root>/export
APP_ROOT = Path(__file__).resolve().parents[2]
EXPORT_DIR = APP_ROOT / "export"


def _resolve_project(request: Request, project_id: str) -> dict:
    from .. import projects

    try:
        return projects.resolve_project(settings_of(request), project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err


def settings_of(request: Request):
    return request.app.state.settings


@router.post(f"{API_PREFIX}/projects/{{project_id}}/rebuild-index")
async def rebuild_index(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    try:
        result = await asyncio.to_thread(
            project_maintenance.rebuild_wiki_index, project["path"]
        )
    except FileNotFoundError as err:
        raise ApiError(404, str(err)) from err
    except (OSError, ValueError) as err:
        raise ApiError(500, f"Index rebuild failed: {err}") from err
    return JSONResponse({"ok": True, "pages": result.pages, "groups": result.groups})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/export-archive")
async def export_archive(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    try:
        result = await asyncio.to_thread(
            project_maintenance.export_project_to_disk,
            project["path"],
            EXPORT_DIR,
            str(project.get("name") or "project"),
        )
    except FileNotFoundError as err:
        raise ApiError(404, str(err)) from err
    except (OSError, zipfile.BadZipFile, ValueError) as err:
        raise ApiError(500, f"Project export failed: {err}") from err
    return JSONResponse({"ok": True, **result})


def _read_import_query(request: Request) -> tuple[str, str]:
    name = request.query_params.get("name") or ""
    destination = request.query_params.get("destination") or ""
    if not name:
        raise ApiError(422, "Missing import name")
    if len(name) > IMPORT_NAME_MAX:
        raise ApiError(422, "Import name is too long")
    if not destination:
        raise ApiError(422, "Missing import destination")
    if not Path(destination).is_absolute():
        raise ApiError(400, "Import destination must be an absolute path")
    return name, destination


@router.post(f"{API_PREFIX}/projects/import-archive")
async def import_archive(request: Request) -> JSONResponse:
    name, destination = _read_import_query(request)
    body = await read_body_limited(request)
    if not body:
        raise ApiError(422, "Archive upload is empty")
    if len(body) > project_maintenance.IMPORT_BODY_BYTES:
        raise ApiError(413, "Archive upload is too large")

    def _import() -> str:
        try:
            return project_maintenance.import_project_archive(
                io.BytesIO(body), destination, name
            )
        except zipfile.BadZipFile as err:
            raise ApiError(400, f"Not a valid zip archive: {err}") from err
        except ValueError as err:
            raise ApiError(400, str(err)) from err
        except FileExistsError as err:
            raise ApiError(409, str(err)) from err
        except FileNotFoundError as err:
            raise ApiError(404, str(err)) from err
        except OSError as err:
            raise ApiError(500, f"Import failed: {err}") from err

    path = await asyncio.to_thread(_import)
    return JSONResponse({"ok": True, "path": path})
