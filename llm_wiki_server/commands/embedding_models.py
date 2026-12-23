"""Model status + one-click download for local embedding models.

Mirrors :mod:`llm_wiki_server.commands.pdf_models`:

* a marker file (``<app-data>/embedding-models.json``) records finished
  downloads so checking readiness never scans multi-gigabyte directories;
* weights live in ``<app-data>/embedding-models/<model_id>`` and are loaded by
  :mod:`llm_wiki_server.commands.local_embedding` straight from there;
* downloads run in a background thread and are polled by the settings page;
* the ``official`` / ``cn-mirror`` source is applied via
  :func:`llm_wiki_server.commands.model_sources.apply_download_env`.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import local_embedding
from .model_sources import MODEL_SOURCES, apply_download_env

logger = logging.getLogger(__name__)

MODEL_IDS = local_embedding.MODEL_IDS


@dataclass
class DownloadTask:
    """Live state of one embedding-model download."""

    model_id: str
    source: str = "official"
    state: str = "pending"  # pending | running | done | failed | cancelled
    percent: int = 0
    message: str = ""
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    transition_lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> dict[str, Any]:
        return {
            "model": self.model_id,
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

#: Serialise heavy weight downloads (GB-scale) with the PDF engines too.
try:  # pragma: no cover - import cycle guard
    from .pdf_models import _HEAVY_DOWNLOAD_LOCK as _SHARED_HEAVY_LOCK
except Exception:  # pragma: no cover
    _SHARED_HEAVY_LOCK = None
_HEAVY_DOWNLOAD_LOCK = _SHARED_HEAVY_LOCK or threading.Lock()


class _DownloadCancelled(RuntimeError):
    pass


def get_task(model_id: str) -> DownloadTask | None:
    with _TASK_LOCK:
        return _TASKS.get(model_id)


def _update(task: DownloadTask, **fields: Any) -> None:
    with _TASK_LOCK:
        for key, value in fields.items():
            setattr(task, key, value)


class _ProgressTracker:
    """Aggregate tqdm progress across huggingface_hub's per-file bars."""

    def __init__(self, task: DownloadTask) -> None:
        self._task = task
        self._lock = threading.Lock()
        self._bars: dict[int, tuple[float, float]] = {}

    def record(self, bar_id: int, n: float, total: float) -> None:
        if self._task.cancel_event.is_set():
            raise _DownloadCancelled("cancelled")
        with self._lock:
            self._bars[bar_id] = (max(0.0, n), max(0.0, total))
            done = sum(item[0] for item in self._bars.values())
            total_all = sum(item[1] for item in self._bars.values())
            percent = 0
            if total_all > 0:
                percent = min(99, max(1, int(done / total_all * 100)))
            self._task.percent = max(self._task.percent, percent)
            self._task.message = (
                f"Downloading {self._task.model_id}... ({self._task.percent}%)"
            )


def _make_tqdm_class(tracker: _ProgressTracker) -> type | None:
    try:
        from tqdm.auto import tqdm as base_tqdm
    except Exception:  # pragma: no cover - tqdm ships with huggingface_hub
        return None

    class _ProgressTqdm(base_tqdm):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("disable", True)
            super().__init__(*args, **kwargs)
            tracker.record(id(self), float(self.n), float(self.total or 0))

        def update(self, n: float | None = 1) -> bool | None:
            if n is None:
                n = 1
            result = super().update(n)
            if self.disable and self.total:
                self.n = min(float(self.total), float(self.n) + float(n))
            tracker.record(id(self), float(self.n), float(self.total or 0))
            return result

    return _ProgressTqdm


