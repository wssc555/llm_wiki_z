"""File version history — Python port of ``src-tauri/src/commands/file_history.rs``.

Source: ``src-tauri/src/commands/file_history.rs`` (880 lines including Rust unit
tests). Ported surface: the six ``#[tauri::command]`` entry points plus the two
``pub fn`` helpers, ``record_file_version`` and ``latest_file_version``.

Aligned with Rust
-----------------
* Store layout: ``<root>/.llm-wiki/history/<key>.json`` where ``key`` is the
  16-lowercase-hex-digit FNV-1a 64 of the UTF-8 bytes of the project-relative
  path (backslash separators on Windows). One JSON array per source file,
  oldest version first. Settings live in ``<root>/.llm-wiki/history-settings.json``.
* Entry shape exactly as serde emits it: ``id`` (uuid4), ``path`` (absolute,
  backslashes rewritten to ``/``), ``timestamp`` (epoch **milliseconds**),
  ``author``, ``tool``, ``content``.
* Constants: 512 KiB per snapshot, 10 versions per file by default, hard clamp
  at 30, 128 MiB / 2048 files for the whole store.
* ``record_file_version`` is a silent no-op when no ``.llm-wiki`` ancestor
  exists, when the target sits inside ``.llm-wiki``, when history is disabled,
  when the per-file limit is 0, when the target is missing / not a regular file /
  larger than 512 KiB / not valid UTF-8, or when the checked store path is a
  symlink. A snapshot is appended only when it differs from the newest stored
  entry — no dedupe window, no "same label overwrites" rule, append-only.
* Retention: keep the newest ``maxVersionsPerFile`` entries (drain from the
  front); the whole store is then pruned oldest-first, never deleting the store
  that was just written.
* ``list_file_history`` returns newest-first and maps a missing or corrupt store
  to ``[]``; ``restore_file_history`` is strict about a missing store.
* ``restore_file_history`` backs up the current content first (author
  ``human``, tool ``before.history.restore``) unless it already equals the
  newest entry, refuses when the current file exceeds 512 KiB, then writes the
  selected snapshot.
* Path safety: ``resolve(strict=True)`` + whole-component prefix checks,
  ``.llm-wiki`` must be a real directory, ``history`` must not be a symlink and
  must canonicalise inside the metadata directory, and the settings / store
  files are rejected when they are symlinks or not regular files.
* Settings: camelCase pretty-printed JSON, container-level defaults, clamp to 30,
  ``enabled && max == 0`` rewrites to 10, and the ``had_settings`` /
  ``max < previous`` rule that triggers ``prune_entries_per_file``.

Known gaps / deliberate divergences
-----------------------------------
* ``spawn_blocking`` join errors ("... blocking task join error") and mutex
  poisoning have no Python analogue; a module-level ``threading.Lock`` is used
  and blocking work runs in ``asyncio.to_thread``.
* Errors surface as ``RuntimeError`` carrying the Rust message instead of
  ``Err(String)``. JSON parse failures inside ``restore_file_history`` print the
  ``json`` module message, not serde's ("expected value at line ...").
* ``to_string_lossy`` is emulated via ``os.fsencode`` + decode with
  ``errors="replace"``; a filename that is not representable as UTF-8 hashes the
  same way only if the filesystem round-trips the identical bytes.
* Rust hashes the verbatim relative string, so ``a//b.md`` keeps its doubled
  separator; the port rebuilds the relative path from ``Path.parts`` and would
  hash it like ``a/b.md``. Every real caller passes canonical paths.
* The protected-path check in the store pruner uses string equality, which is
  case-sensitive like Rust's ``Path`` comparison, but does not normalise ``.``
  or duplicated separators the way ``Path`` component comparison does.
* Relative ``path`` arguments can walk up to a relative root: Rust yields ``""``
  where the port yields ``"."`` — both address the same directory.
* ``record_file_version`` / ``latest_file_version`` stay synchronous (they are
  plain ``pub fn`` helpers in Rust and are called from blocking code); the six
  commands are ``async`` wrappers over ``asyncio.to_thread``.
* Deliberate non-behavioural addition: swallowed failures are logged at DEBUG
  level, which changes nothing on the wire.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .. import ingest_leases

__all__ = [
    "DEFAULT_ENTRIES_PER_FILE",
    "MAX_ENTRIES_PER_FILE",
    "MAX_HISTORY_CONTENT_BYTES",
    "MAX_HISTORY_STORE_BYTES",
    "MAX_HISTORY_STORE_FILES",
    "clear_file_history",
    "get_file_history_settings",
    "get_file_history_stats",
    "latest_file_version",
    "list_file_history",
    "record_file_version",
    "restore_file_history",
    "set_file_history_settings",
]

_log = logging.getLogger(__name__)

MAX_HISTORY_CONTENT_BYTES: int = 512 * 1024
DEFAULT_ENTRIES_PER_FILE: int = 10
MAX_ENTRIES_PER_FILE: int = 30
MAX_HISTORY_STORE_BYTES: int = 128 * 1024 * 1024
MAX_HISTORY_STORE_FILES: int = 2_048

_I64_MIN = -(2**63)
_I64_MAX = 2**63 - 1
_FNV_OFFSET_BASIS = 0xCBF29CE484222325
_FNV_PRIME = 0x100000001B3
_U64_MASK = 0xFFFFFFFFFFFFFFFF

_HISTORY_LOCK = threading.Lock()

_Entry = dict[str, Any]
_Settings = dict[str, Any]


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _starts_with(path: Path, base: Path) -> bool:
    """Rust ``Path::starts_with``: whole components, case-sensitive."""
    path_parts = path.parts
    base_parts = base.parts
    if len(path_parts) < len(base_parts):
        return False
    return all(left == right for left, right in zip(path_parts, base_parts, strict=False))


def _utf8_bytes_lossy(value: str) -> bytes:
    """``to_string_lossy().as_bytes()``: undecodable bytes become U+FFFD."""
    try:
        raw = os.fsencode(value)
    except (UnicodeError, ValueError):
        raw = value.encode("utf-8", "surrogateescape")
    return raw.decode("utf-8", "replace").encode("utf-8")


def _fnv1a64(data: bytes) -> str:
    value = _FNV_OFFSET_BASIS
    for byte in data:
        value ^= byte
        value = (value * _FNV_PRIME) & _U64_MASK
    return f"{value:016x}"


def _relative_for_hash(root: Path, path: Path) -> str:
    """Rust ``path.strip_prefix(root).unwrap_or(path).to_string_lossy()``."""
    path_parts = path.parts
    root_parts = root.parts
    if len(path_parts) >= len(root_parts) and _starts_with(path, root):
        remainder = path_parts[len(root_parts) :]
        return str(Path(*remainder)) if remainder else ""
    return str(path)


def _history_settings_path(root: Path) -> Path:
    return root / ".llm-wiki" / "history-settings.json"


def _history_dir(root: Path) -> Path:
    return root / ".llm-wiki" / "history"


def _history_path(root: Path, path: Path) -> Path:
    relative = _relative_for_hash(root, path)
    key = _fnv1a64(_utf8_bytes_lossy(relative))
    return _history_dir(root) / f"{key}.json"


def _same_path(left: Path, right: Path) -> bool:
    """Rust ``Path`` equality, restricted to the case-sensitive string form."""
    return str(left) == str(right)


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _lstat_required(path: Path) -> os.stat_result:
    """Rust ``fs::symlink_metadata`` with the ``io::Error`` text as the message."""
    try:
        return path.lstat()
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc


def _validate_optional_regular_file(path: Path, label: str) -> None:
    """Rust ``validate_optional_regular_file`` — missing is fine, symlinks are not."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"{label} must be a regular file, not a symlink")


