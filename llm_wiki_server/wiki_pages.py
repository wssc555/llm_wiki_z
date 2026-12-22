"""Wiki page writes — the HTTP-reachable subset of ``agent/tools.rs``.

Only ``wiki.write_page``'s verified-write path survives into the WebUI service
(``POST /api/v1/projects/{id}/pages/write``). The rules are security-relevant
and copied verbatim from Rust:

* path must be project-relative, under ``wiki/``, end in ``.md``, contain no
  hidden segment, no ``..`` and no Windows-reserved segment;
* create-only unless ``allowOverwrite`` is set — prompt injection in retrieved
  context must not be able to truncate an existing page;
* symlinks are refused, parents are created inside the project only;
* content is written atomically (temp file + ``os.replace``) and read back; a
  mismatch restores the previous bytes.

Not ported here: ``file_history`` version snapshots and the in-memory rollback
snapshot cache (desktop-only Undo). They are noted as gaps in the migration log
so the diff review can pick them up when ``file_history.rs`` is ported.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from . import ingest_leases

MAX_WRITE_PAGE_BYTES = 2 * 1024 * 1024

_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_INVALID_CHARS = set('<>:"|?*')


def _validate_portable_segment(segment: str) -> None:
    if not segment:
        raise ValueError("wiki.write_page cannot contain empty path segments")
    if any(ch in _INVALID_CHARS or ord(ch) < 0x20 for ch in segment):
        raise ValueError(f"wiki.write_page path contains invalid characters: {segment!r}")
    if segment.endswith((" ", ".")):
        raise ValueError("wiki.write_page path segments cannot end with a space or dot")
    stem = segment.split(".", 1)[0].casefold()
    if stem in _RESERVED_NAMES:
        raise ValueError(f"wiki.write_page path uses a reserved name: {segment!r}")


def normalize_rel_path(path: str) -> str:
    """Backslashes to slashes, collapse ``./``, strip leading slashes."""
    parts: list[str] = []
    for raw in path.replace("\\", "/").split("/"):
        if raw in ("", "."):
            continue
        parts.append(raw)
    return "/".join(parts)


def normalize_wiki_write_path(path: str) -> str:
    trimmed = path.strip()
    if trimmed.startswith(("/", "\\")):
        raise ValueError("wiki.write_page path must stay inside the project")
    rel = normalize_rel_path(trimmed)
    lower = rel.casefold()
    if not lower.startswith("wiki/") or not lower.endswith(".md"):
        raise ValueError("wiki.write_page path must be a Markdown file under wiki/")
    if any(segment.startswith(".") for segment in lower.split("/")):
        raise ValueError("wiki.write_page cannot write hidden paths")
    if ".." in Path(rel).parts:
        raise ValueError("wiki.write_page path must stay inside the project")
    for segment in rel.split("/"):
        _validate_portable_segment(segment)
    return rel


def _safe_project_join(project_path: Path, rel: str) -> Path:
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise ValueError("path must be project-relative")
    joined = project_path / rel
    if joined.exists():
        root = project_path.resolve()
        resolved = joined.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("path escapes project directory")
    return joined


def _ensure_ancestor_bound(project_path: Path, target: Path) -> None:
    """Refuse to create directories through a symlink that leaves the project."""
    root = project_path.resolve()
    cursor = target
    while not cursor.exists():
        parent = cursor.parent
        if parent == cursor:
            raise ValueError("path must have an existing project ancestor")
        cursor = parent
    if not cursor.resolve().is_relative_to(root):
        raise ValueError("path escapes project directory")


def _atomic_replace(path: Path, payload: bytes) -> None:
    handle, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


@ingest_leases.project_mutation
def write_wiki_page_verified(
    project_path: str,
    rel_path: str,
    content: str,
    allow_overwrite: bool,
) -> dict[str, object]:
    """Write a wiki page and prove the bytes landed; mirrors Rust semantics."""
    payload = content.encode("utf-8")
    if len(payload) > MAX_WRITE_PAGE_BYTES:
        raise ValueError("wiki.write_page content is too large")
    rel = normalize_wiki_write_path(rel_path)
    root = Path(project_path)
    path = _safe_project_join(root, rel)

    parent = path.parent
    _ensure_ancestor_bound(root, parent)
    parent.mkdir(parents=True, exist_ok=True)
    if not parent.resolve().is_relative_to(root.resolve()):
        raise ValueError("path escapes project directory")

    if path.exists() and not allow_overwrite:
        raise FileExistsError(
            "wiki.write_page refuses to overwrite an existing page without allowOverwrite=true"
        )
    if path.is_symlink():
        raise ValueError("wiki.write_page refuses to overwrite a symlink")

    existed_before = path.is_file()
    previous = path.read_bytes() if existed_before else None

    _record_history(path, "baseline", "before.wiki.write_page")
    _atomic_replace(path, payload)
    persisted = path.read_bytes()
    if persisted != payload:
        if previous is None:
            try:
                path.unlink()
            except OSError as err:
                raise RuntimeError(
                    "Persisted wiki page did not match the requested content, "
                    f"and rollback failed: {err}"
                ) from err
            raise RuntimeError(
                "Persisted wiki page did not match the requested content; "
                "the previous state was restored"
            )
        _atomic_replace(path, previous)
        raise RuntimeError(
            "Persisted wiki page did not match the requested content; "
            "the previous state was restored"
        )

    return {
        "path": rel,
        "bytes": len(payload),
        "allowOverwrite": allow_overwrite,
        "verified": True,
        "existedBefore": existed_before,
    }


def _record_history(path: Path, author: str, tool: str) -> None:
    """Best-effort version snapshot; a history failure never fails the write."""
    try:
        from .commands import file_history

        file_history.record_file_version(path, author, tool)
    except Exception:  # noqa: BLE001 - history is advisory
        import logging

        logging.getLogger(__name__).debug("file history unavailable for %s", path, exc_info=True)


def extract_markdown_title(content: str) -> str | None:
    """First ATX heading, used as the reference title (Rust helper)."""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            if title:
                return title
    return None
