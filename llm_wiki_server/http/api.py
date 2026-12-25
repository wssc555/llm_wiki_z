"""REST + SSE surface — Python port of ``src-tauri/src/api_server.rs``.

Route table, status codes, JSON envelopes and header policy are copied from the
Rust server so the WebUI keeps working unchanged. Every route the Rust server
served is implemented; the only remaining ``501`` is a defensive guard for a
missing optional module, never a normal code path.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import ipaddress
import json
import logging
import mimetypes
import re
import socket
import threading
import time
from collections import deque
from pathlib import Path

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .. import __version__, config, projects, proxy
from ..commands import pdf_models, pdf_parse
from ..commands.project import path_norm
from ..errors import ApiError
from ..events import (
    SSE_HEARTBEAT_INTERVAL,
    SSE_SHUTDOWN,
    SSE_TIMEOUT,
    EventBus,
    app_shutdown_event,
    format_sse,
    wait_sse_item,
)
from ..ingest_leases import LeaseConflict
from ..storage import lance
from ..usage import UsageEvent, begin_inflight_request, end_inflight_request, record_event
from ..usage import tokens as usage_tokens
from ..usage.redact import TRUNCATION_MARKER
from ..wiki_pages import write_wiki_page_verified
from . import ingest as ingest_routes
from . import security, static_files
from .body import MAX_FILE_CONTENT_BYTES, read_body_limited

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
MAX_RAW_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_FILES = 2_000
HARD_MAX_FILES = 10_000
MAX_SEARCH_RESULTS = 50
PROXY_IDLE_TIMEOUT = 120.0

_ACTIVE_CONTENT_EXT = {"html", "htm", "xhtml", "svg"}
_TEXT_CONTENT_EXT = {
    "md",
    "mdx",
    "txt",
    "csv",
    "json",
    "yaml",
    "yml",
    "xml",
    "html",
    "htm",
    "log",
}
_HOP_BY_HOP = {"host", "content-length", "connection", "accept-encoding", "origin"}

router = APIRouter()


# ── helpers ──────────────────────────────────────────────────────────────


def settings_of(request: Request) -> config.Settings:
    return request.app.state.settings


def bus_of(request: Request) -> EventBus:
    return request.app.state.events


def ok(body: dict) -> JSONResponse:
    return JSONResponse({**body, "ok": True})


def not_ported(feature: str) -> ApiError:
    return ApiError(
        501,
        f"{feature} is not available in the Python service yet (migration in progress)",
    )


async def read_json(request: Request) -> dict:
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


def _param(request: Request, name: str, default: str | None = None) -> str | None:
    # Raw query parsing (percent-decode only) — Starlette's QueryParams would
    # also map ``+`` to space, which the Rust server never did.
    return security.raw_query_param(request, name, default)


def _bool_param(request: Request, name: str, default: bool = False) -> bool:
    raw = security.raw_query_param(request, name)
    if raw is None:
        return default
    return raw in ("1", "true", "True")


#: PDF engine ids accepted as a preprocessing-cache scope.
_CACHE_VARIANTS = frozenset({"mineru", "docling", "marker", "paddleocr", "pymupdf", "pdfmux"})


def _cache_variant_param(request: Request) -> str | None:
    """The PDF engine whose preprocessing cache should be used, if any.

    The value ends up in a file name, so only known engine ids are accepted.
    """
    raw = security.raw_query_param(request, "engine")
    if raw is None:
        return None
    value = raw.strip().lower()
    return value if value in _CACHE_VARIANTS else None


# ── health ───────────────────────────────────────────────────────────────


def health_body(request: Request) -> dict:
    # Imported lazily: the bridge module pulls in the http package, which is
    # still initialising while this router is being imported.
    from . import clip

    settings = settings_of(request)
    return {
        "ok": True,
        "status": request.app.state.api_status,
        "version": __version__,
        "authRequired": config.api_auth_required(settings),
        "authConfigured": config.api_token(settings) is not None,
        "tokenSource": config.api_token_source(settings),
        "enabled": config.api_enabled(settings),
        "mcpEnabled": config.api_mcp_enabled(settings),
        "allowUnauthenticated": config.api_allow_unauthenticated(settings),
        "allowLanAccess": config.api_allow_lan_access(settings),
        "webui": {
            "enabled": settings.static_dir is not None,
            "staticDir": str(settings.static_dir) if settings.static_dir else None,
            "headless": True,
        },
        "agent": {"chat": True, "streaming": True, "streamProtocol": "sse"},
        # Server-side truth for the Web Clipper bridge. The browser cannot probe
        # port 19827 reliably from a remote/HTTPS deployment, so it reads this
        # field instead of issuing a cross-port fetch.
        "clip": {"status": clip.clip_server_status(), "port": clip.PORT},
    }


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    return JSONResponse(health_body(request))


@router.get(f"{API_PREFIX}/health")
async def api_health(request: Request) -> JSONResponse:
    return JSONResponse(health_body(request))


@router.get(f"{API_PREFIX}/clips/pending")
async def clips_pending() -> JSONResponse:
    """Drain the Web Clipper queue through the main service.

    The clip bridge binds its own port (19827), which remote/HTTPS deployments
    do not publish. The WebUI used to poll ``http://<host>:19827/clips/pending``
    directly, leaving a permanently pending request when that port is
    unreachable. The bridge runs in this same process, so read its thread-safe
    in-memory queue here and let the browser use the same-origin API surface.
    """
    # Imported lazily for the same reason as health_body: the bridge module
    # pulls in the http package while this router is still being imported.
    from . import clip

    return JSONResponse({"ok": True, "clips": clip.pending_clips()})


@router.post(f"{API_PREFIX}/clips/project")
async def clips_set_project(request: Request) -> Response:
    """Same-origin proxy for the clip bridge's POST /project."""
    from . import clip

    body = (await read_body_limited(request)).decode("utf-8", errors="replace")
    result = clip.handle_set_project(body)
    status = 200 if json.loads(result).get("ok") is True else 400
    return Response(content=result, media_type="application/json", status_code=status)


@router.post(f"{API_PREFIX}/clips/projects")
async def clips_set_projects(request: Request) -> JSONResponse:
    """Same-origin proxy for the clip bridge's POST /projects."""
    from . import clip

    body = (await read_body_limited(request)).decode("utf-8", errors="replace")
    clip.handle_set_projects(body)
    return JSONResponse({"ok": True})


# ── settings persistence ─────────────────────────────────────────────────


@router.get(f"{API_PREFIX}/state")
async def get_state(request: Request) -> JSONResponse:
    settings = settings_of(request)
    path = settings.app_state_path()
    if path is None:
        raise ApiError(500, "App data directory is unavailable")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    # Anonymous read access needs the rest of the state (UI preferences) but
    # must never expose the API token itself.
    if not security.is_token_authorized(settings, request):
        state = copy.deepcopy(state)
        api_config = state.get("apiConfig")
        if isinstance(api_config, dict):
            api_config.pop("token", None)
    return JSONResponse({"ok": True, "state": state})


@router.put(f"{API_PREFIX}/state")
@router.post(f"{API_PREFIX}/state")
async def put_state(request: Request) -> JSONResponse:
    settings = settings_of(request)
    path = settings.app_state_path()
    if path is None:
        raise ApiError(500, "App data directory is unavailable")
    incoming_doc = await read_json(request)
    deletes = incoming_doc.get("deletes", [])
    if deletes is None:
        deletes = []
    if not isinstance(deletes, list) or not all(isinstance(key, str) for key in deletes):
        raise ApiError(400, "deletes must be an array of strings")
    if "state" in incoming_doc:
        incoming = incoming_doc.get("state")
    else:
        incoming = {key: value for key, value in incoming_doc.items() if key != "deletes"}
    if not isinstance(incoming, dict):
        raise ApiError(400, "state must be a JSON object")

    def persist() -> tuple[dict, int]:
        from ..process_locks import file_lock

        with file_lock(path.parent / "ingest-config.lock"), file_lock(path.with_suffix(".lock")):
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
            merged = dict(existing) if isinstance(existing, dict) else {}
            for key in deletes:
                merged.pop(key, None)
            merged.update(incoming)
            try:
                ingest_routes._atomic_write_json(path, merged)
                revision = ingest_routes.bump_config_revision(settings)
            except OSError as err:
                raise ApiError(500, f"Failed to persist app state: {err}") from err
            config.invalidate_app_state_cache()
            return merged, revision

    merged, revision = await asyncio.to_thread(persist)
    return JSONResponse({"ok": True, "state": merged, "configRevision": revision})


# ── projects ─────────────────────────────────────────────────────────────


@router.get(f"{API_PREFIX}/projects")
async def list_projects(request: Request) -> JSONResponse:
    settings = settings_of(request)
    items = projects.load_projects(settings)
    current = next((item for item in items if item["current"]), None)
    return JSONResponse({"ok": True, "projects": items, "currentProject": current})


