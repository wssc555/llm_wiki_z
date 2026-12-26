"""File watching + change queue — Python port of ``src-tauri/src/commands/file_sync.rs``.

The disk format is the contract and is reproduced byte-for-byte:

* ``.llm-wiki/file-snapshot.json`` → ``{"version", "updatedAt", "files"}`` with
  ``files`` sorted by path and each entry ``{"hash", "size", "mtimeMs"}``;
* ``.llm-wiki/file-change-queue.json`` → ``{"version", "tasks"}`` where a task is
  ``{"id", "projectId", "path", "kind", "status", "hashBefore", "hashAfter",
  "size", "mtimeMs", "createdAt", "updatedAt", "retryCount", "error",
  "needsRerun"}``;
* timestamps are epoch **milliseconds**, ``hash`` is lowercase hex MD5 (``null``
  above 32 MiB), both files are written pretty-printed with two-space indent and
  a trailing-newline-free UTF-8 body, exactly like ``serde_json::to_string_pretty``.

An old Rust process and this module can therefore read each other's files without
migration. Writes go through a temp file (``.<name>.<nanos>.tmp``) and an atomic
replace, which is the same intent as Rust's temp-file + rename dance.

Events go out through :class:`llm_wiki_server.events.EventBus` with the same names
and payload shapes as the desktop shell (``{"projectId", "tasks"}``):

* ``file-sync://changed`` — emitted once per processing pass, carrying every task
  that moved to done/failed in that pass (tasks still show ``status: "processing"``
  because the snapshot is taken when the task is picked, mirroring Rust);
* ``file-sync://queue-updated`` — emitted when processing starts, every
  ``QUEUE_EMIT_EVERY`` completed tasks, and once when the queue drains.

Behaviour ported verbatim from Rust: debounce window (700 ms receive timeout with
path-set batching), channel capacity (8 192, overflow falls back to a rescan of the
project root), retry limit (3), app-write suppression window (4 s), ignore rules,
per-project queue lock, upsert/merge semantics, "snapshot first, then queue" write
order, startup/periodic rescan prefixes, and the 10 s (Linux) / 60 s (elsewhere)
self-healing rescan.

Known divergences from Rust (intentional, none touch the on-disk contract):

1. Backend is ``watchdog`` instead of ``notify``. Access-only events are dropped by
   event type (``opened`` / ``closed_no_write``); Linux ``IN_ACCESS``/``IN_OPEN``
   therefore cannot feed the md5 read-loop described in ``is_content_change_event``.
   Coalescing/duplication granularity differs per platform (ReadDirectoryChangesW,
   inotify, FSEvents); the final snapshot/queue state converges because every task
   is re-validated from disk.
2. ``watchdog`` has no per-watch error callback, so :class:`_ResilientObserver`
   routes observer-thread failures (``on_thread_error``) into a root rescan — the
   same recovery Rust performs from ``notify``'s error arm, but coarser.
3. A registry keyed by canonical project path exists here (``_SERVICES`` /
   :func:`get_service`). Rust keeps a single global watcher slot and silently drops
   the previous watcher when another project starts; this module keeps the service
   objects alive and stops the previous observer at the same point Rust does (after
   the new watcher is up), so only one path set is ever watched. A service keeps its
   ``project_path`` after ``stop`` (Rust clears the global slot), which is what lets
   the same object be restarted.
4. :meth:`FileSyncService.status` and :meth:`FileSyncService.enqueue` have no Rust
   command counterpart (``enqueue`` exposes the internal ``enqueue_paths``;
   ``status`` is new).
5. ``stop_project_file_watcher`` takes no project in Rust; here the module-level
   function stops whichever service is active, while a service can also be stopped
   directly.
6. JSON reads tolerate unknown enum spellings and missing optional task keys where
   ``serde`` would reject the whole file. Unknown values are preserved verbatim
   rather than silently rewritten, and the next write keeps them.
7. Rescan/parse failures surface as :class:`RuntimeError` (message kept in English)
   instead of Rust's ``Err(String)``. ``run_guarded`` panic recovery has no Python
   equivalent: the watcher worker catches broad exceptions so the thread survives,
   while public methods let the caller see the error.
8. File iteration skips symlinks like ``WalkDir`` with default settings, but uses
   ``os.scandir`` recursion (descent order differs; results are set-sorted anyway).
9. ``logging`` replaces ``eprintln!``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from typing import Any, Literal

from watchdog.events import (
    EVENT_TYPE_CLOSED_NO_WRITE,
    EVENT_TYPE_CREATED,
    EVENT_TYPE_DELETED,
    EVENT_TYPE_MOVED,
    EVENT_TYPE_OPENED,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from llm_wiki_server.events import (
    EVENT_FILE_SYNC_CHANGED,
    EVENT_FILE_SYNC_QUEUE_UPDATED,
    EventBus,
)

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    """Positive ``LLM_WIKI_*`` integer override; invalid values fall back."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid %s=%r, using default %d", name, raw, default)
        return default
    return value if value > 0 else default


SNAPSHOT_FILE = ".llm-wiki/file-snapshot.json"
QUEUE_FILE = ".llm-wiki/file-change-queue.json"

MAX_HASH_BYTES = 32 * 1024 * 1024
MAX_RETRY_COUNT = 3
APP_WRITE_IGNORE_MS = 4_000
QUEUE_EMIT_EVERY = 25
#: Linux reconciles the whole ``raw/sources`` + ``wiki`` trees every interval
#: because recursive inotify can miss subtree creation. A full walk plus a
#: snapshot parse costs seconds on large projects, so the default is raised
#: from 10 s to 60 s and can be tuned with ``LLM_WIKI_LINUX_RESCAN_INTERVAL_MS``.
LINUX_WATCHER_RESCAN_INTERVAL_MS = _env_int("LLM_WIKI_LINUX_RESCAN_INTERVAL_MS", 60_000)
OTHER_WATCHER_RESCAN_INTERVAL_MS = _env_int("LLM_WIKI_OTHER_RESCAN_INTERVAL_MS", 60_000)

#: Paths buffered between the watchdog thread and the worker thread (Rust: 8 192).
WATCH_CHANNEL_CAPACITY = 8_192
#: Batching window; a pass runs this long after the last observed event (Rust: 700 ms).
WATCH_BATCH_TIMEOUT_S = 0.7
#: Watch roots added on top of the project root when they exist.
SUPPLEMENTAL_WATCH_ROOTS = ("raw/sources", "wiki")
#: Prefixes the startup rescan covers.
STARTUP_RESCAN_PREFIXES = ("raw/sources", "wiki", "purpose.md", "schema.md")

IS_LINUX = sys.platform.startswith("linux")
HASH_CHUNK_SIZE = 64 * 1024

FileChangeKind = Literal["created", "modified", "deleted"]
FileChangeStatus = Literal["pending", "processing", "done", "failed", "superseded"]

CHANGE_CREATED: FileChangeKind = "created"
CHANGE_MODIFIED: FileChangeKind = "modified"
CHANGE_DELETED: FileChangeKind = "deleted"

STATUS_PENDING: FileChangeStatus = "pending"
STATUS_PROCESSING: FileChangeStatus = "processing"
STATUS_DONE: FileChangeStatus = "done"
STATUS_FAILED: FileChangeStatus = "failed"
STATUS_SUPERSEDED: FileChangeStatus = "superseded"

_STOP_SENTINEL = object()

# --------------------------------------------------------------------------- #
# Time / key helpers
# --------------------------------------------------------------------------- #


def now_ms() -> int:
    """Epoch milliseconds, same unit as ``chrono::Utc::now().timestamp_millis()``."""
    return int(time.time() * 1000)


def normalize_key(path: str) -> str:
    """Fold case on Windows only (``cfg!(windows)`` in Rust)."""
    return path.lower() if os.name == "nt" else path


def normalize_path_key(path: Path) -> str:
    return normalize_key(str(path).replace("\\", "/"))


def path_key(path: Path) -> str:
    """Stable registry/lock key: canonical when possible, leaf-independent when not."""
    try:
        return normalize_path_key(path.resolve(strict=True))
    except OSError:
        pass

    existing = path
    suffix: list[str] = []
    while not existing.exists():
        name = existing.name
        if not name:
            return normalize_path_key(path)
        suffix.append(name)
        parent = existing.parent
        if parent == existing:
            return normalize_path_key(path)
        existing = parent

    try:
        canonical = existing.resolve(strict=True)
    except OSError:
        return normalize_path_key(path)
    for part in reversed(suffix):
        canonical = canonical / part
    return normalize_path_key(canonical)


def stable_path_hash(path: str) -> str:
    """First 12 hex chars of MD5(path) — the ``change_<ts>_<hash>`` id suffix."""
    import hashlib

    return hashlib.md5(path.encode("utf-8")).hexdigest()[:12]