def _project_root_for(path: Path) -> Path | None:
    """Nearest ancestor holding a real ``.llm-wiki`` directory."""
    cursor = path.parent
    while True:
        metadata = _lstat_or_none(cursor / ".llm-wiki")
        if metadata is not None and stat.S_ISDIR(metadata.st_mode):
            return cursor
        parent = cursor.parent
        if parent == cursor:
            return None
        cursor = parent


def _checked_history_dir(root: Path, create: bool) -> Path:
    """Rust ``checked_history_dir`` — canonical ``.llm-wiki/history``, symlink-free."""
    try:
        canonical_root = root.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc

    metadata_dir = canonical_root / ".llm-wiki"
    metadata = _lstat_required(metadata_dir)
    if not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeError("History metadata directory must be a real project directory")

    directory = metadata_dir / "history"
    if create:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
    elif not directory.exists():
        return directory

    directory_metadata = _lstat_required(directory)
    if not stat.S_ISDIR(directory_metadata.st_mode):
        raise RuntimeError("History directory must not be a symlink")

    try:
        canonical_dir = directory.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    if not _starts_with(canonical_dir, metadata_dir):
        raise RuntimeError("History directory must stay inside the project")
    return canonical_dir


def _checked_history_file(root: Path, path: Path) -> Path:
    store_path = _history_path(root, path)
    _validate_optional_regular_file(store_path, "History file")
    return store_path