@router.post(f"{API_PREFIX}/projects/open")
async def open_project(request: Request) -> JSONResponse:
    from ..commands import project as project_cmd

    body = await read_json(request)
    path = body.get("path")
    if not isinstance(path, str):
        raise ApiError(400, "Invalid JSON: missing field `path`")
    try:
        project = project_cmd.open_project(path)
    except (RuntimeError, ValueError) as err:
        raise ApiError(400, str(err)) from err
    projects.set_current_project(project["path"])
    config.invalidate_app_state_cache()
    _autostart_file_sync(request, project)
    return JSONResponse({"ok": True, "project": project})


@router.post(f"{API_PREFIX}/projects/create")
async def create_project(request: Request) -> JSONResponse:
    from ..commands import project as project_cmd

    body = await read_json(request)
    name, path = body.get("name"), body.get("path")
    if not isinstance(name, str) or not isinstance(path, str):
        raise ApiError(400, "Invalid JSON: expected `name` and `path`")
    try:
        project = project_cmd.create_project(name, path)
    except (RuntimeError, ValueError) as err:
        raise ApiError(400, str(err)) from err
    projects.set_current_project(project["path"])
    config.invalidate_app_state_cache()
    _autostart_file_sync(request, project)
    return JSONResponse({"ok": True, "project": project})


@router.get(f"{API_PREFIX}/skills")
async def list_skills(request: Request) -> JSONResponse:
    """Agent skills visible to a project (Settings → Skills, Chat picker).

    Mirrors the desktop ``agent_list_skills`` command: scans the project's
    ``.llm-wiki/skills`` plus the user-level ``~/.claude/skills`` etc. roots.
    """
    import dataclasses

    from ..agent.skills import list_available_skills

    raw = _param(request, "path")
    if not raw:
        raise ApiError(400, "Missing path query parameter")
    project_path = str(_resolve_fs_target(settings_of(request), raw, False))
    try:
        skills = await asyncio.to_thread(list_available_skills, project_path)
    except (OSError, ValueError) as err:
        raise ApiError(400, f"Skill scan failed: {err}") from err
    return JSONResponse(
        {"ok": True, "skills": [dataclasses.asdict(skill) for skill in skills]}
    )


def _autostart_file_sync(request: Request, project: dict) -> None:
    """Start the watcher in the background after a project is opened.

    The Rust UI triggered this from TypeScript; the WebUI transport cannot call
    those commands yet, so the service starts it itself — same snapshot/queue
    files, same ``file-sync://*`` events, just not request-scoped.
    """
    import asyncio

    from ..commands import file_sync

    bus = bus_of(request)
    project_path = project["path"]
    # `commands.project.create_project`/`open_project` return only name+path
    # (same as Rust), but the frontend filters `file-sync://*` payloads by
    # `projectId` — an empty string would make every event get dropped. Resolve
    # the registry id the same way `/file-sync/start` does.
    try:
        project_id = projects.resolve_project(settings_of(request), project_path)["id"]
    except LookupError:
        project_id = path_norm(project_path)

    async def boot() -> None:
        try:
            await asyncio.to_thread(
                file_sync.start_project_file_watcher, bus, project_id, project_path
            )
        except Exception:  # noqa: BLE001 - a watcher must never break project open
            import logging

            logging.getLogger(__name__).exception("file watcher failed to start")


    asyncio.create_task(boot())


# ── file sync (REST mirror of the Tauri commands) ────────────────────────


@router.post(f"{API_PREFIX}/projects/{{project_id}}/file-sync/start")
async def file_sync_start(request: Request, project_id: str) -> JSONResponse:
    import asyncio

    from ..commands import file_sync

    project = _resolve_project(request, project_id)
    body = await read_json(request)
    config_payload = body.get("sourceWatchConfig") or body.get("source_watch_config")
    state = await asyncio.to_thread(
        file_sync.start_project_file_watcher,
        bus_of(request),
        project["id"],
        project["path"],
        config_payload,
    )
    return JSONResponse({"ok": True, "state": state})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/file-sync/stop")
async def file_sync_stop(request: Request, project_id: str) -> JSONResponse:
    import asyncio

    from ..commands import file_sync

    _resolve_project(request, project_id)
    await asyncio.to_thread(file_sync.stop_project_file_watcher)
    return JSONResponse({"ok": True})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/file-sync/queue")
async def file_sync_queue(request: Request, project_id: str) -> JSONResponse:
    import asyncio

    from ..commands import file_sync

    project = _resolve_project(request, project_id)
    queue_state = await asyncio.to_thread(file_sync.get_file_change_queue, project["path"])
    return JSONResponse({"ok": True, "queue": queue_state})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/file-sync/status")
async def file_sync_status(request: Request, project_id: str) -> JSONResponse:
    from ..commands import file_sync

    project = _resolve_project(request, project_id)
    try:
        service = file_sync.get_service(project["path"], bus_of(request), project_id=project["id"])
    except RuntimeError:
        return JSONResponse({"ok": True, "status": {"watching": False}})
    return JSONResponse({"ok": True, "status": await service.status()})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/file-sync/rescan")
async def file_sync_rescan(request: Request, project_id: str) -> JSONResponse:
    import asyncio

    from ..commands import file_sync

    project = _resolve_project(request, project_id)
    body = await read_json(request)
    state = await asyncio.to_thread(
        file_sync.rescan_project_files,
        bus_of(request),
        project["id"],
        project["path"],
        body.get("sourceWatchConfig") or body.get("source_watch_config"),
    )
    return JSONResponse({"ok": True, "state": state})


def _resolve_project(request: Request, project_id: str) -> dict:
    try:
        return projects.resolve_project(settings_of(request), project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err


# ── project files ────────────────────────────────────────────────────────


def _node(path: Path, root: Path, recursive: bool, max_files: int, counter: list[int]) -> dict:
    name = path.name
    if name.startswith("."):
        raise StopIteration
    if path.is_symlink():
        raise StopIteration
    counter[0] += 1
    if counter[0] > max_files:
        raise ApiError(413, f"File listing exceeds maxFiles limit ({max_files})")
    is_dir = path.is_dir()
    children = _list_tree(root, path, recursive, max_files, counter) if recursive and is_dir else None
    return {
        "name": name,
        "path": _relative_to(root, path),
        "isDir": is_dir,
        "size": None if is_dir else path.stat().st_size,
        "children": children,
    }


def _list_tree(root: Path, directory: Path, recursive: bool, max_files: int, counter: list[int]) -> list[dict]:
    out: list[dict] = []
    try:
        entries = list(directory.iterdir())
    except OSError as err:
        raise ApiError(500, f"Failed to list directory: {err}") from err
    for entry in entries:
        try:
            out.append(_node(entry, root, recursive, max_files, counter))
        except StopIteration:
            continue
    out.sort(key=lambda node: (not node["isDir"], node["name"]))
    return out


def _relative_to(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root)).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def _project_join(root: Path, rel: str) -> Path:
    rel = rel.lstrip("/")
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise ApiError(400, "Path traversal is not allowed")
    joined = root / rel
    if joined.exists():
        resolved = joined.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise ApiError(400, "Resolved path escapes the project directory")
        return resolved
    parent = joined.parent
    if parent.exists() and not parent.resolve().is_relative_to(root.resolve()):
        raise ApiError(400, "Resolved parent escapes the project directory")
    return joined