def extension_of(name: str) -> str:
    head, sep, tail = name.rpartition(".")
    return tail if sep else ""


def normalize_rel_string(value: str) -> str:
    return value.replace("\\", "/").strip("/")


def normalize_rel_path(path: str | Path) -> str | None:
    """Project-relative POSIX path; ``None`` for absolute/``..`` segments like Rust."""
    text = str(path).replace("\\", "/")
    if text.startswith("/"):
        return None
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or (len(part) >= 2 and part[1] == ":"):
            return None
        parts.append(part)
    return "/".join(parts)


# --------------------------------------------------------------------------- #
# Source watch configuration
# --------------------------------------------------------------------------- #

_DEFAULTS_FILE = (
    Path(__file__).resolve().parents[2] / "src" / "lib" / "source-watch-defaults.json"
)

#: Compile-time equivalent of Rust's ``include_str!``; used when the repo file is
#: unavailable (packaged installs) so the watcher keeps its shipped defaults.
_FALLBACK_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "autoIngest": True,
    "includeExtensions": [
        "md",
        "mdx",
        "txt",
        "org",
        "pdf",
        "doc",
        "docx",
        "docm",
        "ppt",
        "pps",
        "pot",
        "pptx",
        "pptm",
        "ppsx",
        "ppsm",
        "xls",
        "xlsx",
        "xlsm",
        "xlsb",
        "odt",
        "odp",
        "ods",
        "rtf",
        "html",
        "htm",
        "csv",
        "png",
        "jpg",
        "jpeg",
    ],
    "excludeExtensions": [
        "tmp",
        "temp",
        "bak",
        "swp",
        "part",
        "partial",
        "crdownload",
        "exe",
        "dll",
        "so",
        "dylib",
        "bin",
        "iso",
        "dmg",
    ],
    "excludeDirs": [
        ".git",
        ".svn",
        ".hg",
        ".obsidian",
        ".idea",
        ".vscode",
        "node_modules",
        ".cache",
        "__pycache__",
    ],
    "excludeGlobs": ["~$*", ".~lock.*#", "*.draft.*", "draft-*", "*.private.*"],
    "maxFileSizeMb": 100,
}


@dataclass(slots=True)
class SourceWatchConfig:
    """Mirror of Rust's ``SourceWatchConfig`` (camelCase in JSON)."""

    enabled: bool = True
    auto_ingest: bool = True
    include_extensions: list[str] = field(default_factory=list)
    exclude_extensions: list[str] = field(default_factory=list)
    exclude_dirs: list[str] = field(default_factory=list)
    exclude_globs: list[str] = field(default_factory=list)
    max_file_size_mb: int = 100

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "autoIngest": self.auto_ingest,
            "includeExtensions": list(self.include_extensions),
            "excludeExtensions": list(self.exclude_extensions),
            "excludeDirs": list(self.exclude_dirs),
            "excludeGlobs": list(self.exclude_globs),
            "maxFileSizeMb": self.max_file_size_mb,
        }


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
        return []
    return [item for item in value if isinstance(item, str)]


def _config_from_payload(payload: Mapping[str, Any], fallback: SourceWatchConfig) -> SourceWatchConfig:
    enabled = payload.get("enabled")
    auto_ingest = payload.get("autoIngest")
    max_size = payload.get("maxFileSizeMb")
    return SourceWatchConfig(
        enabled=fallback.enabled if enabled is None else bool(enabled),
        auto_ingest=fallback.auto_ingest if auto_ingest is None else bool(auto_ingest),
        include_extensions=_string_list(payload.get("includeExtensions"))
        if "includeExtensions" in payload
        else list(fallback.include_extensions),
        exclude_extensions=_string_list(payload.get("excludeExtensions"))
        if "excludeExtensions" in payload
        else list(fallback.exclude_extensions),
        exclude_dirs=_string_list(payload.get("excludeDirs"))
        if "excludeDirs" in payload
        else list(fallback.exclude_dirs),
        exclude_globs=_string_list(payload.get("excludeGlobs"))
        if "excludeGlobs" in payload
        else list(fallback.exclude_globs),
        max_file_size_mb=int(max_size) if isinstance(max_size, (int, float)) else fallback.max_file_size_mb,
    )


_FALLBACK_CONFIG = _config_from_payload(_FALLBACK_DEFAULTS, SourceWatchConfig())
_defaults_lock = threading.Lock()
_defaults_cache: dict[str, Any] | None = None


def _defaults_payload() -> dict[str, Any]:
    global _defaults_cache
    cached = _defaults_cache
    if cached is not None:
        return cached
    with _defaults_lock:
        if _defaults_cache is None:
            payload: Any = _FALLBACK_DEFAULTS
            try:
                parsed = json.loads(_DEFAULTS_FILE.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
            except (OSError, json.JSONDecodeError):
                logger.warning(
                    "[file-sync] falling back to embedded source-watch defaults; %s unreadable",
                    _DEFAULTS_FILE,
                )
            _defaults_cache = payload
        resolved = _defaults_cache
        return resolved if resolved is not None else dict(_FALLBACK_DEFAULTS)


def default_source_watch_config() -> SourceWatchConfig:
    return _config_from_payload(_defaults_payload(), _FALLBACK_CONFIG)


def _normalize_ext_list(values: Iterable[str]) -> list[str]:
    cleaned = {value.strip().lstrip(".").lower() for value in values}
    return sorted(item for item in cleaned if item)


def _normalize_string_list(values: Iterable[str]) -> list[str]:
    cleaned = {value.strip() for value in values}
    return sorted(item for item in cleaned if item)


def normalize_source_watch_config(
    config: SourceWatchConfig | Mapping[str, Any] | None,
) -> SourceWatchConfig:
    if config is None:
        resolved = default_source_watch_config()
    elif isinstance(config, Mapping):
        resolved = _config_from_payload(config, default_source_watch_config())
    elif isinstance(config, SourceWatchConfig):
        resolved = config
    else:
        raise ValueError(f"invalid source watch config: {type(config).__name__}")

    return SourceWatchConfig(
        enabled=resolved.enabled,
        auto_ingest=resolved.auto_ingest,
        include_extensions=_normalize_ext_list(resolved.include_extensions),
        exclude_extensions=_normalize_ext_list(resolved.exclude_extensions),
        exclude_dirs=_normalize_string_list(resolved.exclude_dirs),
        exclude_globs=_normalize_string_list(resolved.exclude_globs),
        max_file_size_mb=min(max(int(resolved.max_file_size_mb), 1), 4096),
    )


def wildcard_match(pattern: str, value: str) -> bool:
    """Glob with ``*`` and ``?``, character-based and case-insensitive."""
    pat = pattern.lower()
    val = value.lower()
    p = v = 0
    star: int | None = None
    match_after_star = 0
    while v < len(val):
        if p < len(pat) and (pat[p] == "?" or pat[p] == val[v]):
            p += 1
            v += 1
        elif p < len(pat) and pat[p] == "*":
            star = p
            match_after_star = v
            p += 1
        elif star is not None:
            p = star + 1
            match_after_star += 1
            v = match_after_star
        else:
            return False
    while p < len(pat) and pat[p] == "*":
        p += 1
    return p == len(pat)


class SourceWatchRules:
    """Pre-computed sets for :func:`should_watch_rel`."""

    __slots__ = ("config", "include_extensions", "exclude_extensions", "exclude_dirs", "exclude_globs")

    def __init__(self, config: SourceWatchConfig) -> None:
        self.config = config
        self.include_extensions = set(config.include_extensions)
        self.exclude_extensions = set(config.exclude_extensions)
        self.exclude_dirs = {
            normalize_rel_string(value).lower()
            for value in config.exclude_dirs
            if normalize_rel_string(value)
        }
        self.exclude_globs = list(config.exclude_globs)

    def matches_excluded_dir(self, rel_lower: str) -> bool:
        for directory in self.exclude_dirs:
            if "/" in directory:
                if (
                    rel_lower == directory
                    or rel_lower.startswith(f"{directory}/")
                    or f"/{directory}/" in rel_lower
                ):
                    return True
            elif any(part == directory for part in rel_lower.split("/")):
                return True
        return False


def should_watch_rel(rel: str, rules: SourceWatchRules) -> bool:
    """Whether a project-relative path belongs to the watched surface."""
    if not rel:
        return False
    lower = rel.lower()
    if (
        "/.llm-wiki/" in lower
        or lower.startswith(".llm-wiki/")
        # App-managed generated media is excluded on purpose: the source markdown
        # drives graph/index refresh, the media bytes are never analysed.
        or lower.startswith("wiki/media/")
        or lower.endswith(".ds_store")
    ):
        return False
    name = lower.rsplit("/", 1)[-1]
    if name in ("thumbs.db", "desktop.ini"):
        return False
    if rules.matches_excluded_dir(lower):
        return False
    if any(
        wildcard_match(pattern, rel) or wildcard_match(pattern, name)
        for pattern in rules.exclude_globs
    ):
        return False
    if rel.startswith("raw/sources/"):
        ext = extension_of(name)
        if ext and ext in rules.exclude_extensions:
            return False
        return not rules.include_extensions or (bool(ext) and ext in rules.include_extensions)
    return rel in ("purpose.md", "schema.md") or (
        rel.startswith("wiki/") and rel.endswith(".md")
    )


def relative_watch_path(
    root: Path,
    path: Path,
    rules: SourceWatchRules,
    size: int | None,
) -> str | None:
    try:
        rel_path = path.relative_to(root)
    except ValueError:
        return None
    rel = normalize_rel_path(rel_path)
    if rel is None or not should_watch_rel(rel, rules):
        return None
    if rel.startswith("raw/sources/") and path.exists():
        max_bytes = rules.config.max_file_size_mb * 1024 * 1024
        resolved_size = size if size is not None else _target_size(path)
        if resolved_size is None:
            return None
        if resolved_size > max_bytes:
            return None
    return rel


def _target_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# Disk models
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class FileMeta:
    hash: str | None
    size: int
    mtime_ms: int

    def to_dict(self) -> dict[str, Any]:
        # Field order is the serde struct order; ``None`` stays ``null``.
        return {"hash": self.hash, "size": self.size, "mtimeMs": self.mtime_ms}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FileMeta:
        raw_hash = data.get("hash")
        raw_size = data.get("size")
        raw_mtime = data.get("mtimeMs")
        return cls(
            hash=raw_hash if isinstance(raw_hash, str) else None,
            size=int(raw_size) if isinstance(raw_size, (int, float)) else 0,
            mtime_ms=int(raw_mtime) if isinstance(raw_mtime, (int, float)) else 0,
        )


@dataclass(slots=True)
class FileSnapshot:
    version: int = 0
    updated_at: int = 0
    files: dict[str, FileMeta] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        # BTreeMap order == UTF-8 byte order == Python code-point order.
        return {
            "version": self.version,
            "updatedAt": self.updated_at,
            "files": {rel: self.files[rel].to_dict() for rel in sorted(self.files)},
        }


@dataclass(slots=True)
class FileChangeTask:
    id: str
    project_id: str
    path: str
    kind: FileChangeKind
    status: FileChangeStatus
    hash_before: str | None
    hash_after: str | None
    size: int | None
    mtime_ms: int | None
    created_at: int
    updated_at: int
    retry_count: int
    error: str | None
    needs_rerun: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "projectId": self.project_id,
            "path": self.path,
            "kind": self.kind,
            "status": self.status,
            "hashBefore": self.hash_before,
            "hashAfter": self.hash_after,
            "size": self.size,
            "mtimeMs": self.mtime_ms,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "retryCount": self.retry_count,
            "error": self.error,
            "needsRerun": self.needs_rerun,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FileChangeTask:
        kind = data.get("kind")
        status = data.get("status")
        return cls(
            id=str(data.get("id", "")),
            project_id=str(data.get("projectId", "")),
            path=str(data.get("path", "")),
            # Unknown spellings are preserved instead of failing the whole file.
            kind=kind if isinstance(kind, str) else CHANGE_MODIFIED,  # type: ignore[arg-type]
            status=status if isinstance(status, str) else STATUS_PENDING,  # type: ignore[arg-type]
            hash_before=_optional_str(data.get("hashBefore")),
            hash_after=_optional_str(data.get("hashAfter")),
            size=_optional_int(data.get("size")),
            mtime_ms=_optional_int(data.get("mtimeMs")),
            created_at=_optional_int(data.get("createdAt")) or 0,
            updated_at=_optional_int(data.get("updatedAt")) or 0,
            retry_count=_optional_int(data.get("retryCount")) or 0,
            error=_optional_str(data.get("error")),
            needs_rerun=bool(data.get("needsRerun", False)),
        )


@dataclass(slots=True)
class FileChangeQueue:
    version: int = 0
    tasks: list[FileChangeTask] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version, "tasks": [task.to_dict() for task in self.tasks]}


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _optional_int(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) else None


