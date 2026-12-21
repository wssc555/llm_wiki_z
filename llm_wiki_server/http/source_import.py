"""External-folder source import for the WebUI.

Supports the 原始资料 → 导入文件夹 flow (``sources-view`` →
``importSourceFolder``), which must read from ANY folder the user picked via
the native dialog (``POST /dialog/directory``). The generic ``/fs`` bridge
stays restricted to known project roots (``_resolve_fs_target``), so the
import needs its own narrowly scoped endpoints:

``GET /api/v1/import-source/tree?path=<abs>&maxDepth=<1..30>``
    Read-only ``FileNode`` tree of any existing directory. Hidden entries are
    included (the import legitimately carries dotfolders) and every file node
    carries a ``size`` when its stat succeeds (the field is omitted on stat
    failure) so the frontend can apply its max-size filter without a per-file
    ``/fs/stat`` round trip. Names, shape and sizes only — no file content is
    served.

``POST /api/v1/projects/{project_id}/sources/import-folder``
    ``{"sourceFolder": "<abs>", "folderName": "<name>", "files": ["a/b.md", ...]}``
    Copies the requested relative files from ``sourceFolder`` into
    ``<project>/raw/sources/<folderName>/...`` and returns per-file results.
    Guards: ``sourceFolder`` must be an existing absolute directory; it must
    not be the project directory or inside it (and the project must not be
    inside it); every relative must be a clean POSIX sub-path (no ``..``, no
    backslashes, no absolute/drive prefixes) resolving inside
    ``sourceFolder``. Filtering (sensitive config, watch rules, max size)
    stays in the frontend — this endpoint copies exactly what it is told,
    inside the two validated roots only.

Security posture (deliberate, accepted trade-off):

``/import-source/tree`` intentionally lists ANY absolute directory the user
picked in the native folder dialog — unlike ``/fs``, which is restricted to
known project roots. That means a client holding the API token can enumerate
directory names, shapes and file sizes across the whole machine. This is
accepted because the server is a LOCAL, single-user WebUI: the token already
grants full project read/write (including arbitrary file writes inside
projects), so the marginal exposure is limited to metadata outside project
roots, and the feature cannot work without it. Mitigations that stay in
place: token auth middleware on every ``/api/v1`` route (no anonymous
access), responses carry names/sizes only — never file content — and the copy
endpoint validates both roots plus every relative path, so content always
flows through the guarded copy path. When exposing the server beyond
localhost, set ``LLM_WIKI_IMPORT_ROOTS`` to an ``os.pathsep``-separated list
of absolute directories; both endpoints then reject any path outside those
roots. Without that env var the legacy unrestricted behaviour is preserved
for local single-user installs.

Both routes are registered before ``api.router`` so the concrete paths win
over the ``{rest:path}`` project wildcard (route order matters — see
``app.py``). Token auth is enforced by the app middleware for every
``/api/v1`` path.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..commands import fs as fs_cmd
from ..errors import ApiError
from . import security

API_PREFIX = "/api/v1"

router = APIRouter()

#: Depth clamp mirrors ``commands/fs.py::list_directory`` (1..30).
_MAX_TREE_DEPTH = 30
_DEFAULT_TREE_DEPTH = 30
#: Hard cap on listed entries so a pathological tree cannot pin the server.
_MAX_TREE_ENTRIES = 100_000
#: Cap on per-request file copies.
_MAX_IMPORT_FILES = 20_000

#: Optional allowlist for deployments exposed beyond localhost.
IMPORT_ROOTS_ENV = "LLM_WIKI_IMPORT_ROOTS"


def _configured_import_roots() -> list[Path]:
    raw = os.environ.get(IMPORT_ROOTS_ENV, "")
    roots: list[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        try:
            roots.append(Path(part).resolve(strict=True))
        except (OSError, RuntimeError):
            # A stale root must not silently widen the allowlist — skip it.
            continue
    return roots


def _assert_import_root(path: Path) -> None:
    roots = _configured_import_roots()
    if not roots:
        return
    if not any(path == root or path.is_relative_to(root) for root in roots):
        raise ApiError(403, f"Path is outside {IMPORT_ROOTS_ENV}: {path}")


def _resolve_project(request: Request, project_id: str) -> dict:
    from .. import projects

    try:
        return projects.resolve_project(request.app.state.settings, project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err


# ── external tree ────────────────────────────────────────────────────────


def _is_absolute_path(path: str) -> bool:
    """Mirror of ``commands/fs.py`` cross-platform absolute-path check."""
    if not path:
        return False
    if Path(path).is_absolute():
        return True
    if (
        len(path) >= 3
        and path[1] == ":"
        and path[0].isascii()
        and path[0].isalpha()
        and path[2] in ("/", "\\")
    ):
        return True
    return path.startswith("\\\\") or path.startswith("//")


def _build_tree(
    directory: Path,
    depth: int,
    max_depth: int,
    counter: list[int],
) -> list[dict[str, Any]]:
    if depth >= max_depth:
        return []

    try:
        with os.scandir(directory) as scanner:
            # Symlinks are skipped: a link could point anywhere on disk (or
            # loop), and the project-file listing in ``api.py`` skips them too.
            candidates = [entry for entry in scanner if not entry.is_symlink()]
    except OSError as exc:
        raise ApiError(500, f"Failed to read directory '{directory}': {exc}") from exc

    described: list[tuple[str, str, bool]] = []
    for entry in candidates:
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        described.append((entry.name, entry.path, is_dir))
    described.sort(key=lambda item: (0 if item[2] else 1, item[0]))

    nodes: list[dict[str, Any]] = []
    for name, entry_path, is_dir in described:
        counter[0] += 1
        if counter[0] > _MAX_TREE_ENTRIES:
            raise ApiError(413, f"Directory listing exceeds {_MAX_TREE_ENTRIES} entries")
        node: dict[str, Any] = {
            "name": name,
            "path": entry_path.replace("\\", "/"),
            "is_dir": is_dir,
        }
        if is_dir:
            children = _build_tree(Path(entry_path), depth + 1, max_depth, counter)
            if children:
                node["children"] = children
        else:
            try:
                node["size"] = Path(entry_path).stat().st_size
            except OSError:
                # Stat failure: omit the field instead of faking 0 — the
                # frontend treats a missing size as unreadable and skips the
                # file, so a 0 here would bypass its max-size filter.
                pass
        nodes.append(node)
    return nodes


@router.get(f"{API_PREFIX}/import-source/tree")
async def import_source_tree(request: Request) -> JSONResponse:
    raw_path = security.raw_query_param(request, "path")
    if not raw_path:
        raise ApiError(400, "Missing path query parameter")
    if not _is_absolute_path(raw_path):
        raise ApiError(400, "Path must be absolute")

    depth_raw = security.raw_query_param(request, "maxDepth")
    max_depth = _DEFAULT_TREE_DEPTH
    if depth_raw and depth_raw.isdigit():
        max_depth = max(1, min(int(depth_raw), _MAX_TREE_DEPTH))

    nodes = await _list_tree(raw_path, max_depth)
    return JSONResponse({"ok": True, "nodes": nodes})


def _validate_directory(raw_path: str) -> tuple[Path, Path]:
    """Resolve + validate ``raw_path``; returns (resolved, raw-spelled) root.

    Validation needs the resolved form, but the tree walk uses the RAW
    user-provided spelling: on macOS a picked root like /tmp resolves to
    /private/tmp, and child paths must stay prefixed with what the frontend
    sent so its relative-path math keeps working.
    """
    try:
        resolved = Path(raw_path).resolve(strict=True)
    except (OSError, RuntimeError) as err:
        raise ApiError(404, f"Path not found: {err}") from err
    if not resolved.is_dir():
        raise ApiError(400, f"Path is not a directory: {raw_path}")
    _assert_import_root(resolved)
    return resolved, Path(raw_path)


async def _list_tree(raw_path: str, max_depth: int) -> list[dict[str, Any]]:
    import asyncio

    def walk() -> list[dict[str, Any]]:
        _resolved, raw_root = _validate_directory(raw_path)
        counter = [0]
        return _build_tree(raw_root, 0, max_depth, counter)

    return await asyncio.to_thread(walk)


# ── batch copy into raw/sources ──────────────────────────────────────────


def _sanitize_folder_name(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise ApiError(400, "folderName is required")
    if "/" in name or "\\" in name or name in (".", ".."):
        raise ApiError(400, f"Invalid folderName: {raw}")
    if len(name) > 200:
        raise ApiError(400, "folderName is too long")
    return name


def _sanitize_relative(raw: str) -> str:
    rel = raw.strip()
    if not rel:
        raise ApiError(400, "Empty file path in import request")
    if "\\" in rel or rel.startswith("/") or PurePosixPath(rel).is_absolute():
        raise ApiError(400, f"Invalid relative path: {raw}")
    parts = [part for part in rel.split("/")]
    if any(part in ("", ".", "..") for part in parts):
        raise ApiError(400, f"Invalid relative path: {raw}")
    # Windows drive prefixes ("C:/...") are caught by the "/" check plus the
    # absolute test; guard the colon form explicitly for clarity.
    if len(rel) >= 2 and rel[1] == ":":
        raise ApiError(400, f"Invalid relative path: {raw}")
    return "/".join(parts)


async def _read_body(request: Request) -> dict:
    import json

    raw = await request.body()
    if not raw:
        raise ApiError(400, "Request body is required")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(400, f"Invalid JSON: {err}") from err
    if not isinstance(parsed, dict):
        raise ApiError(400, "JSON body must be an object")
    return parsed


def _validate_import_roots(
    source_raw: str,
    project_path_raw: str,
) -> tuple[Path, Path]:
    """Resolve both roots and enforce the mutual-exclusion guard."""
    try:
        source_root = Path(source_raw).resolve(strict=True)
    except (OSError, RuntimeError) as err:
        raise ApiError(404, f"Source folder not found: {err}") from err
    if not source_root.is_dir():
        raise ApiError(400, f"sourceFolder is not a directory: {source_raw}")
    _assert_import_root(source_root)

    project_root = Path(project_path_raw).resolve()
    if (
        source_root == project_root
        or source_root.is_relative_to(project_root)
        or project_root.is_relative_to(source_root)
    ):
        raise ApiError(
            400,
            "Cannot import the project folder or a folder inside the current project",
        )
    return source_root, project_root


@router.post(f"{API_PREFIX}/projects/{{project_id}}/sources/import-folder")
async def import_folder(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await _read_body(request)

    source_raw = body.get("sourceFolder")
    if not isinstance(source_raw, str) or not source_raw.strip():
        raise ApiError(400, "sourceFolder is required")
    if not _is_absolute_path(source_raw):
        raise ApiError(400, "sourceFolder must be an absolute path")

    source_root, project_root = await _resolve_import_roots(
        source_raw, str(project["path"])
    )

    folder_name_raw = body.get("folderName")
    if folder_name_raw is None:
        folder_name_raw = source_root.name or "imported"
    if not isinstance(folder_name_raw, str):
        raise ApiError(400, "folderName must be a string")
    folder_name = _sanitize_folder_name(folder_name_raw)

    files = body.get("files")
    if not isinstance(files, list) or not files:
        raise ApiError(400, "files must be a non-empty array of relative paths")
    if len(files) > _MAX_IMPORT_FILES:
        raise ApiError(413, f"Too many files in one import request (max {_MAX_IMPORT_FILES})")
    relatives: list[str] = []
    for item in files:
        if not isinstance(item, str):
            raise ApiError(400, "files must contain strings only")
        relatives.append(_sanitize_relative(item))

    dest_root = project_root / "raw" / "sources" / folder_name

    imported, skipped = await _copy_files(source_root, dest_root, relatives)
    return JSONResponse(
        {
            "ok": True,
            "projectId": project["id"],
            "destDir": str(dest_root).replace("\\", "/"),
            "imported": imported,
            "skipped": skipped,
        }
    )


async def _resolve_import_roots(source_raw: str, project_path_raw: str) -> tuple[Path, Path]:
    import asyncio

    return await asyncio.to_thread(_validate_import_roots, source_raw, project_path_raw)


async def _copy_files(
    source_root: Path,
    dest_root: Path,
    relatives: list[str],
) -> tuple[list[str], list[dict[str, str]]]:
    """Copy each requested file via the public ``fs.copy_file`` command.

    That reuses the command layer's parent-mkdir + app-write bookkeeping and
    keeps the error text identical to the ``/fs/copy`` bridge. Per-file
    failures are collected instead of aborting the batch.
    """
    imported: list[str] = []
    skipped: list[dict[str, str]] = []
    for rel in relatives:
        source = source_root.joinpath(*rel.split("/"))
        destination = dest_root.joinpath(*rel.split("/"))
        try:
            # resolve(strict=True) confirms the file still exists and stays
            # inside the validated source root (the sanitized relative cannot
            # escape, but this also normalises case before the copy).
            resolved_source = source.resolve(strict=True)
            if not resolved_source.is_relative_to(source_root):
                raise RuntimeError("path escapes the source folder")
            await fs_cmd.copy_file(str(resolved_source), str(destination))
            imported.append(str(destination).replace("\\", "/"))
        except Exception as err:  # noqa: BLE001 - per-file failures are reported
            skipped.append({"name": rel, "reason": "copy-failed", "detail": str(err)})
    return imported, skipped