def _download_worker(task: DownloadTask) -> None:
    _update(task, state="running", percent=1, message=f"Starting download of {task.model_id}...")
    tracker = _ProgressTracker(task)
    try:
        spec = local_embedding.get_model_spec(task.model_id)
    except local_embedding.LocalEmbeddingError as err:
        _update(task, state="failed", error=str(err), finished_at=time.time())
        return
    try:
        from huggingface_hub import snapshot_download
    except ImportError as err:  # pragma: no cover - dependency of transformers
        _update(
            task,
            state="failed",
            error=f"huggingface_hub is not installed: {err}",
            finished_at=time.time(),
        )
        return

    target_dir = local_embedding.model_dir(task.model_id)
    temporary_dir: Path | None = None
    backup_dir: Path | None = None
    tqdm_class = _make_tqdm_class(tracker)
    try:
        models_root = local_embedding.models_root_dir()
        models_root.mkdir(parents=True, exist_ok=True)
        temporary_dir = Path(tempfile.mkdtemp(
            prefix=f".{task.model_id}.download-",
            dir=str(models_root),
        ))
        with _HEAVY_DOWNLOAD_LOCK, apply_download_env(task.source):
            if task.cancel_event.is_set():
                raise _DownloadCancelled("cancelled")
            kwargs: dict[str, Any] = {
                "repo_id": spec.repo_id,
                "local_dir": str(temporary_dir),
            }
            if tqdm_class is not None:
                kwargs["tqdm_class"] = tqdm_class
            try:
                snapshot_download(**kwargs)
            except TypeError:
                # Older huggingface_hub without tqdm_class support.
                kwargs.pop("tqdm_class", None)
                snapshot_download(**kwargs)
            with task.transition_lock:
                if task.cancel_event.is_set():
                    raise _DownloadCancelled("cancelled")
                with local_embedding.MODEL_FILES_LOCK:
                    if target_dir.exists():
                        backup_dir = target_dir.with_name(
                            f".{target_dir.name}.previous-{task.started_at:.6f}"
                        )
                        if backup_dir.exists():
                            shutil.rmtree(backup_dir, ignore_errors=True)
                        target_dir.replace(backup_dir)
                    try:
                        temporary_dir.replace(target_dir)
                    except Exception:
                        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                            backup_dir.replace(target_dir)
                            backup_dir = None
                        raise
                    if backup_dir is not None:
                        shutil.rmtree(backup_dir, ignore_errors=True)
                        backup_dir = None
                    local_embedding.mark_model_ready(task.model_id, True)
                    _update(
                        task,
                        state="done",
                        percent=100,
                        message="The model is ready.",
                        finished_at=time.time(),
                    )
                return
    except _DownloadCancelled:
        if temporary_dir is not None:
            shutil.rmtree(temporary_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            backup_dir.replace(target_dir)
        _update(
            task,
            state="cancelled",
            error="The model download was cancelled",
            finished_at=time.time(),
        )
        return
    except Exception as err:  # noqa: BLE001 - a background thread must not die silently
        if temporary_dir is not None:
            shutil.rmtree(temporary_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            backup_dir.replace(target_dir)
        if task.cancel_event.is_set():
            _update(
                task,
                state="cancelled",
                error="The model download was cancelled",
                finished_at=time.time(),
            )
            return
        _update(task, state="failed", error=str(err), finished_at=time.time())
        logger.warning("[embedding-models] %s download failed: %s", task.model_id, err)
        return



def start_download(model_id: str, source: str = "cn-mirror") -> dict[str, Any]:
    """Start a background model download; returns the initial snapshot.

    The default source is the China mirror (design D4); the UI always passes
    an explicit value.
    """
    local_embedding.get_model_spec(model_id)
    normalised = source if source in MODEL_SOURCES else "cn-mirror"
    with _TASK_LOCK:
        existing = _TASKS.get(model_id)
        if existing is not None and existing.state in ("pending", "running"):
            raise local_embedding.LocalEmbeddingError(
                f"A download for the '{model_id}' model is already running"
            )
        task = DownloadTask(model_id=model_id, source=normalised)
        _TASKS[model_id] = task
    thread = threading.Thread(
        target=_download_worker,
        args=(task,),
        name=f"embedding-model-download-{model_id}",
        daemon=True,
    )
    thread.start()
    return task.snapshot()


def cancel_download(model_id: str) -> dict[str, Any]:
    local_embedding.get_model_spec(model_id)
    task = get_task(model_id)
    if task is None:
        raise local_embedding.LocalEmbeddingError(
            f"No model download is running for the '{model_id}' model"
        )
    with task.transition_lock:
        if task.state not in ("pending", "running"):
            return task.snapshot()
        task.cancel_event.set()
        _update(task, message="Cancelling the model download...")
        return task.snapshot()


def model_status(model_id: str) -> dict[str, Any]:
    spec = local_embedding.get_model_spec(model_id)
    task = get_task(model_id)
    downloading = bool(task and task.state in ("pending", "running"))
    installed = local_embedding.is_model_installed(model_id)
    payload: dict[str, Any] = {
        "id": spec.id,
        "spec": local_embedding.model_spec_dict(spec),
        "installed": installed,
        "modelsReady": installed,
        "downloading": downloading,
        "percent": task.percent if task else 0,
        "message": task.message if task else "",
        "error": (task.error if task and task.state == "failed" else ""),
        "download": task.snapshot() if task else None,
    }
    return payload


def all_model_status() -> dict[str, Any]:
    models = [model_status(model_id) for model_id in MODEL_IDS]
    return {
        "models": models,
        "modelIds": list(MODEL_IDS),
        "sources": list(MODEL_SOURCES),
        "defaultModel": local_embedding.DEFAULT_MODEL_ID,
    }


__all__ = [
    "DownloadTask",
    "MODEL_IDS",
    "all_model_status",
    "cancel_download",
    "get_task",
    "model_status",
    "start_download",
]