# --------------------------------------------------------------------------- #
# JSON persistence
# --------------------------------------------------------------------------- #


def _ensure_sync_dir(root: Path) -> None:
    try:
        (root / ".llm-wiki").mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create .llm-wiki: {exc}") from exc


def _load_json_object(path: Path) -> dict[str, Any] | None:
    """Parsed object, or ``None`` when the file is absent (Rust: ``T::default()``)."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Failed to read '{path}': {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Failed to parse '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Failed to parse '{path}': expected a JSON object")
    return data


def _write_json(path: Path, value: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create '{path.parent}': {exc}") from exc
    try:
        text = json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError) as exc:  # pragma: no cover - values are primitives
        raise RuntimeError(f"JSON encode failed: {exc}") from exc

    tmp_path = path.with_name(f".{path.name}.{time.time_ns()}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Failed to write '{tmp_path}': {exc}") from exc
    try:
        os.replace(tmp_path, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise RuntimeError(f"Failed to move '{tmp_path}' to '{path}': {exc}") from exc


def read_snapshot(root: Path) -> FileSnapshot:
    data = _load_json_object(root / SNAPSHOT_FILE)
    if data is None:
        return FileSnapshot(version=1)
    raw_version = data.get("version")
    raw_updated = data.get("updatedAt")
    files_raw = data.get("files")
    files: dict[str, FileMeta] = {}
    if isinstance(files_raw, dict):
        files = {str(rel): FileMeta.from_dict(meta) for rel, meta in files_raw.items() if isinstance(meta, dict)}
    version = int(raw_version) if isinstance(raw_version, (int, float)) else 0
    return FileSnapshot(
        version=version or 1,
        updated_at=int(raw_updated) if isinstance(raw_updated, (int, float)) else 0,
        files=files,
    )


def write_snapshot(root: Path, snapshot: FileSnapshot) -> None:
    _write_json(root / SNAPSHOT_FILE, snapshot.to_dict())


def read_queue(root: Path) -> FileChangeQueue:
    data = _load_json_object(root / QUEUE_FILE)
    if data is None:
        return FileChangeQueue(version=1)
    raw_version = data.get("version")
    tasks_raw = data.get("tasks")
    tasks: list[FileChangeTask] = []
    if isinstance(tasks_raw, list):
        tasks = [FileChangeTask.from_dict(item) for item in tasks_raw if isinstance(item, dict)]
    version = int(raw_version) if isinstance(raw_version, (int, float)) else 0
    return FileChangeQueue(version=version or 1, tasks=tasks)


def write_queue(root: Path, queue_state: FileChangeQueue) -> None:
    _write_json(root / QUEUE_FILE, queue_state.to_dict())


# --------------------------------------------------------------------------- #
# File metadata
# --------------------------------------------------------------------------- #


def md5_file(path: Path) -> str:
    import hashlib

    hasher = hashlib.md5()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(HASH_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError as exc:
        raise RuntimeError(f"open failed for '{path}': {exc}") from exc
    return hasher.hexdigest()


def _mtime_ms(stat_result: os.stat_result) -> int:
    return stat_result.st_mtime_ns // 1_000_000


def read_meta(root: Path, rel: str) -> FileMeta | None:
    """Full metadata (MD5 up to 32 MiB); ``None`` when absent or not a regular file."""
    path = root / rel
    if not path.exists():
        return None
    try:
        stat_result = path.stat()
    except OSError as exc:
        raise RuntimeError(f"metadata failed for {rel}: {exc}") from exc
    if not S_ISREG(stat_result.st_mode):
        return None
    size = stat_result.st_size
    return FileMeta(
        hash=md5_file(path) if size <= MAX_HASH_BYTES else None,
        size=size,
        mtime_ms=_mtime_ms(stat_result),
    )


def read_meta_fast(root: Path, rel: str) -> FileMeta | None:
    """Size + mtime only; used by prefix rescans to avoid hashing unchanged files."""
    path = root / rel
    if not path.exists():
        return None
    try:
        stat_result = path.stat()
    except OSError as exc:
        raise RuntimeError(f"metadata failed for {rel}: {exc}") from exc
    if not S_ISREG(stat_result.st_mode):
        return None
    return FileMeta(hash=None, size=stat_result.st_size, mtime_ms=_mtime_ms(stat_result))


def _iter_files(root: Path) -> Iterator[Path]:
    """Regular files under ``root``, without following symlinks (``WalkDir`` default)."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    yield Path(entry.path)
            except OSError:
                continue


