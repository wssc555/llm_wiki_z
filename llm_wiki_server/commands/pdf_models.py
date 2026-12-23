"""Model status + one-click download for the PDF engines.

Four engines need model weights on disk (Docling, Marker, PaddleOCR and
pdfmux' ``[tables]`` extra). This module owns everything around them:

* **Where the files live** — the engines' official cache directories, plus a
  Docling artifacts directory we control so an offline copy is a single
  directory move.
* **Whether they are ready** — a small marker file
  (``<app-data>/pdf-engine-models.json``) is written after a successful
  download. Checking a marker file is instant; scanning a multi-gigabyte
  cache directory on every settings-page render is not.
* **Downloading them** — runs as a background thread so the HTTP event loop
  stays responsive. Progress is polled by the settings page.

The mirror selection (official source vs. the Chinese mirror) is applied by
:mod:`llm_wiki_server.commands.pdf_parse` and never mutates the global
environment permanently.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pdf_parse import (
    MODEL_ENGINE_IDS,
    PdfEngineError,
    get_adapter,
)

logger = logging.getLogger(__name__)

#: Name of the marker file inside the app-data directory.
MODELS_MARKER_FILENAME = "pdf-engine-models.json"

#: Sub-directory of the app-data directory that holds the Docling artifacts.
MODELS_DIR_NAME = "pdf-engine-models"

#: Download sources accepted by :func:`start_download`.
MODEL_SOURCES = ("official", "cn-mirror")


# ── paths ────────────────────────────────────────────────────────────────


def _app_data_dir() -> Path | None:
    """The app-data directory, resolved like :mod:`llm_wiki_server.config`."""
    from .. import config

    settings = config.default_app_data_dir()
    if settings is None:
        return None
    return settings


def models_marker_path() -> Path:
    """Path of the marker file recording which engines have their models."""
    override = os.environ.get("LLM_WIKI_DATA_DIR")
    base = Path(override) if override else None
    if base is None:
        base = _app_data_dir()
    if base is None:
        base = Path.home() / ".llm-wiki"
    return base / MODELS_MARKER_FILENAME


def models_root_dir() -> Path:
    """Directory that holds the engine model artifacts we manage."""
    return models_marker_path().parent / MODELS_DIR_NAME


def docling_artifacts_dir() -> Path:
    """Directory the Docling models are downloaded into."""
    override = os.environ.get("DOCLING_ARTIFACTS_PATH")
    if override:
        return Path(override)
    return models_root_dir() / "docling"


def read_models_marker(path: Path | None = None) -> dict[str, Any]:
    """Read the marker file; a missing or broken file reads as empty."""
    target = path or models_marker_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def write_models_marker(data: dict[str, Any], path: Path | None = None) -> None:
    """Persist the marker file."""
    target = path or models_marker_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as err:
        logger.warning("[pdf-models] could not write the marker file: %s", err)


def mark_engine_ready(engine_id: str, ready: bool = True) -> None:
    """Record that ``engine_id`` has (or no longer has) its models."""
    path = models_marker_path()
    marker = read_models_marker(path)
    marker[engine_id] = bool(ready)
    write_models_marker(marker, path)


# ── download task state ──────────────────────────────────────────────────


@dataclass
class DownloadTask:
    """Live state of one model download."""

    engine_id: str
    source: str = "official"
    state: str = "pending"  # pending | running | done | failed | cancelled
    percent: int = 0
    message: str = ""
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def snapshot(self) -> dict[str, Any]:
        return {
            "engine": self.engine_id,
            "source": self.source,
            "state": self.state,
            "percent": self.percent,
            "message": self.message,
            "error": self.error,
            "startedAt": int(self.started_at * 1000),
            "finishedAt": int(self.finished_at * 1000) if self.finished_at else None,
        }


_TASKS: dict[str, DownloadTask] = {}
_TASK_LOCK = threading.Lock()

#: Model downloads are serialised — two multi-gigabyte downloads at once would
#: saturate the disk and the network for no benefit.
_HEAVY_DOWNLOAD_LOCK = threading.Lock()


def get_task(engine_id: str) -> DownloadTask | None:
    with _TASK_LOCK:
        return _TASKS.get(engine_id)


def _set_task(task: DownloadTask) -> None:
    with _TASK_LOCK:
        _TASKS[task.engine_id] = task


def _update(task: DownloadTask, **fields: Any) -> None:
    with _TASK_LOCK:
        for key, value in fields.items():
            setattr(task, key, value)


def _download_worker(task: DownloadTask) -> None:
    """Background worker: download the models, then record the result."""
    adapter = get_adapter(task.engine_id)
    _update(task, state="running", percent=1, message="Starting the model download...")

    def progress(message: str) -> None:
        if task.cancel_event.is_set():
            raise PdfEngineError("The model download was cancelled")
        percent = _estimate_percent(message)
        _update(task, message=message, percent=max(task.percent, percent))

    try:
        with _HEAVY_DOWNLOAD_LOCK:
            adapter.download_models(progress, source=task.source, cancel_event=task.cancel_event)
    except PdfEngineError as err:
        if task.cancel_event.is_set():
            _update(
                task,
                state="cancelled",
                error="The model download was cancelled",
                finished_at=time.time(),
            )
        else:
            _update(task, state="failed", error=str(err), finished_at=time.time())
        logger.warning("[pdf-models] %s model download failed: %s", task.engine_id, err)
        return
    except Exception as err:  # noqa: BLE001 - a background thread must not die silently
        _update(task, state="failed", error=str(err), finished_at=time.time())
        logger.exception("[pdf-models] %s model download crashed", task.engine_id)
        return

    mark_engine_ready(task.engine_id, True)
    _update(
        task,
        state="done",
        percent=100,
        message="The models are ready.",
        finished_at=time.time(),
    )


#: Matches the percentage some downloaders print in their progress lines.
_PERCENT_PATTERN = re.compile(r"(\d{1,3})(?:\.\d+)?\s*%")


def _estimate_percent(message: str) -> int:
    """Best-effort progress percentage parsed out of a download log line."""
    match = _PERCENT_PATTERN.search(message)
    if not match:
        return 0
    return max(0, min(99, int(match.group(1))))


def start_download(engine_id: str, source: str = "official") -> dict[str, Any]:
    """Kick off a model download in the background.

    Returns the initial task snapshot. Raises when the engine is unknown,
    does not need models, or a download is already running for it.
    """
    adapter = get_adapter(engine_id)
    if not adapter.requires_models:
        raise PdfEngineError(f"The {engine_id} engine does not need any models")
    normalised = source if source in MODEL_SOURCES else "official"

    with _TASK_LOCK:
        existing = _TASKS.get(engine_id)
        if existing is not None and existing.state in ("pending", "running"):
            raise PdfEngineError(
                f"A model download for the {engine_id} engine is already running"
            )
        task = DownloadTask(engine_id=engine_id, source=normalised)
        _TASKS[engine_id] = task

    thread = threading.Thread(
        target=_download_worker,
        args=(task,),
        name=f"pdf-model-download-{engine_id}",
        daemon=True,
    )
    thread.start()
    return task.snapshot()


def cancel_download(engine_id: str) -> dict[str, Any]:
    """Ask a running download to stop."""
    task = get_task(engine_id)
    if task is None:
        raise PdfEngineError(f"No model download is running for the {engine_id} engine")
    if task.state not in ("pending", "running"):
        return task.snapshot()
    task.cancel_event.set()
    _update(task, message="Cancelling the model download...")
    return task.snapshot()


# ── status ───────────────────────────────────────────────────────────────


def engine_status(engine_id: str) -> dict[str, Any]:
    """Status of one engine: availability + model readiness + download state."""
    adapter = get_adapter(engine_id)
    task = get_task(engine_id)
    downloading = bool(task and task.state in ("pending", "running"))
    models_ready = adapter.models_ready()
    from .pdf_parse import _engine_model_urls

    return {
        "id": adapter.id,
        "available": adapter.is_available(),
        "requiresModels": adapter.requires_models,
        "modelsReady": models_ready,
        "downloading": downloading,
        "download": task.snapshot() if task else None,
        "error": (task.error if task and task.state == "failed" else ""),
        "modelUrls": _engine_model_urls(adapter.id),
    }


def all_engine_status() -> dict[str, Any]:
    """Status of every engine plus the engines that need models."""
    from .pdf_parse import list_adapters

    engines = [engine_status(adapter.id) for adapter in list_adapters()]
    return {
        "engines": engines,
        "modelEngines": list(MODEL_ENGINE_IDS),
        "sources": list(MODEL_SOURCES),
    }
