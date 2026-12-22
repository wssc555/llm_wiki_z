"""Project maintenance: index rebuild and project archive export/import.

Port of the removed Rust ``commands/project_maintenance.rs`` (commit b509a09),
keeping the same on-disk contract so archives stay interchangeable:

- ``rebuild_wiki_index`` walks ``wiki/**/*.md`` (skipping ``index`` / ``overview``
  / ``log`` stems), groups pages by their frontmatter ``type`` and rewrites
  ``wiki/index.md`` atomically (``.tmp`` + ``os.replace``).
- ``export_project_archive`` zips the whole project directory, skipping
  symlinks, into a caller-provided binary stream.
- ``export_project_to_disk`` writes that zip into an ``export/`` directory
  under a timestamped, collision-free name (never overwrites a prior backup).
- ``import_project_archive`` extracts an uploaded archive into
  ``<destination>/<name>`` after validating it: entry count, expanded size,
  no symlinks, no unsafe paths, and the ``wiki/index.md`` marker that makes
  it an LLM Wiki project at all.
"""

from __future__ import annotations

import contextlib
import io
import os
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024  # expanded content cap (Rust parity)
MAX_ARCHIVE_ENTRIES = 100_000
IMPORT_BODY_BYTES = 512 * 1024 * 1024  # uploaded zip cap (compressed)

_SAFE_NAME_FORBIDDEN = set('/\\<>:"|?*')
_RESERVED_DOT = {"", ".", ".."}

#: Stems excluded from index generation, matching the Rust command.
_INDEX_SKIPPED_STEMS = {"index", "overview", "log"}


@dataclass(slots=True)
class RebuildIndexResult:
    pages: int
    groups: int


def _frontmatter_value(content: str, key: str) -> str | None:
    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return None
    head = normalized[4:].split("\n---", 1)[0]
    for line in head.split("\n"):
        name, sep, value = line.partition(":")
        if not sep or name.strip() != key:
            continue
        cleaned = value.strip().strip('"').strip("'")
        return cleaned or None
    return None


def rebuild_wiki_index(project_path: str) -> RebuildIndexResult:
    """Regenerate ``wiki/index.md`` from page frontmatter (Rust parity)."""
    wiki = Path(project_path) / "wiki"
    if not wiki.is_dir():
        raise FileNotFoundError(f"Wiki directory not found: {wiki}")

    groups: dict[str, list[tuple[str, str]]] = {}
    for root, _dirs, files in os.walk(wiki, followlinks=False):
        for file_name in files:
            path = Path(root) / file_name
            if path.suffix.lower() != ".md" or path.is_symlink():
                continue
            stem = path.stem
            if stem.lower() in _INDEX_SKIPPED_STEMS:
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            kind = _frontmatter_value(content, "type") or "other"
            title = _frontmatter_value(content, "title") or stem
            try:
                target = path.relative_to(wiki).with_suffix("")
            except ValueError:
                continue
            groups.setdefault(kind, []).append(
                (target.as_posix(), title)
            )

    for pages in groups.values():
        pages.sort(key=lambda item: item[1].lower())

    count = sum(len(pages) for pages in groups.values())
    output = ["# Wiki Index\n"]
    for kind in sorted(groups):
        output.append(f"\n## {kind}\n")
        for slug, title in sorted(groups[kind], key=lambda item: item[1].lower()):
            output.append(f"- [[{slug}|{title}]]\n")
        output.append("\n")

    index_path = wiki / "index.md"
    temporary_path = wiki / ".index.md.rebuild.tmp"
    with open(temporary_path, "w", encoding="utf-8", newline="") as handle:
        handle.write("".join(output))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary_path, index_path)
    return RebuildIndexResult(pages=count, groups=len(groups))


def _is_safe_relative(name: str) -> bool:
    """Pure-Posix relative path without traversal or absolute parts (Rust parity)."""
    if not name:
        return False
    pure = PurePosixPath(name)
    if pure.is_absolute():
        return False
    for part in pure.parts:
        if part in ("", ".", "..", "/") or "\\" in part:
            return False
        if ":" in part:  # Windows drive letters smuggled through zip names
            return False
    return True


def export_project_archive(project_path: str, stream: io.BufferedWriter) -> None:
    """Write the project as a zip into ``stream`` (symlinks skipped, Rust parity)."""
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Project directory not found: {root}")

    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for current, dir_names, file_names in os.walk(root, followlinks=False):
            # Do not descend into symlinked directories.
            dir_names[:] = [
                d for d in dir_names if not (Path(current) / d).is_symlink()
            ]
            rel_dir = Path(current).relative_to(root)
            if rel_dir != Path("."):
                archive.writestr(
                    zipfile.ZipInfo(rel_dir.as_posix().rstrip("/") + "/"), b""
                )
            for file_name in file_names:
                file_path = Path(current) / file_name
                if file_path.is_symlink():
                    continue
                rel = file_path.relative_to(root).as_posix()
                archive.write(file_path, arcname=rel)