def _checked_project_root(project_path: str) -> Path:
    try:
        root = Path(project_path).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    metadata = _lstat_required(root / ".llm-wiki")
    if not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeError("History project must contain .llm-wiki")
    return root


def _checked_file(project_path: str, file_path: str) -> tuple[Path, Path]:
    try:
        root = Path(project_path).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        file = Path(file_path).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    if not _starts_with(file, root) or _starts_with(file, root / ".llm-wiki"):
        raise RuntimeError("History path must stay inside the project")
    return root, file


# ---------------------------------------------------------------------------
# Store enumeration / pruning
# ---------------------------------------------------------------------------


def _history_files_oldest_first(root: Path) -> list[tuple[Path, int, int]]:
    """Regular ``*.json`` files in the store, sorted by mtime (stable)."""
    try:
        with os.scandir(_history_dir(root)) as scanner:
            entries = list(scanner)
    except OSError:
        return []

    files: list[tuple[Path, int, int]] = []
    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            metadata = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(metadata.st_mode):
            continue
        path = Path(entry.path)
        if path.suffix != ".json":
            continue
        files.append((path, metadata.st_size, metadata.st_mtime_ns))
    files.sort(key=lambda item: item[2])
    return files


def _prune_history_store(root: Path, protected_path: Path) -> None:
    files = _history_files_oldest_first(root)
    total_bytes = sum(size for _, size, _ in files)
    total_files = len(files)
    for path, size, _ in files:
        if total_bytes <= MAX_HISTORY_STORE_BYTES and total_files <= MAX_HISTORY_STORE_FILES:
            break
        if _same_path(path, protected_path):
            continue
        try:
            path.unlink()
        except OSError as exc:
            _log.debug("history store prune skipped for %s: %s", path, exc)
            continue
        total_bytes = max(0, total_bytes - size)
        total_files = max(0, total_files - 1)


def _prune_entries_per_file(root: Path, max_versions: int) -> None:
    directory = _checked_history_dir(root, create=False)
    if not directory.exists():
        return
    if max_versions == 0:
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        return
    for path, _, _ in _history_files_oldest_first(root):
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        entries = _parse_entries(raw)
        if entries is None:
            continue
        if len(entries) > max_versions:
            entries = entries[len(entries) - max_versions :]
            try:
                path.write_bytes(_dump_entries(entries))
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Entry / settings (de)serialisation
# ---------------------------------------------------------------------------


def _entries_from_json(data: object) -> list[_Entry] | None:
    """Typed decode of ``Vec<FileHistoryEntry>``; ``None`` on any mismatch."""
    if not isinstance(data, list):
        return None
    entries: list[_Entry] = []
    for item in data:
        if not isinstance(item, dict):
            return None
        strings: dict[str, str] = {}
        for key in ("id", "path", "author", "tool", "content"):
            value = item.get(key)
            if not isinstance(value, str):
                return None
            strings[key] = value
        timestamp = item.get("timestamp")
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            return None
        if not _I64_MIN <= timestamp <= _I64_MAX:
            return None
        entries.append(
            {
                "id": strings["id"],
                "path": strings["path"],
                "timestamp": timestamp,
                "author": strings["author"],
                "tool": strings["tool"],
                "content": strings["content"],
            }
        )
    return entries


def _parse_entries(raw: str) -> list[_Entry] | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return _entries_from_json(data)


def _dump_entries(entries: list[_Entry]) -> bytes:
    """``serde_json::to_string`` equivalent: compact, raw UTF-8, struct order."""
    return json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _default_settings() -> _Settings:
    return {"enabled": False, "maxVersionsPerFile": DEFAULT_ENTRIES_PER_FILE}


def _settings_from_json(data: object) -> _Settings | None:
    """Typed decode of ``FileHistorySettings`` (container-level ``default``)."""
    if not isinstance(data, dict):
        return None
    settings = _default_settings()
    if "enabled" in data:
        enabled = data["enabled"]
        if not isinstance(enabled, bool):
            return None
        settings["enabled"] = enabled
    if "maxVersionsPerFile" in data:
        max_versions = data["maxVersionsPerFile"]
        if isinstance(max_versions, bool) or not isinstance(max_versions, int):
            return None
        if max_versions < 0:
            return None
        settings["maxVersionsPerFile"] = max_versions
    return settings


def _parse_settings(raw: str) -> _Settings | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return _settings_from_json(data)


def _normalize_settings(settings: _Settings) -> _Settings:
    return {
        "enabled": settings["enabled"],
        "maxVersionsPerFile": min(settings["maxVersionsPerFile"], MAX_ENTRIES_PER_FILE),
    }


