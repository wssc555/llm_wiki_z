"""Project registry — Python port of ``api_server.rs::load_projects``.

The registry is *derived*, never owned: the WebUI persists
``projectRegistry`` / ``recentProjects`` in ``app-state.json``, the clip bridge
reports the projects it has seen, and whichever project was opened last is
"current". Merging happens on every request (5 s state cache aside) because the
browser is free to edit that file at any time.

Ordering matters: the Rust side used a ``BTreeMap`` keyed by normalised path, so
responses come back sorted by path. The UI renders the list as-is.
"""

from __future__ import annotations

import threading
from typing import Any

from .commands.project import default_project_id, path_norm, paths_match

_lock = threading.Lock()
_current_project: str = ""
_clip_projects: dict[str, str] = {}


def set_current_project(path: str) -> None:
    global _current_project
    with _lock:
        _current_project = path_norm(path)


def current_project_path() -> str:
    with _lock:
        return _current_project


def register_clip_project(name: str, path: str) -> None:
    """Record a project the clip bridge has served (mirrors ``ALL_PROJECTS``)."""
    with _lock:
        _clip_projects[path_norm(path)] = name


def all_clip_projects() -> list[tuple[str, str]]:
    with _lock:
        return [(name, path) for path, name in _clip_projects.items()]


def project_name_from_path(path: str) -> str:
    name = path_norm(path).rsplit("/", 1)[-1]
    return name or "Project"


def _entry(project_id: str, name: str, path: str, current: str) -> dict[str, Any]:
    return {
        "id": project_id,
        "name": name,
        "path": path,
        "current": paths_match(path, current) if current else False,
    }


def load_projects(settings: Any | None = None) -> list[dict[str, Any]]:
    """Merge every project source into one stable, path-sorted list."""
    from .config import load_app_state

    current = path_norm(current_project_path())
    by_path: dict[str, dict[str, Any]] = {}

    state = load_app_state(settings)
    if isinstance(state, dict):
        registry = state.get("projectRegistry")
        if isinstance(registry, dict):
            for project_id, value in registry.items():
                if not isinstance(value, dict):
                    continue
                raw_path = value.get("path")
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                path = path_norm(raw_path)
                name = value.get("name")
                by_path[path] = _entry(
                    str(project_id),
                    name if isinstance(name, str) and name else project_name_from_path(path),
                    path,
                    current,
                )
        recents = state.get("recentProjects")
        if isinstance(recents, list):
            for value in recents:
                if not isinstance(value, dict):
                    continue
                raw_path = value.get("path")
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                path = path_norm(raw_path)
                if path in by_path:
                    continue
                project_id = default_project_id_from(path) or path
                name = value.get("name")
                by_path[path] = _entry(
                    project_id,
                    name if isinstance(name, str) and name else project_name_from_path(path),
                    path,
                    current,
                )

    for name, path in all_clip_projects():
        by_path.setdefault(
            path_norm(path),
            _entry(
                default_project_id_from(path) or path,
                name or project_name_from_path(path),
                path_norm(path),
                current,
            ),
        )

    if current and current not in by_path:
        by_path[current] = _entry(
            default_project_id_from(current) or current,
            project_name_from_path(current),
            current,
            current,
        )

    return [by_path[key] for key in sorted(by_path)]


def default_project_id_from(path: str) -> str | None:
    from pathlib import Path

    return default_project_id(Path(path))


def resolve_project(settings: Any | None, project_id: str) -> dict[str, Any]:
    """Look up by id, by path, or by the ``current`` alias.

    ``project_id`` arrives already percent-decoded (FastAPI path params and
    callers pass plain paths); a second ``unquote`` would corrupt ids that
    legitimately contain ``%``.
    """
    wanted = project_id
    wants_current = wanted.casefold() == "current"
    for project in load_projects(settings):
        if (
            project["id"] == wanted
            or paths_match(project["path"], wanted)
            or (wants_current and project["current"])
        ):
            return project
    raise LookupError(f"Unknown project: {wanted}")