#: Windows reserved device names are invalid as filename stems even with an
#: extension (``CON.zip``), so a matching stem gets a ``_`` prefix.
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{base}{i}" for base in ("COM", "LPT") for i in range(1, 10)
}


def _safe_export_stem(project_name: str) -> str:
    """Sanitize a project name into a zip filename stem.

    Keeps alphanumerics (including Unicode) plus ``-_ .``, replaces the rest
    with ``_``, prefixes Windows reserved device names, and caps the length
    so the timestamped name stays within path limits.
    """
    safe = "".join(
        ch if ch.isalnum() or ch in "-_ ." else "_" for ch in project_name
    ).strip() or "project"
    if safe.upper() in _WINDOWS_RESERVED:
        safe = f"_{safe}"
    return safe[:100]


def export_project_to_disk(
    project_path: str, export_dir: Path, project_name: str
) -> dict[str, str]:
    """Write the project zip into ``export_dir`` and return its paths.

    The file is named ``<safe name>.<YYYYmmdd-HHMMSS>.llmwiki.zip`` (see
    :func:`_safe_export_stem`). On a same-second collision a ``-2``/``-3``...
    suffix is appended; ``O_EXCL`` exclusive creation guarantees an existing
    backup is never overwritten. A failed write removes the partial file
    after its handle is closed (Windows cannot unlink open files). No
    platform-specific path separators are used — everything goes through
    ``pathlib``.
    """
    directory = Path(export_dir)
    directory.mkdir(parents=True, exist_ok=True)
    safe = _safe_export_stem(project_name)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"{safe}.{stamp}"

    for sequence in range(1, 10_000):
        suffix = "" if sequence == 1 else f"-{sequence}"
        candidate = directory / f"{stem}{suffix}.llmwiki.zip"
        try:
            handle = os.open(
                candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
            )
        except FileExistsError:
            continue
        try:
            # The `with` closes the handle before this except runs — on
            # Windows an open file cannot be unlinked.
            with os.fdopen(handle, "wb") as stream:
                export_project_archive(project_path, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            with contextlib.suppress(OSError):
                candidate.unlink(missing_ok=True)
            raise
        return {
            "filename": candidate.name,
            "path": str(candidate),
            "directory": str(directory),
        }
    raise OSError(f"Could not pick a free export filename in {directory}")


def _validate_archive(archive: zipfile.ZipFile) -> bool:
    """Reject symlinks, unsafe paths, oversized payloads; require the marker.

    Returns ``True`` when ``wiki/index.md`` is present (Rust parity: the
    archive must look like an LLM Wiki project).
    """
    if len(archive.infolist()) > MAX_ARCHIVE_ENTRIES:
        raise ValueError("Project archive contains too many entries")
    expanded = 0
    has_project_index = False
    for entry in archive.infolist():
        mode = (entry.external_attr >> 16) & 0o170000
        if mode == 0o120000:  # S_IFLNK
            raise ValueError(
                f"Archive contains an unsupported symbolic link: {entry.filename}"
            )
        if not _is_safe_relative(entry.filename):
            raise ValueError(f"Unsafe archive path: {entry.filename}")
        if entry.filename == "wiki/index.md" and not entry.is_dir():
            has_project_index = True
        expanded += entry.file_size
        if expanded > MAX_ARCHIVE_BYTES:
            raise ValueError("Project archive exceeds 4 GB expanded limit")
    if not has_project_index:
        raise ValueError(
            "Archive is not an LLM Wiki project (wiki/index.md is missing)"
        )
    return has_project_index


def sanitize_import_name(name: str) -> str:
    cleaned = name.strip()
    if cleaned in _RESERVED_DOT or any(ch in _SAFE_NAME_FORBIDDEN for ch in cleaned):
        raise ValueError(f"Unsafe import name: {name!r}")
    return cleaned


def import_project_archive(
    archive_source: io.BufferedIOBase | io.BytesIO,
    destination: str,
    name: str,
) -> str:
    """Extract a validated archive into ``<destination>/<name>``; returns the path.

    ``destination`` must be an existing directory (the import parent); the
    target directory must not exist or must be empty (Rust parity).
    """
    target = Path(destination) / sanitize_import_name(name)
    if target.exists() and any(target.iterdir()):
        raise FileExistsError(f"Import destination is not empty: {target}")

    with zipfile.ZipFile(archive_source) as archive:
        _validate_archive(archive)
        target.mkdir(parents=True, exist_ok=True)
        for entry in archive.infolist():
            entry_path = PurePosixPath(entry.filename)
            if entry.is_dir() or not entry_path.parts:
                dest_dir = target.joinpath(*entry_path.parts)
                dest_dir.mkdir(parents=True, exist_ok=True)
                continue
            dest_file = target.joinpath(*entry_path.parts)
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as src, open(dest_file, "wb") as out:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
    return str(target)