def _read_history_settings(root: Path) -> _Settings:
    path = _history_settings_path(root)
    try:
        _validate_optional_regular_file(path, "History settings")
    except RuntimeError as exc:
        _log.debug("history settings rejected for %s: %s", path, exc)
        return _default_settings()
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _default_settings()
    parsed = _parse_settings(raw)
    if parsed is None:
        return _default_settings()
    return _normalize_settings(parsed)


def _write_settings_file(path: Path, settings: _Settings) -> None:
    payload = json.dumps(settings, indent=2, ensure_ascii=False)
    try:
        path.write_bytes(payload.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc


# ---------------------------------------------------------------------------
# record_file_version / latest_file_version
# ---------------------------------------------------------------------------


def _record_file_version_locked(path: Path, root: Path, author: str, tool: str) -> None:
    settings = _read_history_settings(root)
    if not settings["enabled"] or settings["maxVersionsPerFile"] == 0:
        return

    try:
        metadata = path.stat()
    except OSError as exc:
        _log.debug("history snapshot skipped for %s: %s", path, exc)
        return
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_HISTORY_CONTENT_BYTES:
        return
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _log.debug("history snapshot skipped for %s: %s", path, exc)
        return

    directory = _checked_history_dir(root, create=True)
    checked_store_path = _checked_history_file(root, path)
    store_path = directory / checked_store_path.name

    entries: list[_Entry] = []
    try:
        raw = store_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raw = ""
    if raw:
        entries = _parse_entries(raw) or []

    if entries and entries[-1]["content"] == content:
        return

    entries.append(
        {
            "id": str(uuid.uuid4()),
            "path": str(path).replace("\\", "/"),
            "timestamp": time.time_ns() // 1_000_000,
            "author": author,
            "tool": tool,
            "content": content,
        }
    )
    limit = settings["maxVersionsPerFile"]
    if len(entries) > limit:
        entries = entries[len(entries) - limit :]

    store_path.write_bytes(_dump_entries(entries))
    _prune_history_store(root, store_path)


def record_file_version(path: str | Path, author: str, tool: str) -> None:
    """Append a snapshot of ``path`` when history is enabled (silent no-op otherwise)."""
    target = Path(path)
    root = _project_root_for(target)
    if root is None:
        return
    if _starts_with(target, root / ".llm-wiki"):
        return
    with _HISTORY_LOCK:
        try:
            _record_file_version_locked(target, root, author, tool)
        except RuntimeError as exc:
            _log.debug("history snapshot skipped for %s: %s", target, exc)


def latest_file_version(path: str | Path) -> tuple[int, str, str] | None:
    """``(timestamp, author, tool)`` of the newest snapshot, never its content."""
    target = Path(path)
    root = _project_root_for(target)
    if root is None:
        return None
    with _HISTORY_LOCK:
        try:
            _checked_history_dir(root, create=False)
            store_path = _checked_history_file(root, target)
        except RuntimeError as exc:
            _log.debug("latest version lookup skipped for %s: %s", target, exc)
            return None
        try:
            raw = store_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        entries = _parse_entries(raw)
        if not entries:
            return None
        newest = entries[-1]
        return (newest["timestamp"], newest["author"], newest["tool"])


# ---------------------------------------------------------------------------
# Settings commands
# ---------------------------------------------------------------------------


def _get_file_history_settings_sync(project_path: str) -> _Settings:
    root = _checked_project_root(project_path)
    return _read_history_settings(root)


async def get_file_history_settings(project_path: str) -> _Settings:
    """Current settings, defaults (``enabled: false``, 10 versions) when unset."""
    return await asyncio.to_thread(_get_file_history_settings_sync, project_path)


def _coerce_settings(settings: _Settings | None) -> _Settings:
    if settings is None:
        return _default_settings()
    if not isinstance(settings, dict):
        raise RuntimeError("File history settings must be an object")
    parsed = _settings_from_json(settings)
    if parsed is None:
        raise RuntimeError("Invalid file history settings")
    return parsed


def _set_file_history_settings_sync(project_path: str, settings: _Settings) -> _Settings:
    root = _checked_project_root(project_path)
    normalized = _normalize_settings(_coerce_settings(settings))
    if normalized["enabled"] and normalized["maxVersionsPerFile"] == 0:
        normalized["maxVersionsPerFile"] = DEFAULT_ENTRIES_PER_FILE

    with _HISTORY_LOCK:
        previous = _read_history_settings(root)
        settings_path = _history_settings_path(root)
        had_settings = False
        try:
            _validate_optional_regular_file(settings_path, "History settings")
        except RuntimeError:
            had_settings = False
        else:
            try:
                raw = settings_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                had_settings = False
            else:
                had_settings = _parse_settings(raw) is not None

        _validate_optional_regular_file(settings_path, "History settings")
        _write_settings_file(settings_path, normalized)

        if (
            not had_settings
            or normalized["maxVersionsPerFile"] < previous["maxVersionsPerFile"]
        ):
            _prune_entries_per_file(root, normalized["maxVersionsPerFile"])
        return normalized


async def set_file_history_settings(
    project_path: str,
    settings: _Settings,
) -> _Settings:
    """Persist settings (clamped to 30) and prune when the limit shrinks."""
    return await asyncio.to_thread(_set_file_history_settings_sync, project_path, settings)


# ---------------------------------------------------------------------------
# History commands
# ---------------------------------------------------------------------------


def _list_file_history_sync(project_path: str, file_path: str) -> list[_Entry]:
    root, file = _checked_file(project_path, file_path)
    with _HISTORY_LOCK:
        _checked_history_dir(root, create=False)
        store_path = _checked_history_file(root, file)
        try:
            raw = store_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw = "[]"
        entries = _parse_entries(raw) or []
        entries.reverse()
        return entries


async def list_file_history(project_path: str, file_path: str) -> list[_Entry]:
    """Every stored snapshot of ``file_path``, newest first."""
    return await asyncio.to_thread(_list_file_history_sync, project_path, file_path)


@ingest_leases.project_mutation
def _restore_file_history_sync(project_path: str, file_path: str, entry_id: str) -> str:
    root, file = _checked_file(project_path, file_path)
    with _HISTORY_LOCK:
        _checked_history_dir(root, create=False)
        store_path = _checked_history_file(root, file)
        try:
            raw = store_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        entries = _entries_from_json(data)
        if entries is None:
            raise RuntimeError("History store must contain a list of version entries")

        entry = next((item for item in entries if item["id"] == entry_id), None)
        if entry is None:
            raise RuntimeError("History entry not found")

        try:
            current = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(str(exc)) from exc

        if len(current.encode("utf-8")) > MAX_HISTORY_CONTENT_BYTES:
            raise RuntimeError(
                "Current file is too large to back up safely before restore "
                f"(maximum {MAX_HISTORY_CONTENT_BYTES} bytes)"
            )

        if current != entry["content"] and not (
            entries and entries[-1]["content"] == current
        ):
            entries.append(
                {
                    "id": str(uuid.uuid4()),
                    "path": str(file).replace("\\", "/"),
                    "timestamp": time.time_ns() // 1_000_000,
                    "author": "human",
                    "tool": "before.history.restore",
                    "content": current,
                }
            )
            retention = max(_read_history_settings(root)["maxVersionsPerFile"], 1)
            if len(entries) > retention:
                entries = entries[len(entries) - retention :]
            try:
                store_path.write_bytes(_dump_entries(entries))
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc
            _prune_history_store(root, store_path)

        try:
            file.write_bytes(entry["content"].encode("utf-8"))
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        return entry["content"]


async def restore_file_history(project_path: str, file_path: str, entry_id: str) -> str:
    """Back up the current content, then write the selected snapshot back."""
    return await asyncio.to_thread(
        _restore_file_history_sync, project_path, file_path, entry_id
    )


def _get_file_history_stats_sync(project_path: str) -> dict[str, int]:
    root = _checked_project_root(project_path)
    with _HISTORY_LOCK:
        _checked_history_dir(root, create=False)
        files = _history_files_oldest_first(root)
        entries = 0
        for path, _, _ in files:
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            entries += len(_parse_entries(raw) or [])
        return {
            "bytes": sum(size for _, size, _ in files),
            "files": len(files),
            "entries": entries,
        }


async def get_file_history_stats(project_path: str) -> dict[str, int]:
    """``{"bytes": ..., "files": ..., "entries": ...}`` for the whole store."""
    return await asyncio.to_thread(_get_file_history_stats_sync, project_path)


def _clear_file_history_sync(project_path: str) -> None:
    root = _checked_project_root(project_path)
    with _HISTORY_LOCK:
        directory = _checked_history_dir(root, create=False)
        if directory.exists():
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                raise RuntimeError(str(exc)) from exc


async def clear_file_history(project_path: str) -> None:
    """Delete ``.llm-wiki/history``; project files are untouched."""
    await asyncio.to_thread(_clear_file_history_sync, project_path)