@router.get(f"{API_PREFIX}/projects/{{project_id}}/files")
async def project_files(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    root_path = Path(project["path"])
    root_param = _param(request, "root", "wiki") or "wiki"
    recursive = (_param(request, "recursive", "true") or "true") != "false"
    raw_max = _param(request, "maxFiles")
    max_files = min(max(int(raw_max) if raw_max and raw_max.isdigit() else DEFAULT_MAX_FILES, 1), HARD_MAX_FILES)

    if root_param in ("all", ""):
        counter = [0]
        files: list[dict] = []
        for rel in ("purpose.md", "schema.md", "wiki", "raw/sources"):
            candidate = _project_join(root_path, rel)
            if not candidate.exists():
                continue
            try:
                files.append(_node(candidate, root_path, recursive, max_files, counter))
            except StopIteration:
                continue
        return JSONResponse(
            {
                "ok": True,
                "projectId": project["id"],
                "root": "all",
                "files": files,
                "truncated": False,
            }
        )

    if root_param not in ("wiki", "sources", "raw", "raw/sources"):
        raise ApiError(400, "root must be wiki, sources, or all")
    rel = "wiki" if root_param == "wiki" else "raw/sources"
    directory = _project_join(root_path, rel)
    counter = [0]
    files = _list_tree(root_path, directory, recursive, max_files, counter)
    return JSONResponse(
        {
            "ok": True,
            "projectId": project["id"],
            "root": rel,
            "files": files,
            "truncated": False,
        }
    )


def _is_public_rel(rel: str) -> bool:
    normalized = path_norm(rel).lstrip("/")
    if any(part == "" or part.startswith(".") for part in normalized.split("/")):
        return False
    lower = normalized.lower()
    return (
        lower in ("purpose.md", "schema.md")
        or lower.startswith("wiki/")
        or lower.startswith("raw/sources/")
    )


@router.get(f"{API_PREFIX}/projects/{{project_id}}/files/content")
async def project_file_content(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    rel = _param(request, "path")
    if not rel:
        raise ApiError(400, "Missing path query parameter")
    if not _is_public_rel(rel):
        raise ApiError(403, "Path is not exposed by the local API")
    if Path(rel).suffix.lstrip(".").lower() not in _TEXT_CONTENT_EXT:
        raise ApiError(415, "Only text-like project files can be read via this endpoint")
    path = _project_join(Path(project["path"]), rel)
    try:
        size = path.stat().st_size
    except OSError as err:
        raise ApiError(404, f"File not found: {err}") from err
    if size > MAX_FILE_CONTENT_BYTES:
        raise ApiError(413, "File is too large to return via API")
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ApiError(415, "File is not valid UTF-8 text") from err
    return JSONResponse({"ok": True, "projectId": project["id"], "path": rel, "content": content})


#: Only frontmatter + first heading are parsed for the sidebar tree; reading
#: a bounded head keeps the batch payload small even for very large pages.
_WIKI_INDEX_HEAD_CHARS = 8_192
_WIKI_PAGES_INDEX_CACHE_MAX_PROJECTS = 16
#: wiki_dir -> {absolute path: (mtime_ns, size, head)}
_wiki_pages_index_cache: dict[str, dict[str, tuple[int, int, str]]] = {}
_wiki_pages_index_lock = threading.Lock()


def _collect_wiki_pages_index(wiki_dir: Path) -> list[dict[str, object]]:
    cache_key = str(wiki_dir)
    with _wiki_pages_index_lock:
        previous = dict(_wiki_pages_index_cache.get(cache_key, {}))

    pages: list[dict[str, object]] = []
    current: dict[str, tuple[int, int, str]] = {}
    if wiki_dir.is_dir():
        for path in sorted(wiki_dir.rglob("*.md")):
            rel_parts = path.relative_to(wiki_dir).parts
            if path.name in ("index.md", "log.md"):
                continue
            if path.is_symlink() or any(part.startswith(".") for part in rel_parts):
                continue
            absolute = str(path).replace("\\", "/")
            try:
                stat_result = path.stat()
                mtime_ns = int(stat_result.st_mtime_ns)
                size = int(stat_result.st_size)
            except OSError:
                continue
            cached = previous.get(absolute)
            if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                head = cached[2]
            else:
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as fh:
                        head = fh.read(_WIKI_INDEX_HEAD_CHARS)
                except OSError:
                    continue
            current[absolute] = (mtime_ns, size, head)
            # mtimeNs rounds to a double in JS; deterministic, and the
            # client compares only rounded values, so reuse checks stay
            # exact (see the graph /metadata endpoint for the same note).
            pages.append({
                "path": absolute,
                "head": head,
                "size": size,
                "mtimeNs": mtime_ns,
            })

    with _wiki_pages_index_lock:
        _wiki_pages_index_cache.pop(cache_key, None)
        _wiki_pages_index_cache[cache_key] = current
        while len(_wiki_pages_index_cache) > _WIKI_PAGES_INDEX_CACHE_MAX_PROJECTS:
            oldest = next(iter(_wiki_pages_index_cache))
            _wiki_pages_index_cache.pop(oldest, None)
    return pages


@router.get(f"{API_PREFIX}/projects/{{project_id}}/wiki/pages-index")
async def project_wiki_pages_index(request: Request, project_id: str) -> JSONResponse:
    """Batch-read wiki page heads for the sidebar metadata tree.

    Each page head is cached by ``(mtime_ns, size)`` so refreshes only read
    new or changed files while still walking the directory for deletions.
    """
    project = _resolve_project(request, project_id)
    wiki_dir = _project_join(Path(project["path"]), "wiki")
    pages = await asyncio.to_thread(_collect_wiki_pages_index, wiki_dir)
    return JSONResponse({"ok": True, "projectId": project["id"], "pages": pages})


# ── raw files ────────────────────────────────────────────────────────────


@router.get(f"{API_PREFIX}/files/raw")
async def raw_file(request: Request) -> Response:
    settings = settings_of(request)
    if not (security.is_token_authorized(settings, request) or ingest_routes.worker_token_valid(request)):
        raise ApiError(401, "Unauthorized")
    raw_path = _param(request, "path")
    if not raw_path:
        raise ApiError(400, "Missing path query parameter")
    known_roots = [Path(item["path"]) for item in projects.load_projects(settings)]
    try:
        # `_param` already percent-decoded once (Rust `parse_query` parity);
        # a second `unquote` here would corrupt names containing literal
        # ``%2X``-looking sequences.
        canonical, size, body, is_file = await asyncio.to_thread(
            _read_raw_target, raw_path, known_roots
        )
    except PermissionError as err:
        raise ApiError(403, str(err)) from err
    except FileNotFoundError as err:
        raise ApiError(404, str(err)) from err
    except IsADirectoryError as err:
        raise ApiError(400, "Path is not a file") from err

    if size > MAX_RAW_FILE_BYTES:
        raise ApiError(413, "File is too large to serve over the WebUI")

    headers = {"Cache-Control": "no-cache"}
    headers.update(security.static_cors_headers(security.request_origin(request)))
    if canonical.suffix.lstrip(".").lower() in _ACTIVE_CONTENT_EXT:
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Disposition"] = f'attachment; filename="{canonical.name}"'
        headers["Content-Security-Policy"] = "default-src 'none'"
    else:
        headers["Content-Type"] = (
            mimetypes.guess_type(canonical.name)[0] or "application/octet-stream"
        )
        headers["X-Content-Type-Options"] = "nosniff"
    return Response(content=body, status_code=200, headers=headers)


def _read_raw_target(raw_path: str, known_roots: list[Path]) -> tuple[Path, int, bytes, bool]:
    """Resolve + read a raw file off the event loop."""
    canonical = Path(raw_path).resolve(strict=True)
    roots = [root.resolve() for root in known_roots if root.exists()]
    if not any(canonical.is_relative_to(root) for root in roots):
        raise PermissionError("Path is outside every known project")
    if not canonical.is_file():
        raise IsADirectoryError(str(canonical))
    return canonical, canonical.stat().st_size, canonical.read_bytes(), True


# ── filesystem bridge ────────────────────────────────────────────────────


def _fs_module():
    from ..commands import fs as fs_cmd

    return fs_cmd


def _resolve_fs_target(settings: config.Settings, raw: str, allow_missing: bool) -> Path:
    candidate = Path(raw)
    try:
        if allow_missing:
            unresolved = candidate.resolve(strict=False)
            probe = unresolved
            while not probe.exists():
                if probe.parent == probe:
                    raise ApiError(400, "Path has no existing parent directory")
                probe = probe.parent
            canonical = probe.resolve(strict=True) / unresolved.relative_to(probe)
        else:
            canonical = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as err:
        raise ApiError(404, f"Path not found: {err}") from err
    inside = any(
        canonical.is_relative_to(Path(project["path"]).resolve())
        for project in projects.load_projects(settings)
        if Path(project["path"]).exists()
    )
    if not inside:
        raise ApiError(403, "Path is outside every known project")
    if allow_missing and not candidate.exists():
        return canonical
    try:
        return candidate.resolve(strict=True)
    except (OSError, RuntimeError) as err:
        raise ApiError(404, f"Path not found: {err}") from err


@router.api_route(f"{API_PREFIX}/fs", methods=["GET", "PUT", "POST", "DELETE", "PATCH"])
@router.api_route(f"{API_PREFIX}/fs/{{suffix:path}}", methods=["GET", "PUT", "POST", "DELETE", "PATCH"])
async def fs_bridge(request: Request, suffix: str = "") -> Response:
    settings = settings_of(request)
    from . import ingest as ingest_routes

    if not (security.is_token_authorized(settings, request) or ingest_routes.worker_token_valid(request)):
        raise ApiError(401, "Unauthorized")
    fs_cmd = _fs_module()
    # Rust strips a leading slash off `/api/v1/fs`; FastAPI hands us `text`.
    # Normalise back to the Rust form so the branches below read the same.
    raw_suffix = (suffix or "").rstrip("/")
    target_rel = f"/{raw_suffix}" if raw_suffix else ""
    method = request.method

    def configured_scheduled_source(raw: str, allow_missing: bool) -> Path:
        candidate = Path(raw)
        try:
            canonical = candidate.resolve(strict=not allow_missing)
        except (OSError, RuntimeError) as resolve_error:
            raise ApiError(404, f"Path not found: {resolve_error}") from resolve_error
        registry = projects.load_projects(settings)
        for project in registry:
            project_root = Path(project["path"])
            scheduled = ingest_routes._scheduled_config(settings, project)
            configured = scheduled.get("path")
            if not isinstance(configured, str) or not configured:
                continue
            import_root = Path(configured)
            if not import_root.is_absolute():
                import_root = project_root / import_root
            try:
                import_root = import_root.resolve(strict=False)
            except (OSError, RuntimeError):
                continue
            if canonical == import_root or canonical.is_relative_to(import_root):
                return canonical
        raise ApiError(403, "Path is outside every configured scheduled-import source")

    def query_path(allow_missing: bool) -> Path:
        raw = _param(request, "path")
        if not raw:
            raise ApiError(400, "Missing path query parameter")
        try:
            return _resolve_fs_target(settings, raw, allow_missing)
        except ApiError as error:
            if error.status != 403 or method != "GET" or not ingest_routes.worker_token_valid(request):
                raise
            return configured_scheduled_source(raw, allow_missing)

    try:
        if target_rel == "/text" and method == "GET":
            target = query_path(False)
            # Presence, not truthiness: an explicit ``extractImages=false``
            # must stay text-only (it routes PDF text through the killable
            # extraction boundary), while an omitted param keeps the default
            # (None → include images).
            raw_extract = security.raw_query_param(request, "extractImages")
            extract: bool | None = None
            if raw_extract is not None:
                extract = raw_extract in ("1", "true", "True")
            variant = _cache_variant_param(request)
            content = await fs_cmd.read_file(str(target), extract, variant)
            return Response(content=content, media_type="text/plain; charset=utf-8")

        if target_rel == "/text" and method in ("PUT", "POST"):
            target = query_path(True)
            ingest_routes.assert_not_lease_blocked(request, target)
            body = (await read_body_limited(request)).decode("utf-8", errors="replace")
            encoding = (_param(request, "encoding", "utf8") or "utf8").lower()
            atomic = _bool_param(request, "atomic")
            if encoding == "base64":
                await fs_cmd.write_file_base64(str(target), body)
            elif atomic:
                await fs_cmd.write_file_atomic(str(target), body)
            else:
                await fs_cmd.write_file(str(target), body)
            return JSONResponse({"ok": True})

        if target_rel == "/base64" and method == "GET":
            target = query_path(False)
            return JSONResponse(await fs_cmd.read_file_as_base64(str(target)))

        if target_rel == "/stat" and method == "GET":
            target = query_path(False)
            path_str = str(target)
            size = await fs_cmd.get_file_size(path_str)
            modified = await fs_cmd.get_file_modified_time(path_str)
            md5 = await fs_cmd.get_file_md5(path_str) if _bool_param(request, "md5") and target.is_file() else None
            return JSONResponse(
                {
                    "ok": True,
                    "exists": True,
                    "path": path_str,
                    "isDirectory": target.is_dir(),
                    "size": size,
                    "modified": modified,
                    "md5": md5,
                }
            )

        if target_rel == "/list" and method == "GET":
            target = query_path(False)
            include_hidden = _bool_param(request, "includeHidden")
            max_depth_raw = _param(request, "maxDepth")
            max_depth = int(max_depth_raw) if max_depth_raw and max_depth_raw.isdigit() else None
            nodes = await fs_cmd.list_directory(str(target), include_hidden, max_depth)
            return JSONResponse(nodes)

        if target_rel == "/dir" and method == "POST":
            body = await read_json(request)
            raw = body.get("path")
            if not isinstance(raw, str):
                raise ApiError(400, "Invalid JSON: missing field `path`")
            target = _resolve_fs_target(settings, raw, True)
            ingest_routes.assert_not_lease_blocked(request, target)
            await fs_cmd.create_directory(str(target))
            return JSONResponse({"ok": True})

        if target_rel == "/copy" and method == "POST":
            body = await read_json(request)
            source, destination = body.get("source"), body.get("destination")
            if not isinstance(source, str) or not isinstance(destination, str):
                raise ApiError(400, "Invalid JSON: expected `source` and `destination`")
            try:
                src = _resolve_fs_target(settings, source, False)
            except ApiError as error:
                if error.status != 403 or not ingest_routes.worker_token_valid(request):
                    raise
                src = configured_scheduled_source(source, False)
            dst = _resolve_fs_target(settings, destination, True)
            ingest_routes.assert_not_lease_blocked(request, dst)
            if body.get("recursive") is True:
                await fs_cmd.copy_directory(str(src), str(dst))
            else:
                await fs_cmd.copy_file(str(src), str(dst))
            return JSONResponse({"ok": True})

        if target_rel == "/preprocess" and method == "POST":
            target = query_path(False)
            content = await fs_cmd.preprocess_file(str(target))
            return Response(content=content, media_type="text/plain; charset=utf-8")

        if target_rel == "" and method == "DELETE":
            target = query_path(False)
            ingest_routes.assert_not_lease_blocked(request, target)
            await fs_cmd.delete_file(str(target))
            return JSONResponse({"ok": True})
    except FileNotFoundError as err:
        raise ApiError(404, str(err)) from err
    except (ValueError, RuntimeError) as err:
        raise ApiError(400, str(err)) from err

    raise ApiError(404, "Not found")


# ── pages ────────────────────────────────────────────────────────────────


@router.post(f"{API_PREFIX}/projects/{{project_id}}/pages/write")
async def write_page(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await read_json(request)
    rel, content = body.get("path"), body.get("content")
    if not isinstance(rel, str) or not isinstance(content, str):
        raise ApiError(400, "Invalid JSON: expected `path` and `content`")
    if not rel.strip():
        raise ApiError(400, "path is required")
    ingest_routes.assert_not_lease_blocked(request, Path(project["path"]) / rel)
    try:
        result = await asyncio.to_thread(
            write_wiki_page_verified,
            project["path"],
            rel,
            content,
            body.get("allowOverwrite") is True,
        )
    except FileExistsError as err:
        raise ApiError(409, str(err)) from err
    except (ValueError, RuntimeError) as err:
        message = str(err)
        status = 400 if "path" in message or "too large" in message else 500
        raise ApiError(status, message) from err
    return JSONResponse({"ok": True, "projectId": project["id"], "result": result})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/pages/embed")
async def embed_page(request: Request, project_id: str) -> JSONResponse:
    from ..commands import page_embedding

    project = _resolve_project(request, project_id)
    body = await read_json(request)
    rel = body.get("path")
    if not isinstance(rel, str) or not rel.strip():
        raise ApiError(400, "path is required")
    ingest_routes.assert_not_lease_blocked(request, Path(project["path"]) / rel)

    settings = settings_of(request)
    state = config.load_app_state(settings) or {}
    embedding_config = state.get("embeddingConfig") if isinstance(state, dict) else None
    if not embedding_config:
        raise ApiError(400, "Embedding is not configured")

    try:
        result = await page_embedding.embed_wiki_page(
            project["path"], rel, embedding_config, body.get("force") is True
        )
    except page_embedding.PageEmbeddingError as err:
        status = page_embedding.HTTP_STATUS_BY_KIND.get(err.kind, 500)
        raise ApiError(status, err.message) from err
    except (ValueError, RuntimeError) as err:
        raise ApiError(400, str(err)) from err
    return JSONResponse({"ok": True, "projectId": project["id"], "result": result})


# ── search / graph / reviews ─────────────────────────────────────────────


@router.post(f"{API_PREFIX}/projects/{{project_id}}/search")
async def search_project(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await read_json(request)
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ApiError(400, "query is required")
    top_k = body.get("topK") or body.get("top_k") or 10
    top_k = min(max(int(top_k), 1), MAX_SEARCH_RESULTS)

    try:
        from ..commands import search as search_cmd
    except ImportError as err:
        raise not_ported("Hybrid search") from err

    uploaded_embedding = body.get("queryEmbedding") or body.get("query_embedding")
    if not uploaded_embedding:
        # Server-side fallback (design §5.3): clients that do not embed the
        # query themselves still get vector results while embedding is on.
        uploaded_embedding = await _resolve_server_query_embedding(
            settings_of(request), query
        )
    request_payload = {
        "query": query,
        "topK": top_k,
        "includeContent": bool(body.get("includeContent") or body.get("include_content")),
        "queryEmbedding": uploaded_embedding,
    }
    try:
        result = await search_cmd.search_project(
            project["path"], request_payload, vector_search=lance.search_chunks
        )
    except (ValueError, RuntimeError) as err:
        raise ApiError(500, str(err)) from err
    payload = result if isinstance(result, dict) else {}
    return JSONResponse(
        {
            "ok": True,
            "projectId": project["id"],
            "mode": payload.get("mode"),
            "note": "Search uses the shared backend hybrid retrieval service, combining keyword, vector, and one-hop knowledge-graph candidates. When embeddingConfig is enabled, the API automatically includes LanceDB vector results; clients may also pass queryEmbedding explicitly.",
            "tokenHits": payload.get("tokenHits"),
            "vectorHits": payload.get("vectorHits"),
            "graphHits": payload.get("graphHits"),
            "results": payload.get("results", []),
        }
    )


async def _resolve_server_query_embedding(
    settings: config.Settings, query: str
) -> list[float] | None:
    """Embed ``query`` (role=query) from the app-state embedding config.

    Any failure degrades to keyword + graph search; retrieval must stay usable
    when the model is missing or the endpoint is unreachable.
    """
    state = config.load_app_state(settings) or {}
    if not isinstance(state, dict):
        return None
    embedding_config = state.get("embeddingConfig")
    if not embedding_config:
        return None
    try:
        from ..commands import page_embedding

        coerced = page_embedding.coerce_embedding_config(embedding_config)
        if not coerced.enabled or not coerced.model.strip() or not coerced.endpoint.strip():
            return None
        return await page_embedding.fetch_embedding_with_retry(
            query, coerced, 0, role="query"
        )
    except Exception as err:  # noqa: BLE001 - optional stage-2 retrieval
        logger.warning("[Search] embedding disabled for this request: %s", err)
        return None


@router.get(f"{API_PREFIX}/projects/{{project_id}}/graph/metadata")
async def project_graph_metadata(request: Request, project_id: str) -> Response:
    from . import graph as graph_routes

    return await graph_routes.project_graph_metadata(request, project_id)


@router.get(f"{API_PREFIX}/projects/{{project_id}}/graph")
async def project_graph(request: Request, project_id: str) -> Response:
    from . import graph as graph_routes

    return await graph_routes.project_graph(request, project_id)


@router.post(f"{API_PREFIX}/projects/{{project_id}}/sources/rescan")
async def rescan_sources(request: Request, project_id: str) -> JSONResponse:
    """Invalidate caches and walk the project tree — port of ``handle_rescan``.

    The rescan proper is the same file-sync walk the watcher uses; the endpoint
    only adds a graph-cache invalidation so `/graph` reflects files found by
    this pass instead of serving its 8-item/5 s cache.
    """
    from ..commands import file_sync
    from . import graph as graph_routes

    project = _resolve_project(request, project_id)
    graph_routes.invalidate_graph_cache(Path(project["path"]))
    source_watch = _source_watch_config(settings_of(request), project["id"])
    result = await asyncio.to_thread(
        file_sync.rescan_project_files,
        bus_of(request),
        project["id"],
        project["path"],
        source_watch,
        False,
    )
    return JSONResponse({"ok": True, "projectId": project["id"], "result": result})


def _source_watch_config(settings: config.Settings, project_id: str) -> dict | None:
    """Per-project ``sourceWatchConfig`` with the legacy boolean fallback."""
    from ..commands.file_sync import SourceWatchConfig

    state = config.load_app_state(settings)
    if not isinstance(state, dict):
        return None
    configured = state.get("sourceWatchConfig")
    if isinstance(configured, dict):
        for key in (project_id, "default"):
            value = configured.get(key)
            if isinstance(value, dict):
                return value
    legacy = state.get("projectFileSyncEnabled")
    if isinstance(legacy, dict):
        for key in (project_id, "default"):
            enabled = legacy.get(key)
            if isinstance(enabled, bool):
                return SourceWatchConfig(enabled=enabled).to_dict()
    return None


# ── chat (agent runtime) ─────────────────────────────────────────────────


@router.post(f"{API_PREFIX}/projects/{{project_id}}/chat")
async def chat(request: Request, project_id: str) -> Response:
    from . import chat as chat_routes

    return await chat_routes.chat(request, project_id)


@router.post(f"{API_PREFIX}/projects/{{project_id}}/chat/{{session_id}}/cancel")
async def cancel_chat(request: Request, project_id: str, session_id: str) -> JSONResponse:
    from . import chat as chat_routes

    return await chat_routes.cancel_chat(request, project_id, session_id)


# ── SSE events ───────────────────────────────────────────────────────────


@router.api_route(
    f"{API_PREFIX}/events",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def events(request: Request) -> StreamingResponse:
    settings = settings_of(request)
    if not config.api_enabled(settings):
        raise ApiError(503, "API server is disabled in Settings → API Server")
    if not security.is_token_authorized(settings, request):
        raise ApiError(401, "Unauthorized")

    bus = bus_of(request)
    queue = bus.subscribe()
    shutdown = app_shutdown_event(request.app)

    async def stream():
        try:
            while True:
                item = await wait_sse_item(queue, SSE_HEARTBEAT_INTERVAL, shutdown)
                if item is SSE_SHUTDOWN:
                    break
                if item is SSE_TIMEOUT:
                    yield ": keepalive\n\n"
                    continue
                name, payload = item
                yield format_sse(name, payload)
        finally:
            bus.unsubscribe(queue)

    headers = {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    }
    headers.update(security.static_cors_headers(security.request_origin(request)))
    return StreamingResponse(stream(), status_code=200, headers=headers)


# ── upstream proxy ───────────────────────────────────────────────────────


_LLM_PROXY_URL_MARKERS = (
    "/chat/completions",
    ":generatecontent",
    ":streamgeneratecontent",
    "/messages",
    "/embeddings",
    ":embedcontent",
    ":batchembedcontents",
)
_LLM_PROXY_PAYLOAD_KEYS = ("messages", "contents", "input")
_GOOGLE_MODEL_IN_URL_RE = re.compile(r"/models/([^/:?]+)")
_PROXY_CAPTURE_LIMIT = 256 * 1024
_PROXY_GZIP_CAPTURE_LIMIT = 1024 * 1024


def _parse_proxy_request_payload(payload: object) -> dict | None:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _proxy_provider_name(url: str) -> str:
    try:
        host = (httpx.URL(url).host or "").lower()
    except Exception:  # noqa: BLE001
        host = ""
    if not host:
        return "proxy"
    if "openai.azure.com" in host or "azure" in host:
        return "azure"
    if host == "api.openai.com" or host.endswith(".openai.com"):
        return "openai"
    if "anthropic.com" in host:
        return "anthropic"
    if "googleapis.com" in host:
        return "google"
    if "ollama" in host:
        return "ollama"
    return host


def _detect_llm_proxy_call(url: str, payload: object) -> dict | None:
    """Identify LLM traffic passing through ``/proxy``.

    Requires both an LLM-style URL marker and a JSON body carrying a
    ``messages`` / ``contents`` / ``input`` field so non-LLM APIs are ignored.
    """
    lower_url = url.lower()
    if not any(marker in lower_url for marker in _LLM_PROXY_URL_MARKERS):
        return None
    parsed = _parse_proxy_request_payload(payload)
    if parsed is None:
        return None
    if not any(key in parsed for key in _LLM_PROXY_PAYLOAD_KEYS):
        return None
    raw_model = parsed.get("model")
    model = raw_model if isinstance(raw_model, str) else ""
    if not model:
        match = _GOOGLE_MODEL_IN_URL_RE.search(url)
        if match:
            model = match.group(1)
    is_embedding = (
        "/embeddings" in lower_url
        or ":embedcontent" in lower_url
        or ":batchembedcontents" in lower_url
    )
    return {
        "provider": _proxy_provider_name(url),
        "model": model or "unknown",
        "request_kind": "embedding" if is_embedding else "chat",
        "stream": bool(parsed.get("stream")) or "streamgeneratecontent" in lower_url,
        "request_body": parsed,
    }


def _record_proxy_event(
    info: dict,
    *,
    started_at_ms: int,
    t0: float,
    status: str,
    error: str | None,
    first_chunk_ms: int | None,
    response_text: str | None,
    usage: tuple[int | None, int | None] | None,
    completion_text: str | None,
) -> None:
    try:
        usage_input, usage_output = usage if usage is not None else (None, None)
        record_event(
            UsageEvent(
                source="proxy",
                provider=info["provider"],
                model=info["model"],
                started_at_ms=started_at_ms,
                request_kind=info["request_kind"],
                stream=bool(info.get("stream")),
                status=status,
                duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                first_token_ms=first_chunk_ms,
                request_body=info["request_body"],
                response_body=response_text,
                usage_input=usage_input,
                usage_output=usage_output,
                completion_text=completion_text,
                error=error,
            )
        )
    except Exception:  # noqa: BLE001 - usage logging must never break proxy
        logger.debug("[usage] failed to record proxy event", exc_info=True)


def _proxy_ip_disallowed(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


async def _assert_proxy_target_allowed(url: str, *, allow_private: bool) -> None:
    """Reject non-HTTP(S) and loopback/private/link-local upstream targets.

    Every address returned by DNS must be public unless ``proxyAllowPrivate``
    is explicitly enabled. Known residual risk: DNS rebinding between this
    resolution check and httpx's own connection resolution is not eliminated;
    closing that requires pinning the resolved address in a custom transport.
    """
    try:
        parsed = httpx.URL(url)
    except Exception as err:  # noqa: BLE001 - malformed URLs are caller errors
        raise ApiError(400, f"Invalid upstream URL: {err}") from err
    if parsed.scheme not in ("http", "https"):
        raise ApiError(400, "Only http and https upstream URLs are allowed")
    hostname = parsed.host
    if not hostname:
        raise ApiError(400, "Invalid upstream URL: missing host")
    host = hostname.strip("[]")
    if allow_private:
        return
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except (socket.gaierror, UnicodeError) as err:
        raise ApiError(400, f"Could not resolve upstream host: {host}") from err
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            if _proxy_ip_disallowed(str(sockaddr[0])):
                raise ApiError(403, "Private or local upstream URLs are not allowed")
        except ValueError:
            continue


@router.api_route(
    f"{API_PREFIX}/proxy",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def upstream_proxy(request: Request) -> Response:
    settings = settings_of(request)
    if not config.api_enabled(settings):
        raise ApiError(503, "API server is disabled in Settings → API Server")
    if not (security.is_token_authorized(settings, request) or ingest_routes.worker_token_valid(request)):
        raise ApiError(401, "Unauthorized")
    # Rust answers any non-POST proxy request with 405 after the auth gate;
    # the wildcard GET route would otherwise shadow it with a 404.
    if request.method != "POST":
        raise ApiError(405, "Method not allowed")

    body = await read_json(request)
    url = body.get("url")
    if not isinstance(url, str):
        raise ApiError(400, "Invalid JSON: missing field `url`")
    payload = body.get("body")
    if payload is not None and not isinstance(payload, str):
        raise ApiError(400, "Invalid JSON: `body` must be a string")
    # The background worker's credential is minted by this process for its own
    # child, so its outbound calls (user-configured LLM/embedding endpoints on
    # 127.0.0.1 or the LAN) are not an SSRF surface: no client data travels
    # through them. Everything else keeps the private-target guard.
    worker_trusted = ingest_routes.worker_token_valid(request)
    await _assert_proxy_target_allowed(
        url,
        allow_private=config.api_proxy_allow_private(settings) or worker_trusted,
    )

    upstream_method = str(body.get("method") or "GET").strip().upper()
    headers = {
        key: value
        for key, value in (body.get("headers") or {}).items()
        if key.lower() not in _HOP_BY_HOP
    }

    started_at_ms = int(time.time() * 1000)
    t0 = time.monotonic()
    llm_info = _detect_llm_proxy_call(url, payload)
    proxy_inflight = llm_info is not None
    if proxy_inflight:
        begin_inflight_request()

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=30.0, read=PROXY_IDLE_TIMEOUT, write=30.0, pool=30.0),
        # Mirror Rust `configure_http_client`: accept invalid certificates only
        # while an active proxy requested it.
        verify=proxy.tls_verify(),
        # Redirects stay disabled so downstream redirects cannot bypass the
        # private-target check above.
        follow_redirects=False,
    )
    try:
        upstream = await client.send(
            client.build_request(upstream_method, url, headers=headers, content=payload),
            stream=True,
        )
    except httpx.HTTPError as err:
        await client.aclose()
        if proxy_inflight:
            end_inflight_request()
        if llm_info is not None:
            _record_proxy_event(
                llm_info,
                started_at_ms=started_at_ms,
                t0=t0,
                status="error",
                error=str(err),
                first_chunk_ms=None,
                response_text=None,
                usage=None,
                completion_text=None,
            )
        raise ApiError(502, f"Upstream request failed: {err}") from err
    except BaseException:
        await client.aclose()
        if proxy_inflight:
            end_inflight_request()
        raise

    response_encoding = (upstream.headers.get("content-encoding") or "").strip().lower()
    collector = usage_tokens.SseUsageCollector() if llm_info is not None else None
    raw_capture = bytearray()
    gzip_capture = bytearray()
    line_buffer = bytearray()
    capture_truncated = False
    first_chunk_ms: int | None = None
    status = "ok"
    error_text: str | None = None
    completed = False
    upstream_failed = upstream.status_code >= 400

    def _feed_plain_chunk(chunk: bytes) -> None:
        if collector is None:
            return
        line_buffer.extend(chunk)
        while True:
            newline = line_buffer.find(b"\n")
            if newline < 0:
                break
            line = bytes(line_buffer[:newline])
            del line_buffer[: newline + 1]
            collector.feed(line)

    async def forward():
        nonlocal capture_truncated, first_chunk_ms, status, error_text, completed
        try:
            async for chunk in upstream.aiter_raw():
                if llm_info is not None:
                    if first_chunk_ms is None:
                        first_chunk_ms = int((time.monotonic() - t0) * 1000)
                    if response_encoding == "gzip":
                        if len(gzip_capture) < _PROXY_GZIP_CAPTURE_LIMIT:
                            room = _PROXY_GZIP_CAPTURE_LIMIT - len(gzip_capture)
                            gzip_capture.extend(chunk[:room])
                            if len(chunk) > room:
                                capture_truncated = True
                        else:
                            capture_truncated = True
                    elif response_encoding in ("", "identity"):
                        if len(raw_capture) < _PROXY_CAPTURE_LIMIT:
                            room = _PROXY_CAPTURE_LIMIT - len(raw_capture)
                            raw_capture.extend(chunk[:room])
                            if len(chunk) > room:
                                capture_truncated = True
                        else:
                            capture_truncated = True
                        _feed_plain_chunk(chunk)
                yield chunk
            completed = True
        except (asyncio.CancelledError, GeneratorExit):
            status = "cancelled"
            raise
        except Exception as err:  # noqa: BLE001 - recorded below, then re-raised
            status = "error"
            error_text = str(err)
            raise
        finally:
            if proxy_inflight:
                end_inflight_request()
            if not completed and status == "ok":
                status = "cancelled"
            if completed and upstream_failed:
                status = "error"
                error_text = f"HTTP {upstream.status_code}"
            if llm_info is not None:
                response_text: str | None = None
                usage_hint: tuple[int | None, int | None] | None = None
                completion_text: str | None = None
                try:
                    if response_encoding == "gzip":
                        if gzip_capture:
                            try:
                                decoded = gzip.decompress(bytes(gzip_capture)).decode(
                                    "utf-8", "replace"
                                )
                                response_text = decoded
                                if collector is not None:
                                    collector.feed_text(decoded)
                            except Exception:  # noqa: BLE001 - truncated/invalid gzip
                                response_text = f"<binary: {response_encoding}>"
                        else:
                            response_text = f"<binary: {response_encoding}>"
                    elif response_encoding in ("", "identity"):
                        if line_buffer.strip() and collector is not None:
                            collector.feed(bytes(line_buffer))
                        response_text = raw_capture.decode("utf-8", "replace")
                        if capture_truncated:
                            response_text += f"\n{TRUNCATION_MARKER}"
                    else:
                        # brotli / deflate / zstd: skip usage parsing, keep a marker.
                        response_text = f"<binary: {response_encoding}>"
                    if collector is not None:
                        usage_in, usage_out = collector.usage()
                        if usage_in is not None or usage_out is not None:
                            usage_hint = (usage_in, usage_out)
                        completion_text = collector.text() or None
                except Exception:  # noqa: BLE001 - capture failures are non-fatal
                    response_text = response_text or None
                _record_proxy_event(
                    llm_info,
                    started_at_ms=started_at_ms,
                    t0=t0,
                    status=status,
                    error=error_text,
                    first_chunk_ms=first_chunk_ms,
                    response_text=response_text,
                    usage=usage_hint,
                    completion_text=completion_text,
                )
            await upstream.aclose()
            await client.aclose()

    response_headers = {
        "Content-Type": upstream.headers.get("content-type", "application/octet-stream"),
        "Cache-Control": "no-store",
    }
    encoding = upstream.headers.get("content-encoding")
    if encoding:
        response_headers["Content-Encoding"] = encoding
    response_headers.update(security.static_cors_headers(security.request_origin(request)))
    return StreamingResponse(forward(), status_code=upstream.status_code, headers=response_headers)


# ── project routes addressed by a raw path as the id ─────────────────────
#
# The registry normally hands out UUIDs (``.llm-wiki/project.json``), but the
# Rust server also accepted a project *path* as the id. A path contains slashes,
# so a single ``{project_id}`` segment cannot match it once the URL is decoded.
# ── PDF parsing engines ──────────────────────────────────────────────────
#
# These routes are declared *before* the ``/projects/{rest:path}`` catch-all
# below, otherwise the catch-all would swallow ``pdf-parse``.


@router.post(f"{API_PREFIX}/projects/{{project_id}}/pdf-parse")
async def pdf_parse_document(request: Request, project_id: str) -> JSONResponse:
    """Parse a PDF with the selected engine.

    Body: ``{"engine": "...", "sourcePath": "...", "options": {...}}``.
    """
    project = _resolve_project(request, project_id)
    body = await read_json(request)

    engine_id = body.get("engine")
    if not isinstance(engine_id, str) or not engine_id.strip():
        raise ApiError(400, "Invalid JSON: missing field `engine`")
    engine_id = engine_id.strip().lower()

    source_path = body.get("sourcePath")
    if not isinstance(source_path, str) or not source_path.strip():
        raise ApiError(400, "Invalid JSON: missing field `sourcePath`")
    source_path = source_path.strip()

    options = body.get("options")
    if not isinstance(options, dict):
        options = {}

    # Bounded: a huge PDF through a chatty engine (Docling logs per page) can
    # emit hundreds of progress messages; only the tail is useful in the
    # response, so keep the last N and let the logger carry the full history.
    progress: deque[str] = deque(maxlen=50)

    def _on_progress(message: str) -> None:
        progress.append(message)
        logger.info("[pdf-parse] %s: %s", engine_id, message)

    def _parse_in_project() -> pdf_parse.PdfParseResult:
        """Resolve the source path and parse it. Runs off the event loop."""
        # The source must live inside the project — the same rule the
        # filesystem bridge applies, so a parse request cannot read arbitrary
        # files.
        project_root = Path(project["path"]).resolve()
        resolved = Path(source_path).resolve(strict=True)
        if not resolved.is_relative_to(project_root):
            raise ApiError(403, "Path is outside the project")
        return pdf_parse.parse_pdf(engine_id, resolved, options, _on_progress)

    try:
        result = await asyncio.to_thread(_parse_in_project)
    except pdf_parse.PdfEngineError as err:
        raise ApiError(400, str(err)) from err
    except ApiError:
        raise
    except FileNotFoundError as err:
        raise ApiError(404, str(err)) from err
    except (ValueError, RuntimeError) as err:
        raise ApiError(400, str(err)) from err

    return ok(
        {
            "engine": result.engine or engine_id,
            "markdown": result.markdown,
            "confidence": result.confidence,
            "progress": list(progress),
            "images": [
                {
                    "name": image.name,
                    "source": image.source or image.name,
                    "mime": image.mime,
                    "data": base64.b64encode(image.data).decode("ascii"),
                }
                for image in result.images
            ],
        }
    )


@router.get(f"{API_PREFIX}/pdf-engines/status")
async def pdf_engines_status(request: Request) -> JSONResponse:
    """Availability + model readiness of every PDF engine."""
    return ok(await asyncio.to_thread(pdf_models.all_engine_status))


@router.post(f"{API_PREFIX}/pdf-engines/{{engine}}/models/download")
async def pdf_engine_download_models(request: Request, engine: str) -> JSONResponse:
    """Start a background model download for ``engine``."""
    body = await read_json(request)
    source = body.get("source")
    source = source if isinstance(source, str) else "official"
    try:
        task = pdf_models.start_download(engine, source)
    except pdf_parse.PdfEngineError as err:
        raise ApiError(400, str(err)) from err
    return ok({"task": task})


@router.get(f"{API_PREFIX}/pdf-engines/{{engine}}/models/progress")
async def pdf_engine_download_progress(request: Request, engine: str) -> JSONResponse:
    """Progress of the model download for ``engine``."""
    try:
        pdf_parse.get_adapter(engine)
    except pdf_parse.PdfEngineError as err:
        raise ApiError(404, str(err)) from err
    task = pdf_models.get_task(engine)
    return ok({"task": task.snapshot() if task else None})


@router.post(f"{API_PREFIX}/pdf-engines/{{engine}}/models/cancel")
async def pdf_engine_cancel_download(request: Request, engine: str) -> JSONResponse:
    """Cancel a running model download."""
    try:
        task = pdf_models.cancel_download(engine)
    except pdf_parse.PdfEngineError as err:
        raise ApiError(400, str(err)) from err
    return ok({"task": task})


# ── Embedding models + embedding fetch ───────────────────────────────────
#
# Declared before the ``/projects/{rest:path}`` catch-all too. The download
# endpoints mirror the PDF-engine ones; ``/embedding/fetch`` backs the front
# end's ``embedding_fetch`` / ``embedding_fetch_batch`` commands, routing to
# the local in-process model or the configured cloud endpoint per
# ``embeddingConfig.mode``.


@router.get(f"{API_PREFIX}/embedding/models/status")
async def embedding_models_status(request: Request) -> JSONResponse:
    """Status + specs of the three local embedding models."""
    from ..commands import embedding_models

    return ok(await asyncio.to_thread(embedding_models.all_model_status))


@router.post(f"{API_PREFIX}/embedding/models/{{model}}/download")
async def embedding_model_download(request: Request, model: str) -> JSONResponse:
    """Start a background model download for ``model``."""
    from ..commands import embedding_models, local_embedding

    body = await read_json(request)
    source = body.get("source")
    # D4: the default download source is the China mirror; the UI always
    # passes an explicit value, this only covers bare API calls.
    source = source if isinstance(source, str) else "cn-mirror"
    try:
        task = embedding_models.start_download(model, source)
    except local_embedding.LocalEmbeddingError as err:
        raise ApiError(400, str(err)) from err
    return ok({"task": task})


@router.get(f"{API_PREFIX}/embedding/models/{{model}}/progress")
async def embedding_model_progress(request: Request, model: str) -> JSONResponse:
    """Progress of the (last) model download for ``model``."""
    from ..commands import embedding_models, local_embedding

    try:
        local_embedding.get_model_spec(model)
    except local_embedding.LocalEmbeddingError as err:
        raise ApiError(404, str(err)) from err
    task = embedding_models.get_task(model)
    return ok({"task": task.snapshot() if task else None})


@router.post(f"{API_PREFIX}/embedding/models/{{model}}/cancel")
async def embedding_model_cancel(request: Request, model: str) -> JSONResponse:
    """Cancel a running embedding-model download."""
    from ..commands import embedding_models, local_embedding

    try:
        task = embedding_models.cancel_download(model)
    except local_embedding.LocalEmbeddingError as err:
        raise ApiError(400, str(err)) from err
    return ok({"task": task})


@router.post(f"{API_PREFIX}/embedding/fetch")
async def embedding_fetch(request: Request) -> JSONResponse:
    """Single or batch embedding via the configured local/cloud mode."""
    from ..commands import page_embedding

    body = await read_json(request)
    raw_cfg = body.get("cfg")
    if raw_cfg is None:
        state = config.load_app_state(settings_of(request)) or {}
        raw_cfg = state.get("embeddingConfig") if isinstance(state, dict) else None
    if not isinstance(raw_cfg, dict):
        raise ApiError(400, "Embedding is not configured")

    try:
        coerced = page_embedding.coerce_embedding_config(raw_cfg)
    except Exception as err:  # noqa: BLE001 - malformed config
        raise ApiError(400, str(err)) from err

    role = body.get("role")
    role = role if role in ("query", "document") else "document"

    try:
        if "texts" in body:
            raw_texts = body.get("texts")
            if not isinstance(raw_texts, list) or any(
                not isinstance(item, str) for item in raw_texts
            ):
                raise ApiError(400, "`texts` must be an array of strings")
            if len(raw_texts) > 2048:
                raise ApiError(400, "Too many inputs (max 2048)")
            vectors = await page_embedding.fetch_embedding_batch(
                raw_texts, coerced, role=role
            )
            return ok({"embeddings": vectors})

        if "text" in body:
            text = body.get("text")
            if not isinstance(text, str):
                raise ApiError(400, "`text` must be a string")
            raw_retries = body.get("maxRetries", body.get("max_retries", 3))
            try:
                retries = max(0, min(5, int(raw_retries)))
            except (TypeError, ValueError):
                retries = 3
            vector = await page_embedding.fetch_embedding_with_retry(
                text, coerced, retries, role=role
            )
            return ok({"embedding": vector})
    except ApiError:
        raise
    except page_embedding.PageEmbeddingError as err:
        raise ApiError(502, err.message) from err
    except page_embedding._EmbeddingOther as err:  # noqa: SLF001 - shared transport error
        raise ApiError(502, str(err)) from err
    raise ApiError(400, "Expected `text` or `texts`")


# ── Vector store operations (WebUI parity for vector_* commands) ─────────


def _vector_project(request: Request, project_id: str) -> str:
    return _resolve_project(request, project_id)["path"]


@router.get(f"{API_PREFIX}/projects/{{project_id}}/vector/count")
async def vector_count(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    try:
        count = await asyncio.to_thread(lance.count_chunks, project_path)
    except Exception as err:  # noqa: BLE001
        raise ApiError(500, str(err)) from err
    return ok({"count": count})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/vector/index-stale")
async def vector_index_stale(request: Request, project_id: str) -> JSONResponse:
    """True when the chunk table was built under a different embedding config.

    Backs the persistent "配置已变更，向量库待重建" warning (design §6.3):
    derived from the stored config fingerprint sidecar, so it survives app
    restarts instead of living only in frontend memory.
    """
    project_path = _vector_project(request, project_id)
    from ..commands import page_embedding

    state = config.load_app_state(settings_of(request)) or {}
    raw_cfg = state.get("embeddingConfig") if isinstance(state, dict) else None
    if not raw_cfg:
        return ok({"stale": False})
    try:
        coerced = page_embedding.coerce_embedding_config(raw_cfg)
        stale = await asyncio.to_thread(page_embedding.vector_index_stale, project_path, coerced)
    except Exception as err:  # noqa: BLE001
        raise ApiError(500, str(err)) from err
    return ok({"stale": stale})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/vector/legacy-count")
async def vector_legacy_count(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    try:
        count = await asyncio.to_thread(lance.legacy_row_count, project_path)
    except Exception as err:  # noqa: BLE001
        raise ApiError(500, str(err)) from err
    return ok({"count": count})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/vector/upsert-chunks")
async def vector_upsert_chunks(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    body = await read_json(request)
    page_id = body.get("pageId")
    chunks = body.get("chunks")
    if not isinstance(page_id, str) or not page_id.strip():
        raise ApiError(400, "pageId is required")
    if not isinstance(chunks, list):
        raise ApiError(400, "chunks must be an array")
    try:
        written = await asyncio.to_thread(lance.upsert_chunks, project_path, page_id, chunks)
    except LeaseConflict:
        raise
    except (ValueError, RuntimeError) as err:
        raise ApiError(400, str(err)) from err
    except Exception as err:  # noqa: BLE001
        raise ApiError(500, str(err)) from err
    return ok({"written": written})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/vector/search")
async def vector_search(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    body = await read_json(request)
    embedding = body.get("queryEmbedding")
    if not isinstance(embedding, list) or not embedding:
        raise ApiError(400, "queryEmbedding is required")
    top_k = body.get("topK", 10)
    try:
        top_k = max(1, min(200, int(top_k)))
    except (TypeError, ValueError):
        top_k = 10
    try:
        results = await asyncio.to_thread(
            lance.search_chunks,
            project_path,
            [float(value) for value in embedding],
            top_k,
        )
    except Exception as err:  # noqa: BLE001 - dimension mismatch etc.
        raise ApiError(400, str(err)) from err
    return ok({"results": results})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/vector/delete-page")
async def vector_delete_page(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    body = await read_json(request)
    page_id = body.get("pageId")
    if not isinstance(page_id, str) or not page_id.strip():
        raise ApiError(400, "pageId is required")
    try:
        await asyncio.to_thread(lance.delete_page, project_path, page_id)
    except LeaseConflict:
        raise
    except (ValueError, RuntimeError) as err:
        raise ApiError(400, str(err)) from err
    return ok({})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/vector/clear")
async def vector_clear(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    try:
        await asyncio.to_thread(lance.clear_chunks, project_path)
    except LeaseConflict:
        raise
    except Exception as err:  # noqa: BLE001
        raise ApiError(500, str(err)) from err
    return ok({})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/vector/optimize")
async def vector_optimize(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    try:
        await asyncio.to_thread(lance.optimize_chunks, project_path)
    except Exception as err:  # noqa: BLE001 - maintenance is advisory
        logger.warning("[vector] optimize failed: %s", err)
    return ok({})


@router.post(f"{API_PREFIX}/projects/{{project_id}}/vector/drop-legacy")
async def vector_drop_legacy(request: Request, project_id: str) -> JSONResponse:
    project_path = _vector_project(request, project_id)
    try:
        await asyncio.to_thread(lance.drop_legacy, project_path)
    except LeaseConflict:
        raise
    except Exception as err:  # noqa: BLE001
        raise ApiError(500, str(err)) from err
    return ok({})


# This wildcard route re-splits the tail by known action suffixes so both id
# shapes resolve to the same handlers.

_PROJECT_SUFFIXES = (
    "files/content",
    "pages/embed",
    "pages/write",
    "sources/rescan",
    "sources/import-folder",
    "reviews/resolve",
    "file-sync/start",
    "file-sync/stop",
    "file-sync/queue",
    "file-sync/status",
    "file-sync/rescan",
    "rebuild-index",
    "export-archive",
    "file-history/settings",
    "file-history/stats",
    "file-history/clear",
    "file-history/entries",
    "file-history/restore",
    "files",
    "search",
    "graph",
    "reviews",
    "chat",
)

#: Allowed verbs per action. Rust matches ``(method, suffix)`` as a pair, so a
#: GET to ``/file-sync/start`` is a 404 there — and it must stay a 404 here:
#: otherwise browser prefetch, crawlers or log replay could mutate state.
_PROJECT_SUFFIX_METHODS: dict[str, frozenset[str]] = {
    "files": frozenset({"GET"}),
    "files/content": frozenset({"GET"}),
    "graph": frozenset({"GET"}),
    "reviews": frozenset({"GET"}),
    "file-sync/queue": frozenset({"GET"}),
    "file-sync/status": frozenset({"GET"}),
    "pages/write": frozenset({"POST"}),
    "pages/embed": frozenset({"POST"}),
    "search": frozenset({"POST"}),
    "reviews/resolve": frozenset({"POST"}),
    "sources/rescan": frozenset({"POST"}),
    "sources/import-folder": frozenset({"POST"}),
    "file-sync/start": frozenset({"POST"}),
    "file-sync/stop": frozenset({"POST"}),
    "file-sync/rescan": frozenset({"POST"}),
    "rebuild-index": frozenset({"POST"}),
    "export-archive": frozenset({"POST"}),
    "file-history/settings": frozenset({"GET", "POST"}),
    "file-history/stats": frozenset({"GET"}),
    "file-history/clear": frozenset({"POST"}),
    "file-history/entries": frozenset({"GET"}),
    "file-history/restore": frozenset({"POST"}),
    "chat": frozenset({"POST"}),
}


@router.api_route(
    f"{API_PREFIX}/projects/{{rest:path}}",
    methods=["GET", "POST", "PATCH", "DELETE", "PUT"],
)
async def project_rest(request: Request, rest: str) -> Response:
    for suffix in _PROJECT_SUFFIXES:
        marker = f"/{suffix}"
        if not rest.endswith(marker):
            continue
        project_id = rest[: -len(marker)]
        if not project_id:
            break
        if request.method not in _PROJECT_SUFFIX_METHODS.get(suffix, frozenset()):
            raise ApiError(404, "Not found")
        if suffix == "files":
            return await project_files(request, project_id)
        if suffix == "files/content":
            return await project_file_content(request, project_id)
        if suffix == "pages/write":
            return await write_page(request, project_id)
        if suffix == "pages/embed":
            return await embed_page(request, project_id)
        if suffix == "search":
            return await search_project(request, project_id)
        if suffix == "graph":
            return await project_graph(request, project_id)
        if suffix == "reviews":
            from . import reviews as review_routes

            return await review_routes.list_reviews(request, project_id)
        if suffix == "reviews/resolve":
            from . import reviews as review_routes

            return await review_routes.resolve_reviews(request, project_id)
        if suffix == "sources/rescan":
            return await rescan_sources(request, project_id)
        if suffix == "sources/import-folder":
            from . import source_import as source_import_routes

            return await source_import_routes.import_folder(request, project_id)
        if suffix == "file-sync/start":
            return await file_sync_start(request, project_id)
        if suffix == "file-sync/stop":
            return await file_sync_stop(request, project_id)
        if suffix == "file-sync/queue":
            return await file_sync_queue(request, project_id)
        if suffix == "file-sync/status":
            return await file_sync_status(request, project_id)
        if suffix == "file-sync/rescan":
            return await file_sync_rescan(request, project_id)
        if suffix == "rebuild-index":
            from . import maintenance as maintenance_routes

            return await maintenance_routes.rebuild_index(request, project_id)
        if suffix == "export-archive":
            from . import maintenance as maintenance_routes

            return await maintenance_routes.export_archive(request, project_id)
        if suffix == "file-history/settings":
            from . import file_history as file_history_routes

            if request.method == "GET":
                return await file_history_routes.get_file_history_settings(
                    request, project_id
                )
            return await file_history_routes.set_file_history_settings(
                request, project_id
            )
        if suffix == "file-history/stats":
            from . import file_history as file_history_routes

            return await file_history_routes.get_file_history_stats(request, project_id)
        if suffix == "file-history/clear":
            from . import file_history as file_history_routes

            return await file_history_routes.clear_file_history(request, project_id)
        if suffix == "file-history/entries":
            from . import file_history as file_history_routes

            return await file_history_routes.list_file_history(request, project_id)
        if suffix == "file-history/restore":
            from . import file_history as file_history_routes

            return await file_history_routes.restore_file_history(request, project_id)
        if suffix == "chat":
            return await chat(request, project_id)

    # `reviews/{review_id}` and `chat/{session_id}/cancel` end in a variable
    # segment, so they are matched structurally instead of by suffix.
    head, _, last = rest.rpartition("/")
    if head:
        if last == "cancel":
            chat_head, _, session_id = head.rpartition("/")
            if chat_head.endswith("/chat") and session_id:
                return await cancel_chat(request, chat_head[: -len("/chat")], session_id)
        review_head, _, marker = head.rpartition("/")
        if marker == "reviews" and review_head:
            from . import reviews as review_routes

            if request.method == "PATCH":
                return await review_routes.patch_review(request, review_head, last)
            if request.method == "DELETE":
                return await review_routes.delete_review(request, review_head, last)

    raise ApiError(404, "Not found")


# ── unmatched API paths: JSON 404, never Starlette's `{"detail": ...}` ───


@router.api_route(
    f"{API_PREFIX}/{{rest:path}}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
)
async def api_not_found(rest: str) -> Response:
    raise ApiError(404, "Not found")


# ── static WebUI (catch-all, declared last) ──────────────────────────────


@router.api_route("/{full_path:path}", methods=["GET", "HEAD"])
async def serve_webui(request: Request, full_path: str) -> Response:
    path = request.url.path
    if path == "/health" or path.startswith(API_PREFIX):
        raise ApiError(404, "Not found")
    if request.method not in ("GET", "HEAD"):
        raise ApiError(405, "Method not allowed")
    settings = settings_of(request)
    if settings.static_dir is None:
        raise ApiError(
            404,
            "WebUI is not bundled with this binary. Set LLM_WIKI_STATIC_DIR to the built "
            "`dist/` directory, or run `npm run build`.",
        )
    resolved = static_files.resolve_asset(settings.static_dir, full_path)
    relative = path_norm(str(resolved.relative_to(settings.static_dir.resolve())))
    return static_files.build_file_response(
        resolved,
        relative,
        settings=settings,
        cors=security.static_cors_headers(security.request_origin(request)),
        head_only=request.method == "HEAD",
    )