# --------------------------------------------------------------------------- #
# Per-root queue locks, app-write suppression, watcher generation
# --------------------------------------------------------------------------- #

_QUEUE_LOCKS: dict[str, threading.RLock] = {}
_QUEUE_LOCKS_LOCK = threading.Lock()

_APP_WRITE_IGNORES: dict[str, int] = {}
_APP_WRITE_LOCK = threading.Lock()

_GENERATION = 0
_GENERATION_LOCK = threading.Lock()


def queue_lock_for(root: Path) -> threading.RLock:
    key = path_key(root)
    with _QUEUE_LOCKS_LOCK:
        lock = _QUEUE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _QUEUE_LOCKS[key] = lock
        return lock


def with_queue_lock(root: Path, fn: Callable[[], Any]) -> Any:
    with queue_lock_for(root):
        return fn()


def mark_app_write_path(path: str | Path) -> None:
    """Suppress watcher-driven enqueueing for a path the app itself writes.

    Counterpart of ``file_sync::mark_app_write_path``; other command modules call
    this before writing generated files so the snapshot catches up silently.
    """
    key = path_key(Path(path))
    now = now_ms()
    with _APP_WRITE_LOCK:
        expired = [item for item, expires_at in _APP_WRITE_IGNORES.items() if expires_at <= now]
        for item in expired:
            del _APP_WRITE_IGNORES[item]
        _APP_WRITE_IGNORES[key] = now + APP_WRITE_IGNORE_MS


def is_app_write_ignored(path: str | Path) -> bool:
    key = path_key(Path(path))
    now = now_ms()
    with _APP_WRITE_LOCK:
        expired = [item for item, expires_at in _APP_WRITE_IGNORES.items() if expires_at <= now]
        for item in expired:
            del _APP_WRITE_IGNORES[item]
        for ignored in _APP_WRITE_IGNORES:
            if key == ignored or key.startswith(f"{ignored}/"):
                return True
    return False


def bump_generation() -> int:
    global _GENERATION
    with _GENERATION_LOCK:
        _GENERATION += 1
        return _GENERATION


def current_generation() -> int:
    with _GENERATION_LOCK:
        return _GENERATION


def is_active_watcher_generation(generation: int) -> bool:
    return current_generation() == generation


# --------------------------------------------------------------------------- #
# Queue mutation primitives
# --------------------------------------------------------------------------- #


def merge_kind(existing: FileChangeKind, incoming: FileChangeKind) -> FileChangeKind:
    if existing == CHANGE_DELETED and incoming == CHANGE_CREATED:
        return CHANGE_MODIFIED
    if existing == CHANGE_CREATED and incoming == CHANGE_DELETED:
        return CHANGE_MODIFIED
    if incoming == CHANGE_MODIFIED:
        return CHANGE_MODIFIED
    return incoming


def upsert_task(
    queue_state: FileChangeQueue,
    project_id: str,
    rel: str,
    kind: FileChangeKind,
    old: FileMeta | None,
    new: FileMeta | None,
    now: int,
) -> None:
    """Merge into an open task for the same path, otherwise append a new one."""
    rel_key = normalize_key(rel)
    for task in queue_state.tasks:
        if (
            task.project_id == project_id
            and normalize_key(task.path) == rel_key
            and task.status in (STATUS_PENDING, STATUS_PROCESSING, STATUS_FAILED)
        ):
            task.kind = merge_kind(task.kind, kind)
            task.hash_after = new.hash if new is not None else None
            task.size = new.size if new is not None else (old.size if old is not None else None)
            task.mtime_ms = new.mtime_ms if new is not None else None
            task.updated_at = now
            if task.status == STATUS_FAILED:
                if task.retry_count < MAX_RETRY_COUNT:
                    task.status = STATUS_PENDING
                    task.error = None
                else:
                    task.error = f"Retry limit reached ({MAX_RETRY_COUNT})"
            elif task.status == STATUS_PROCESSING:
                task.needs_rerun = True
                task.error = None
            else:
                task.error = None
            return

    queue_state.tasks.append(
        FileChangeTask(
            id=f"change_{now}_{stable_path_hash(rel)}",
            project_id=project_id,
            path=rel,
            kind=kind,
            status=STATUS_PENDING,
            hash_before=old.hash if old is not None else None,
            hash_after=new.hash if new is not None else None,
            # Deleted tasks keep the previous size so rename detection can reject
            # empty/tiny hash matches without disabling every move.
            size=new.size if new is not None else (old.size if old is not None else None),
            mtime_ms=new.mtime_ms if new is not None else None,
            created_at=now,
            updated_at=now,
            retry_count=0,
            error=None,
            needs_rerun=False,
        )
    )


def enqueue_paths(root: Path, project_id: str, rels: Iterable[str]) -> None:
    """Diff ``rels`` against the snapshot and record the changes in the queue."""
    snapshot = with_queue_lock(root, lambda: read_snapshot(root))
    now = now_ms()
    changes: list[tuple[str, FileChangeKind, FileMeta | None, FileMeta | None]] = []

    for rel in sorted(rels):
        old = snapshot.files.get(rel)
        # Deliberate TOCTOU trade-off (same as Rust): ``read_meta`` may hash file
        # contents, so it runs outside the queue lock. A redundant task is harmless
        # and self-corrects by writing the current on-disk meta back to the snapshot.
        new = read_meta(root, rel)
        old_key = (old.hash, old.size) if old is not None else None
        new_key = (new.hash, new.size) if new is not None else None
        if old_key == new_key:
            continue
        if old is None and new is None:
            continue
        if old is None:
            kind: FileChangeKind = CHANGE_CREATED
        elif new is None:
            kind = CHANGE_DELETED
        else:
            kind = CHANGE_MODIFIED
        changes.append((rel, kind, old, new))

    if not changes:
        return

    def mutate() -> None:
        queue_state = read_queue(root)
        for rel, kind, old, new in changes:
            upsert_task(queue_state, project_id, rel, kind, old, new, now)
        write_queue(root, queue_state)

    with_queue_lock(root, mutate)


def sync_snapshot_paths(root: Path, rels: Iterable[str]) -> None:
    """Write app-written paths into the snapshot without queueing them."""
    metas: list[tuple[str, FileMeta | None]] = [
        (rel, read_meta(root, rel)) for rel in sorted(rels)
    ]

    def mutate() -> None:
        snapshot = read_snapshot(root)
        for rel, meta in metas:
            if meta is None:
                snapshot.files.pop(rel, None)
            else:
                snapshot.files[rel] = meta
        snapshot.version = 1
        snapshot.updated_at = now_ms()
        write_snapshot(root, snapshot)

    with_queue_lock(root, mutate)


def collect_known_paths(
    root: Path,
    path: Path,
    snapshot: FileSnapshot,
    rels: set[str],
    rules: SourceWatchRules,
) -> None:
    """Expand a vanished/deleted path into the snapshot entries it used to cover."""
    if path.is_dir():
        for entry in _iter_files(path):
            rel = relative_watch_path(root, entry, rules, _target_size(entry))
            if rel is not None:
                rels.add(rel)
        return

    try:
        rel_path = path.relative_to(root)
    except ValueError:
        return
    rel = normalize_rel_path(rel_path)
    if rel is None:
        return
    if not path.exists():
        prefix = f"{rel}/"
        for known in snapshot.files:
            if known == rel or known.startswith(prefix):
                rels.add(known)
        return
    if should_watch_rel(rel, rules):
        rels.add(rel)


def enqueue_rescan_changes_for_prefixes(
    root: Path,
    project_id: str,
    prefixes: Sequence[str],
    config: SourceWatchConfig,
) -> None:
    rules = SourceWatchRules(config)
    rels: set[str] = set()
    app_written_rels: set[str] = set()
    snapshot = with_queue_lock(root, lambda: read_snapshot(root))

    for prefix in prefixes:
        path = root / prefix
        if path.is_file():
            rel = relative_watch_path(root, path, rules, _target_size(path))
            if rel is None:
                continue
            if is_app_write_ignored(path):
                app_written_rels.add(rel)
                continue
            old = snapshot.files.get(rel)
            fast = read_meta_fast(root, rel)
            if _fast_key(old) != _fast_key(fast):
                rels.add(rel)
        elif path.exists():
            for entry in _iter_files(path):
                rel = relative_watch_path(root, entry, rules, _target_size(entry))
                if rel is None:
                    continue
                if is_app_write_ignored(entry):
                    app_written_rels.add(rel)
                    continue
                old = snapshot.files.get(rel)
                fast = read_meta_fast(root, rel)
                if _fast_key(old) != _fast_key(fast):
                    rels.add(rel)

    for rel in snapshot.files:
        covered = any(rel == prefix or rel.startswith(f"{prefix}/") for prefix in prefixes)
        if covered and not (root / rel).exists():
            rels.add(rel)

    if app_written_rels:
        sync_snapshot_paths(root, app_written_rels)
    enqueue_paths(root, project_id, rels)


