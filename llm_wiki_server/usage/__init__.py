"""LLM usage logging: capture, persistence, metrics and API surface.

Public entry points used by the three hooks and the HTTP layer:

* :func:`configure_usage` — create the store/recorder singleton from settings;
* :func:`record_event` — enqueue an event (no-op when logging is unconfigured);
* :func:`get_recorder` / :func:`get_store` — accessors for API + hooks;
* :func:`reset_usage` — close and forget the singleton (tests/shutdown).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from pathlib import Path

from .inflight import (
    begin_inflight_request,
    end_inflight_request,
    inflight_request_count,
    reset_inflight_requests,
)
from .recorder import UsageEvent, UsageRecorder, build_row
from .schema import (
    DEFAULT_RETENTION_DAYS,
    USAGE_DB_FILENAME,
    UsageStore,
)

logger = logging.getLogger(__name__)

#: Retention sweep cadence: startup cleanup runs once in ``configure_usage``;
#: this loop repeats it daily while the server stays up (design doc §4.5).
CLEANUP_INTERVAL_S = 24 * 3600

_lock = threading.Lock()
_store: UsageStore | None = None
_recorder: UsageRecorder | None = None
_configured_path: Path | None = None
_retention_days: int = DEFAULT_RETENTION_DAYS
_daily_cleanup_task: asyncio.Task[None] | None = None


def resolve_usage_db_path(settings: object) -> Path | None:
    """Resolve ``{app_data_dir}/usage.sqlite3``; ``None`` when no data dir."""
    data_dir = None
    if settings is not None:
        app_data_dir = getattr(settings, "app_data_dir", None)
        if callable(app_data_dir):
            try:
                data_dir = app_data_dir()
            except Exception:  # noqa: BLE001
                data_dir = None
        if data_dir is None:
            data_dir = getattr(settings, "data_dir", None)
    if data_dir is None:
        from .. import config

        data_dir = config.default_app_data_dir()
    if data_dir is None:
        return None
    if not isinstance(data_dir, (str, Path)):
        return None
    return Path(data_dir) / USAGE_DB_FILENAME


def configure_usage(settings: object) -> UsageRecorder | None:
    """Initialize (or reuse) the global usage store + recorder."""
    global _store, _recorder, _configured_path
    path = resolve_usage_db_path(settings)
    if path is None:
        return None
    with _lock:
        if _recorder is not None and _configured_path == path and _store is not None:
            return _recorder
        old_store = _store
        try:
            store = UsageStore(path)
        except Exception:  # noqa: BLE001 - never fatal on startup
            logger.exception("[usage] failed to open usage database at %s", path)
            _store = None
            _recorder = None
            _configured_path = None
            return None
        try:
            removed = store.cleanup_expired(retention_days=_retention_days)
            if removed:
                logger.info("[usage] cleaned %d expired usage rows", removed)
        except Exception:  # noqa: BLE001
            logger.exception("[usage] retention cleanup failed")
        _store = store
        _recorder = UsageRecorder(store)
        _configured_path = path
        if old_store is not None:
            with contextlib.suppress(Exception):
                old_store.close()
        return _recorder


def get_recorder() -> UsageRecorder | None:
    return _recorder


def get_store() -> UsageStore | None:
    return _store


def record_event(event: UsageEvent) -> None:
    """Enqueue an event; silently ignored when usage logging is unavailable."""
    recorder = _recorder
    if recorder is None:
        return
    try:
        recorder.record(event)
    except Exception:  # noqa: BLE001 - must never affect the LLM call path
        logger.exception("[usage] failed to record usage event")


async def _daily_cleanup_loop() -> None:
    """Re-run retention cleanup once per day until cancelled."""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_S)
        store = _store
        if store is None:
            continue
        try:
            removed = await asyncio.to_thread(
                store.cleanup_expired, retention_days=_retention_days
            )
            if removed:
                logger.info(
                    "[usage] daily cleanup removed %d expired usage rows", removed
                )
        except Exception:  # noqa: BLE001 - cleanup must never crash the app
            logger.exception("[usage] daily retention cleanup failed")


async def start_usage() -> None:
    global _daily_cleanup_task
    recorder = _recorder
    if recorder is not None:
        try:
            await recorder.start()
        except Exception:  # noqa: BLE001
            logger.exception("[usage] failed to start recorder")
    if _store is not None and (_daily_cleanup_task is None or _daily_cleanup_task.done()):
        _daily_cleanup_task = asyncio.create_task(
            _daily_cleanup_loop(), name="usage-retention-cleanup"
        )


async def stop_usage() -> None:
    global _daily_cleanup_task
    task = _daily_cleanup_task
    _daily_cleanup_task = None
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    recorder = _recorder
    if recorder is None:
        return
    try:
        await recorder.stop()
    except Exception:  # noqa: BLE001
        logger.exception("[usage] failed to stop recorder")


def reset_usage() -> None:
    """Close the store and clear the singleton (tests / shutdown)."""
    global _store, _recorder, _configured_path, _daily_cleanup_task
    reset_inflight_requests()
    with _lock:
        store = _store
        task = _daily_cleanup_task
        _store = None
        _recorder = None
        _configured_path = None
        _daily_cleanup_task = None
    if task is not None:
        with contextlib.suppress(Exception):
            task.cancel()
    if store is not None:
        with contextlib.suppress(Exception):
            store.close()


__all__ = [
    "UsageEvent",
    "begin_inflight_request",
    "end_inflight_request",
    "inflight_request_count",
    "UsageRecorder",
    "UsageStore",
    "build_row",
    "configure_usage",
    "get_recorder",
    "get_store",
    "record_event",
    "reset_usage",
    "resolve_usage_db_path",
    "start_usage",
    "stop_usage",
]