def _fast_key(meta: FileMeta | None) -> tuple[int, int] | None:
    return None if meta is None else (meta.size, meta.mtime_ms)


def enqueue_rescan_changes(
    root: Path, project_id: str, config: SourceWatchConfig
) -> None:
    """Full project walk; used by ``rescan_project_files`` without ``watch_roots_only``."""
    rules = SourceWatchRules(config)
    rels: set[str] = set()
    for entry in _iter_files(root):
        rel = relative_watch_path(root, entry, rules, _target_size(entry))
        if rel is not None:
            rels.add(rel)

    snapshot = with_queue_lock(root, lambda: read_snapshot(root))
    for rel in snapshot.files:
        if not (root / rel).exists():
            rels.add(rel)
    enqueue_paths(root, project_id, rels)


def enqueue_startup_rescan_changes(
    root: Path, project_id: str, config: SourceWatchConfig
) -> None:
    enqueue_rescan_changes_for_prefixes(root, project_id, STARTUP_RESCAN_PREFIXES, config)


def reset_processing_tasks(root: Path, project_id: str) -> None:
    """Drop other projects' tasks and re-queue ``processing`` ones (crash recovery)."""
    queue_state = read_queue(root)
    changed = False
    queue_state.tasks = [task for task in queue_state.tasks if task.project_id == project_id]
    for task in queue_state.tasks:
        if task.status == STATUS_PROCESSING:
            task.status = STATUS_PENDING
            task.needs_rerun = False
            task.error = None
            task.updated_at = now_ms()
            changed = True
    if changed:
        write_queue(root, queue_state)


def write_task_meta_to_snapshot(
    root: Path, task: FileChangeTask, meta: FileMeta | None
) -> None:
    """Called while the queue lock is already held, like Rust."""
    snapshot = read_snapshot(root)
    if meta is None:
        snapshot.files.pop(task.path, None)
    else:
        snapshot.files[task.path] = meta
    snapshot.version = 1
    snapshot.updated_at = now_ms()
    write_snapshot(root, snapshot)


def invalidate_snapshot_paths(root: Path, paths: Sequence[str | Path]) -> None:
    """Forget snapshot entries so existing files are re-detected as ``created``."""
    rels: list[str] = []
    for raw in paths:
        rel = normalize_rel_path(str(raw))
        if rel is None:
            raise ValueError(f"invalid project-relative snapshot path: {raw}")
        rels.append(rel)

    def mutate() -> None:
        snapshot = read_snapshot(root)
        for rel in rels:
            snapshot.files.pop(rel, None)
        snapshot.updated_at = now_ms()
        write_snapshot(root, snapshot)

    with_queue_lock(root, mutate)


# --------------------------------------------------------------------------- #
# Watchdog plumbing
# --------------------------------------------------------------------------- #


def is_content_change_event(event: FileSystemEvent) -> bool:
    """Whether the event can mean the file *content* changed.

    Rust forwards every non-``Access`` kind and only ``Close(Write)`` among access
    events. Linux inotify also reports opens and read-only closes; treating those as
    changes turns md5 reads into a self-sustaining loop, so they are dropped here by
    event type.
    """
    return event.event_type not in (EVENT_TYPE_OPENED, EVENT_TYPE_CLOSED_NO_WRITE)


def _event_paths(event: FileSystemEvent) -> list[str]:
    paths = [str(event.src_path)]
    dest = getattr(event, "dest_path", None)
    if isinstance(dest, str) and dest and dest != paths[0]:
        paths.append(dest)
    return paths


def _is_watched_event_path(root: str, raw_path: str) -> bool:
    """Cheap static filter before queueing a watchdog event.

    The recursive observers now only cover ``raw/sources`` and ``wiki`` (plus a
    non-recursive root observer for ``purpose.md`` / ``schema.md``), so events
    from unrelated project files should never reach the worker channel.
    """
    try:
        rel = os.path.relpath(raw_path, root).replace("\\", "/")
    except ValueError:
        return False
    if rel == ".":
        return True
    lower = rel.lower()
    if lower in ("purpose.md", "schema.md", "raw", "raw/sources", "wiki"):
        return True
    if lower.startswith("raw/sources/") or lower.startswith("wiki/"):
        if lower.startswith("wiki/media/") or "/.llm-wiki/" in lower or lower.endswith(".ds_store"):
            return False
        return True
    return False


def _push_path(channel: queue.Queue[object], path: str, fallback: str) -> None:
    """Queue one path; on overflow fall back to the project root (Rust: try_send)."""
    try:
        channel.put_nowait(path)
    except queue.Full:
        with contextlib.suppress(queue.Full):
            channel.put_nowait(fallback)


class _ChangeEventHandler(FileSystemEventHandler):
    """Bridges watchdog callbacks (dedicated thread) into the worker channel."""

    def __init__(
        self,
        channel: queue.Queue[object],
        root: str,
        on_directory_created: Callable[[str], None] | None = None,
        on_directory_removed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._channel = channel
        self._root = root
        self._on_directory_created = on_directory_created
        self._on_directory_removed = on_directory_removed

    def on_any_event(self, event: FileSystemEvent) -> None:
        if not is_content_change_event(event):
            return
        is_directory = bool(getattr(event, "is_directory", False))
        event_type = event.event_type
        paths = _event_paths(event)
        for index, path in enumerate(paths):
            if not _is_watched_event_path(self._root, path):
                continue
            if is_directory:
                is_created = event_type == EVENT_TYPE_CREATED or (
                    event_type == EVENT_TYPE_MOVED and index > 0
                )
                is_removed = event_type == EVENT_TYPE_DELETED or (
                    event_type == EVENT_TYPE_MOVED and index == 0
                )
                if is_created and self._on_directory_created is not None:
                    try:
                        self._on_directory_created(path)
                    except Exception:  # noqa: BLE001 - rescheduling must not drop the event
                        logger.debug("[file-sync] failed to watch new directory %s", path, exc_info=True)
                if is_removed and self._on_directory_removed is not None:
                    try:
                        self._on_directory_removed(path)
                    except Exception:  # noqa: BLE001
                        logger.debug("[file-sync] failed to unwatch directory %s", path, exc_info=True)
            try:
                self._channel.put_nowait(path)
            except queue.Full:
                with contextlib.suppress(queue.Full):
                    self._channel.put_nowait(self._root)
                break


class _ResilientObserver(Observer):  # type: ignore[misc,valid-type]
    """Observer that turns thread-level failures into a root rescan."""

    def __init__(self, on_error: Callable[[], None]) -> None:
        super().__init__()
        self._on_error = on_error

    def on_thread_error(self, exc: Exception) -> None:
        logger.error("[file-sync] watcher error; scheduling rescan: %s", exc)
        self._on_error()


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #


class FileSyncService:
    """One project's watcher, queue worker and snapshot state.

    Rust keeps a single global watcher slot; here each project may own a service,
    but only one is *active* at a time — starting another project stops the
    previous observer first (see the module docstring, divergence 3).
    """

    def __init__(self, project_path: str, bus: EventBus, *, project_id: str = "") -> None:
        self._root = Path(project_path)
        self._bus = bus
        self._project_id = project_id
        self._config = normalize_source_watch_config(None)
        self._generation = 0
        self._observer: Any = None
        self._worker: threading.Thread | None = None
        self._channel: Any = None
        self._stop_event = threading.Event()
        self._started_at = 0
        self._last_event_at = 0
        self._last_change_at = 0
        self._last_rescan_at = 0

    # -- public async surface -------------------------------------------------

    async def start(
        self,
        project_id: str | None = None,
        source_watch_config: SourceWatchConfig | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._start_sync, project_id, source_watch_config)

    async def stop(self) -> None:
        await asyncio.to_thread(self._stop_sync)

    async def status(self) -> dict[str, Any]:
        queue_state = await asyncio.to_thread(self._read_queue_locked)
        tasks = queue_state.tasks
        observer = self._observer
        watching = bool(observer is not None and observer.is_alive())
        return {
            "projectId": self._project_id,
            "projectPath": str(self._root),
            "watching": watching,
            "generation": self._generation,
            "active": self._generation != 0 and is_active_watcher_generation(self._generation),
            "queueVersion": queue_state.version,
            "queueSize": len(tasks),
            "pendingCount": sum(1 for task in tasks if task.status == STATUS_PENDING),
            "processingCount": sum(1 for task in tasks if task.status == STATUS_PROCESSING),
            "failedCount": sum(1 for task in tasks if task.status == STATUS_FAILED),
            "startedAt": self._started_at,
            "lastEventAt": self._last_event_at,
            "lastChangeAt": self._last_change_at,
            "lastRescanAt": self._last_rescan_at,
        }

    async def scan(
        self,
        project_id: str | None = None,
        source_watch_config: SourceWatchConfig | Mapping[str, Any] | None = None,
        watch_roots_only: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._scan_sync, project_id, source_watch_config, watch_roots_only
        )

    async def take_changes(self) -> dict[str, Any]:
        return (await asyncio.to_thread(self._read_queue_locked)).to_dict()

    async def enqueue(self, paths: Sequence[str | Path]) -> dict[str, Any]:
        return await asyncio.to_thread(self._enqueue_sync, paths)

    async def retry(
        self, task_id: str, project_id: str | None = None
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._retry_sync, task_id, project_id)

    async def ignore(
        self, task_id: str, project_id: str | None = None
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._ignore_sync, task_id, project_id)

    async def invalidate(self, paths: Sequence[str | Path]) -> None:
        await asyncio.to_thread(self._invalidate_sync, paths)

    # -- synchronous implementations -----------------------------------------

    @property
    def project_path(self) -> str:
        return str(self._root)

    @property
    def project_id(self) -> str:
        return self._project_id

    def _start_sync(
        self,
        project_id: str | None = None,
        source_watch_config: SourceWatchConfig | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with _ACTIVATION_LOCK:
            if project_id is not None:
                self._project_id = project_id
            config = normalize_source_watch_config(source_watch_config)
            self._config = config
            root = self._root
            project = self._project_id

            self._teardown_watcher()
            generation = bump_generation()
            self._generation = generation

            _ensure_sync_dir(root)
            with_queue_lock(root, lambda: reset_processing_tasks(root, project))
            enqueue_startup_rescan_changes(root, project, config)
            changed_tasks = self._process_queue(root, project)

            self._channel = queue.Queue(maxsize=WATCH_CHANNEL_CAPACITY)
            self._stop_event = threading.Event()
            self._worker = threading.Thread(
                target=self._worker_loop,
                args=(root, project, config, generation),
                name=f"file-sync-worker[{root.name}]",
                daemon=True,
            )
            self._worker.start()
            try:
                self._start_observer()
            except RuntimeError:
                self._teardown_watcher()
                raise

            _set_active(self)
            self._started_at = now_ms()
            self._last_rescan_at = self._started_at

            queue_state = self._read_queue_locked()
            self._emit_queue(project, queue_state)
            return {
                "queue": queue_state.to_dict(),
                "changedTasks": [task.to_dict() for task in changed_tasks],
            }

    def _stop_sync(self) -> None:
        with _ACTIVATION_LOCK:
            bump_generation()
            self._teardown_watcher()
            _clear_active(self)
            self._generation = 0

    def _scan_sync(
        self,
        project_id: str | None = None,
        source_watch_config: SourceWatchConfig | Mapping[str, Any] | None = None,
        watch_roots_only: bool = False,
    ) -> dict[str, Any]:
        if project_id is not None:
            self._project_id = project_id
        config = normalize_source_watch_config(source_watch_config)
        root = self._root
        project = self._project_id

        _ensure_sync_dir(root)
        if watch_roots_only:
            enqueue_startup_rescan_changes(root, project, config)
        else:
            enqueue_rescan_changes(root, project, config)
        changed_tasks = self._process_queue(root, project)

        queue_state = self._read_queue_locked()
        self._emit_queue(project, queue_state)
        self._last_rescan_at = now_ms()
        return {
            "queue": queue_state.to_dict(),
            "changedTasks": [task.to_dict() for task in changed_tasks],
        }

    def _enqueue_sync(self, paths: Sequence[str | Path]) -> dict[str, Any]:
        rels: set[str] = set()
        root_abs = Path(os.path.abspath(self._root))
        for raw in paths:
            text = str(raw)
            candidate = Path(text)
            if candidate.is_absolute():
                try:
                    rel = normalize_rel_path(str(Path(os.path.abspath(text)).relative_to(root_abs)))
                except ValueError:
                    raise ValueError(
                        f"invalid project-relative snapshot path: {raw}"
                    ) from None
            else:
                rel = normalize_rel_path(text)
            if rel is None:
                raise ValueError(f"invalid project-relative snapshot path: {raw}")
            rels.add(rel)
        enqueue_paths(self._root, self._project_id, rels)
        return self._read_queue_locked().to_dict()

    def _retry_sync(self, task_id: str, project_id: str | None = None) -> dict[str, Any]:
        root = self._root
        project = self._project_id if project_id is None else project_id

        def mutate() -> None:
            queue_state = read_queue(root)
            now = now_ms()
            for task in queue_state.tasks:
                if task.id == task_id and task.project_id == project:
                    task.status = STATUS_PENDING
                    task.error = None
                    task.retry_count = 0
                    task.needs_rerun = False
                    task.updated_at = now
            write_queue(root, queue_state)

        with_queue_lock(root, mutate)
        self._process_queue(root, project)
        queue_state = self._read_queue_locked()
        self._emit_queue(project, queue_state)
        return queue_state.to_dict()

    def _ignore_sync(self, task_id: str, project_id: str | None = None) -> dict[str, Any]:
        root = self._root
        project = self._project_id if project_id is None else project_id

        def mutate() -> FileChangeQueue:
            queue_state = read_queue(root)
            queue_state.tasks = [
                task
                for task in queue_state.tasks
                if not (task.id == task_id and task.project_id == project)
            ]
            write_queue(root, queue_state)
            return read_queue(root)

        queue_state = with_queue_lock(root, mutate)
        self._emit_queue(project, queue_state)
        return queue_state.to_dict()

    def _invalidate_sync(self, paths: Sequence[str | Path]) -> None:
        invalidate_snapshot_paths(self._root, paths)

    # -- watcher lifecycle ----------------------------------------------------

    def _start_observer(self) -> None:
        root = self._root
        channel = self._channel
        if channel is None:
            raise RuntimeError("file sync channel missing")
        scheduled: dict[str, tuple[Any, bool]] = {}
        scheduled_lock = threading.Lock()

        def schedule(path: Path, recursive: bool) -> None:
            key = str(path)
            with scheduled_lock:
                if key in scheduled:
                    return
                # Reserve first so concurrent events for the same directory do
                # not race two observer.schedule calls.
                scheduled[key] = (None, recursive)
            try:
                watch = observer.schedule(handler, key, recursive=recursive)
            except OSError as exc:
                with scheduled_lock:
                    scheduled.pop(key, None)
                if key == str(root):
                    raise RuntimeError(f"Failed to watch '{root}': {exc}") from exc
                logger.error("[file-sync] failed to watch '%s': %s", key, exc)
                return
            with scheduled_lock:
                if key in scheduled:
                    scheduled[key] = (watch, recursive)

        def on_directory_created(raw_path: str) -> None:
            path = Path(raw_path)
            try:
                rel = path.relative_to(root).parts
            except ValueError:
                return
            if not rel or rel[0] not in ("raw", "wiki") or not path.is_dir():
                return
            # Watchdog attaches subdirectories of a recursive watch on its own;
            # scheduling a second watch over the same subtree would deliver
            # every event twice. Only the raw parent and the content roots
            # (raw/sources, wiki) need their own schedule, and only when no
            # existing recursive watch already covers them.
            if path == root / "raw":
                schedule(path, False)
                return
            if path not in (root / "raw" / "sources", root / "wiki"):
                return
            key = str(path)
            with scheduled_lock:
                if key in scheduled:
                    return
                for watched_key, (_, watched_recursive) in scheduled.items():
                    if watched_recursive and key.startswith(watched_key + os.sep):
                        return
            schedule(path, True)

        def on_directory_removed(raw_path: str) -> None:
            path = Path(raw_path)
            try:
                rel = path.relative_to(root).parts
            except ValueError:
                return
            if not rel or rel[0] not in ("raw", "wiki"):
                return
            prefix = str(path) + os.sep
            with scheduled_lock:
                doomed = {
                    key: watch for key, (watch, _) in scheduled.items()
                    if key == str(path) or key.startswith(prefix)
                }
                for key in doomed:
                    scheduled.pop(key, None)
            # Drop the observer watches too, or a recreated directory collides
            # with its stale handler (watchdog allows duplicate schedules).
            for watch in doomed.values():
                if watch is None:
                    continue
                try:
                    observer.unschedule(watch)
                except (KeyError, OSError, RuntimeError, ValueError):
                    pass

        handler = _ChangeEventHandler(
            channel, str(root), on_directory_created, on_directory_removed
        )
        observer = _ResilientObserver(on_error=lambda: _push_path(channel, str(root), str(root)))
        # Root is watched non-recursively for purpose.md/schema.md and directory
        # atomic replacements; the two content trees get recursive observers.
        schedule(root, False)
        raw_dir = root / "raw"
        if raw_dir.is_dir():
            # Non-recursive parent so recreating raw/sources is observed even
            # while raw/sources itself is being watched recursively.
            schedule(raw_dir, False)
        for rel in SUPPLEMENTAL_WATCH_ROOTS:
            path = root / rel
            if path.is_dir():
                schedule(path, True)
        observer.start()
        self._observer = observer

    def _teardown_watcher(self) -> None:
        observer, self._observer = self._observer, None
        if observer is not None:
            try:
                observer.stop()
            except Exception:  # noqa: BLE001 - teardown must not mask the real error
                logger.exception("[file-sync] observer stop failed")
            try:
                observer.join(timeout=5.0)
            except Exception:  # noqa: BLE001 - teardown must not mask the real error
                logger.exception("[file-sync] observer join failed")

        self._stop_event.set()
        channel, self._channel = self._channel, None
        worker, self._worker = self._worker, None
        if channel is not None:
            try:
                channel.put_nowait(_STOP_SENTINEL)
            except queue.Full:
                with contextlib.suppress(queue.Empty):
                    channel.get_nowait()
                with contextlib.suppress(queue.Full):
                    channel.put_nowait(_STOP_SENTINEL)
        if worker is not None:
            worker.join(timeout=5.0)
            if worker.is_alive():
                logger.warning("[file-sync] worker for %s did not stop in time", self._root)

    # -- worker loop ----------------------------------------------------------

    def _worker_loop(
        self,
        root: Path,
        project_id: str,
        config: SourceWatchConfig,
        generation: int,
    ) -> None:
        channel = self._channel
        if channel is None:
            return
        pending: set[str] = set()
        last_rescan = now_ms()
        while not self._stop_event.is_set():
            try:
                item = channel.get(timeout=WATCH_BATCH_TIMEOUT_S)
            except queue.Empty:
                if pending:
                    self._flush_pending(root, project_id, config, generation, pending)
                last_rescan = self._maybe_periodic_rescan(
                    root, project_id, config, generation, last_rescan
                )
                continue
            if item is _STOP_SENTINEL:
                break
            pending.add(str(item))
            while True:
                try:
                    extra = channel.get_nowait()
                except queue.Empty:
                    break
                if extra is _STOP_SENTINEL:
                    self._stop_event.set()
                    break
                pending.add(str(extra))
        pending.clear()

    def _flush_pending(
        self,
        root: Path,
        project_id: str,
        config: SourceWatchConfig,
        generation: int,
        pending: set[str],
    ) -> None:
        paths = [Path(item) for item in sorted(pending)]
        pending.clear()
        if not paths:
            return
        self._last_event_at = now_ms()
        try:
            self._handle_changed_paths(root, project_id, config, generation, paths)
        except RuntimeError as exc:
            logger.error("[file-sync] change handling failed: %s", exc)
        except Exception:  # noqa: BLE001 - worker must survive, like catch_unwind
            logger.exception("[file-sync] watcher worker recovered from unexpected error")

    def _handle_changed_paths(
        self,
        root: Path,
        project_id: str,
        config: SourceWatchConfig,
        generation: int,
        paths: Sequence[Path],
    ) -> None:
        if not is_active_watcher_generation(generation):
            return
        rules = SourceWatchRules(config)
        rels: set[str] = set()
        app_written_rels: set[str] = set()
        snapshot = with_queue_lock(root, lambda: read_snapshot(root))

        def add_tree(tree_path: Path) -> None:
            for entry in _iter_files(tree_path):
                if is_app_write_ignored(entry):
                    continue
                rel = relative_watch_path(root, entry, rules, _target_size(entry))
                if rel is not None:
                    rels.add(rel)

        root_key = str(root)
        for path in paths:
            if os.path.normcase(str(path)) == os.path.normcase(root_key):
                # Overflow/thread-error marker: scan only the watched surface
                # instead of walking the whole project (export/.llm-wiki/...).
                for prefix in ("raw/sources", "wiki"):
                    tree_path = root / prefix
                    if tree_path.is_dir():
                        add_tree(tree_path)
                for name in ("purpose.md", "schema.md"):
                    candidate = root / name
                    if candidate.is_file():
                        rel = relative_watch_path(root, candidate, rules, _target_size(candidate))
                        if rel is not None:
                            rels.add(rel)
                for rel, _meta in snapshot.files.items():
                    if (
                        rel.startswith("raw/sources/")
                        or rel.startswith("wiki/")
                        or rel in ("purpose.md", "schema.md")
                    ) and not (root / rel).exists():
                        rels.add(rel)
                continue
            if is_app_write_ignored(path):
                collect_known_paths(root, path, snapshot, app_written_rels, rules)
                continue
            if path.is_dir():
                add_tree(path)
                continue
            rel = relative_watch_path(root, path, rules, None)
            if rel is not None:
                rels.add(rel)
            elif not path.exists():
                collect_known_paths(root, path, snapshot, rels, rules)

        if app_written_rels:
            sync_snapshot_paths(root, app_written_rels)
        if not rels:
            return
        if not is_active_watcher_generation(generation):
            return
        enqueue_paths(root, project_id, rels)
        if not is_active_watcher_generation(generation):
            return
        self._process_queue(root, project_id)
        self._last_change_at = now_ms()
        queue_state = self._read_queue_locked()
        if not is_active_watcher_generation(generation):
            return
        self._emit_queue(project_id, queue_state)

    def _maybe_periodic_rescan(
        self,
        root: Path,
        project_id: str,
        config: SourceWatchConfig,
        generation: int,
        last_periodic_rescan: int,
    ) -> int:
        interval = (
            LINUX_WATCHER_RESCAN_INTERVAL_MS if IS_LINUX else OTHER_WATCHER_RESCAN_INTERVAL_MS
        )
        if now_ms() - last_periodic_rescan < interval:
            return last_periodic_rescan
        try:
            self._rescan_watch_roots(root, project_id, config, generation)
        except RuntimeError as exc:
            logger.error("[file-sync] periodic rescan failed: %s", exc)
        except Exception:  # noqa: BLE001 - worker must survive, like catch_unwind
            logger.exception("[file-sync] periodic rescan recovered from unexpected error")
        self._last_rescan_at = now_ms()
        return self._last_rescan_at

    def _rescan_watch_roots(
        self,
        root: Path,
        project_id: str,
        config: SourceWatchConfig,
        generation: int,
    ) -> None:
        if not is_active_watcher_generation(generation):
            return
        # Linux keeps the broader reconciliation because recursive inotify watches
        # can miss subtree creation; other platforms reconcile source inputs and
        # the two root files (cheap stat calls) so missed events recover without
        # rescanning the whole generated wiki every minute.
        if IS_LINUX:
            prefixes: Sequence[str] = STARTUP_RESCAN_PREFIXES
        else:
            prefixes = ("raw/sources", "purpose.md", "schema.md")
        enqueue_rescan_changes_for_prefixes(root, project_id, prefixes, config)
        if not is_active_watcher_generation(generation):
            return
        self._process_queue(root, project_id)
        queue_state = self._read_queue_locked()
        if not is_active_watcher_generation(generation):
            return
        self._emit_queue(project_id, queue_state)

    # -- queue processing -----------------------------------------------------

    def _process_queue(self, root: Path, project_id: str) -> list[FileChangeTask]:
        return self._process_queue_inner(
            root,
            project_id,
            lambda queue_state: self._emit_queue(project_id, queue_state),
            lambda tasks: self._emit_changed_batch(project_id, tasks),
        )

    def _process_queue_inner(
        self,
        root: Path,
        project_id: str,
        on_queue: Callable[[FileChangeQueue], None],
        on_changed: Callable[[list[FileChangeTask]], None],
    ) -> list[FileChangeTask]:
        changed_tasks: list[FileChangeTask] = []
        all_changed_tasks: list[FileChangeTask] = []
        processed_since_emit = 0
        emitted_processing = False

        while True:
            try:
                picked = with_queue_lock(root, lambda: _pick_pending(root, project_id))
            except RuntimeError:
                on_changed(changed_tasks)
                raise

            if picked is None:
                try:
                    queue_state = self._read_queue_locked()
                except RuntimeError:
                    on_changed(changed_tasks)
                    raise
                on_changed(changed_tasks)
                on_queue(queue_state)
                return all_changed_tasks

            task, queue_state = picked
            if not emitted_processing:
                emitted_processing = True
                on_queue(queue_state)

            meta: FileMeta | None = None
            meta_error: RuntimeError | None = None
            try:
                meta = read_meta(root, task.path)
            except RuntimeError as exc:
                meta_error = exc

            emit_after_update = False

            def update(
                task: FileChangeTask = task,
                meta: FileMeta | None = meta,
                meta_error: RuntimeError | None = meta_error,
            ) -> FileChangeQueue:
                nonlocal emit_after_update, processed_since_emit
                current_queue = read_queue(root)
                current = next((item for item in current_queue.tasks if item.id == task.id), None)
                if current is not None:
                    if (
                        current.status != STATUS_PROCESSING
                        or current.updated_at != task.updated_at
                    ):
                        # Superseded by a newer upsert while we were reading meta.
                        if current.status == STATUS_PROCESSING and current.needs_rerun:
                            current.status = STATUS_PENDING
                            current.needs_rerun = False
                            current.updated_at = now_ms()
                    else:
                        if meta_error is None:
                            write_task_meta_to_snapshot(root, task, meta)
                            if current.needs_rerun:
                                current.status = STATUS_PENDING
                                current.needs_rerun = False
                            else:
                                current.status = STATUS_DONE
                            current.error = None
                        else:
                            current.status = STATUS_FAILED
                            current.error = str(meta_error)
                            current.retry_count += 1
                        current.updated_at = now_ms()
                        # Emitted tasks keep the status captured when they were
                        # picked ("processing"), exactly like Rust's clone.
                        all_changed_tasks.append(task)
                        changed_tasks.append(task)
                        processed_since_emit += 1
                        if processed_since_emit >= QUEUE_EMIT_EVERY:
                            processed_since_emit = 0
                            emit_after_update = True
                current_queue.tasks = [
                    item for item in current_queue.tasks if item.status != STATUS_DONE
                ]
                write_queue(root, current_queue)
                return read_queue(root)

            try:
                queue_state = with_queue_lock(root, update)
            except RuntimeError:
                on_changed(changed_tasks)
                raise
            if emit_after_update:
                on_queue(queue_state)

    # -- events ---------------------------------------------------------------

    def _emit_queue(self, project_id: str, queue_state: FileChangeQueue) -> None:
        payload = {
            "projectId": project_id,
            "tasks": [task.to_dict() for task in queue_state.tasks],
        }
        self._bus.emit(EVENT_FILE_SYNC_QUEUE_UPDATED, payload)

    def _emit_changed_batch(self, project_id: str, tasks: list[FileChangeTask]) -> None:
        if not tasks:
            return
        payload = {"projectId": project_id, "tasks": [task.to_dict() for task in tasks]}
        self._bus.emit(EVENT_FILE_SYNC_CHANGED, payload)

    def _read_queue_locked(self) -> FileChangeQueue:
        return with_queue_lock(self._root, lambda: read_queue(self._root))


def _pick_pending(
    root: Path, project_id: str
) -> tuple[FileChangeTask, FileChangeQueue] | None:
    """Claim the first pending task for ``project_id`` (must run under the queue lock)."""
    queue_state = read_queue(root)
    index = next(
        (
            position
            for position, task in enumerate(queue_state.tasks)
            if task.project_id == project_id and task.status == STATUS_PENDING
        ),
        None,
    )
    if index is None:
        return None
    queue_state.tasks[index].status = STATUS_PROCESSING
    queue_state.tasks[index].updated_at = now_ms()
    task = FileChangeTask.from_dict(queue_state.tasks[index].to_dict())
    write_queue(root, queue_state)
    return task, queue_state


# --------------------------------------------------------------------------- #
# Service registry (multi-project)
# --------------------------------------------------------------------------- #

_SERVICES: dict[str, FileSyncService] = {}
_REGISTRY_LOCK = threading.Lock()
_ACTIVATION_LOCK = threading.RLock()
_ACTIVE: FileSyncService | None = None


def get_service(
    project_path: str,
    bus: EventBus | None = None,
    *,
    project_id: str = "",
) -> FileSyncService:
    """Per-project service, created on first use when a bus is supplied."""
    key = path_key(Path(project_path))
    with _REGISTRY_LOCK:
        service = _SERVICES.get(key)
        if service is not None:
            return service
        if bus is None:
            raise RuntimeError(f"no file sync service registered for '{project_path}'")
        service = FileSyncService(project_path, bus, project_id=project_id)
        _SERVICES[key] = service
        return service


def _set_active(service: FileSyncService) -> None:
    global _ACTIVE
    previous = _ACTIVE
    _ACTIVE = service
    if previous is not None and previous is not service:
        previous._teardown_watcher()


def _clear_active(service: FileSyncService) -> None:
    global _ACTIVE
    if _ACTIVE is service:
        _ACTIVE = None


def _service_for(
    project_path: str, bus: EventBus, project_id: str
) -> FileSyncService:
    return get_service(project_path, bus, project_id=project_id)


# --------------------------------------------------------------------------- #
# Rust command counterparts (synchronous; wrap with asyncio.to_thread off-loop)
# --------------------------------------------------------------------------- #


def start_project_file_watcher(
    bus: EventBus,
    project_id: str,
    project_path: str,
    source_watch_config: SourceWatchConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``start_project_file_watcher``: reset queue, rescan, process, then watch."""
    service = _service_for(project_path, bus, project_id)
    return service._start_sync(project_id, source_watch_config)


def stop_project_file_watcher() -> None:
    """``stop_project_file_watcher``: stop whichever watcher is active."""
    with _ACTIVATION_LOCK:
        service = _ACTIVE
        if service is None:
            bump_generation()
            return
        service._stop_sync()


def rescan_project_files(
    bus: EventBus,
    project_id: str,
    project_path: str,
    source_watch_config: SourceWatchConfig | Mapping[str, Any] | None = None,
    watch_roots_only: bool = False,
) -> dict[str, Any]:
    """``rescan_project_files``: full walk (or watch-root prefixes) + processing."""
    service = _service_for(project_path, bus, project_id)
    return service._scan_sync(project_id, source_watch_config, watch_roots_only)


def invalidate_project_file_snapshot_paths(
    project_path: str,
    paths: Sequence[str | Path],
) -> None:
    """``invalidate_project_file_snapshot_paths``: drop entries so files re-detect."""
    invalidate_snapshot_paths(Path(project_path), paths)


def get_file_change_queue(project_path: str) -> dict[str, Any]:
    """``get_file_change_queue``: read the queue without draining it."""
    root = Path(project_path)
    return with_queue_lock(root, lambda: read_queue(root)).to_dict()


def retry_file_change_task(
    bus: EventBus,
    project_id: str,
    project_path: str,
    task_id: str,
) -> dict[str, Any]:
    """``retry_file_change_task``: reset a task to pending, then process."""
    service = _service_for(project_path, bus, project_id)
    return service._retry_sync(task_id, project_id)


def ignore_file_change_task(
    bus: EventBus,
    project_id: str,
    project_path: str,
    task_id: str,
) -> dict[str, Any]:
    """``ignore_file_change_task``: delete the task from the queue."""
    service = _service_for(project_path, bus, project_id)
    return service._ignore_sync(task_id, project_id)


__all__ = [
    "APP_WRITE_IGNORE_MS",
    "CHANGE_CREATED",
    "CHANGE_DELETED",
    "CHANGE_MODIFIED",
    "FileChangeKind",
    "FileChangeQueue",
    "FileChangeStatus",
    "FileChangeTask",
    "FileMeta",
    "FileSnapshot",
    "FileSyncService",
    "MAX_HASH_BYTES",
    "MAX_RETRY_COUNT",
    "QUEUE_EMIT_EVERY",
    "QUEUE_FILE",
    "SNAPSHOT_FILE",
    "SourceWatchConfig",
    "SourceWatchRules",
    "STATUS_DONE",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_PROCESSING",
    "STATUS_SUPERSEDED",
    "collect_known_paths",
    "default_source_watch_config",
    "enqueue_paths",
    "enqueue_rescan_changes",
    "enqueue_rescan_changes_for_prefixes",
    "enqueue_startup_rescan_changes",
    "extension_of",
    "get_file_change_queue",
    "get_service",
    "ignore_file_change_task",
    "invalidate_project_file_snapshot_paths",
    "invalidate_snapshot_paths",
    "is_active_watcher_generation",
    "is_app_write_ignored",
    "is_content_change_event",
    "mark_app_write_path",
    "md5_file",
    "merge_kind",
    "normalize_key",
    "normalize_rel_path",
    "normalize_source_watch_config",
    "path_key",
    "read_meta",
    "read_meta_fast",
    "read_queue",
    "read_snapshot",
    "rescan_project_files",
    "reset_processing_tasks",
    "retry_file_change_task",
    "should_watch_rel",
    "start_project_file_watcher",
    "stop_project_file_watcher",
    "sync_snapshot_paths",
    "upsert_task",
    "wildcard_match",
    "with_queue_lock",
    "write_queue",
    "write_snapshot",
]
