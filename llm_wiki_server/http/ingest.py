"""Control-plane endpoints for the headless Node ingest worker.

Project-scoped paths use ``{project_id:path}`` so ids that contain slashes
(absolute project paths, percent-encoded by the browser) match before
``api.router``'s wildcard dispatcher. Worker-internal routes are exempt from
standard token auth by ``http/app.py`` and enforce the per-instance internal
credential in ``ingest_worker.IngestWorkerManager.authorize`` instead.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import config, ingest_leases, ingest_worker, projects
from ..errors import ApiError
from ..events import EVENT_SCHEDULED_IMPORT_STATUS, EventBus
from ..ingest_inbox import IngestInbox
from ..process_locks import file_lock
from .body import read_body_limited

router = APIRouter()

API_PREFIX = "/api/v1"
SCHEDULED_CONFIG_FILE = ".llm-wiki/scheduled-import.json"
SCHEDULED_STATUS_FILE = ".llm-wiki/scheduled-import-status.json"
QUEUE_FILE = ".llm-wiki/ingest-queue.json"
CONFIG_REVISION_FILE = "ingest-config-revision.json"


def _validate_command(command: dict[str, Any]) -> None:
    kind = command.get("type")
    if not isinstance(kind, str):
        raise ApiError(400, "Invalid ingest command or payload")
    empty_commands = {"cancelAll", "retryAllFailed", "clearCompleted", "clearHeld", "pause", "resume"}
    if kind in empty_commands:
        return
    if kind == "enqueue":
        tasks = command.get("tasks")
        if isinstance(tasks, list) and all(
            isinstance(task, dict)
            and task.get("kind") in {"ingest", "review-rebuild", "dedup-merge"}
            and isinstance(task.get("payload"), dict)
            and (task.get("id") is None or isinstance(task.get("id"), str))
            for task in tasks
        ):
            return
    elif kind in {"cancel", "retry", "remove"}:
        ids = command.get("taskIds")
        if isinstance(ids, list) and all(isinstance(value, str) and value for value in ids):
            return
    elif kind in {"reingest", "move"}:
        if isinstance(command.get("taskId"), str) and command["taskId"]:
            index = command.get("toIndex")
            if kind == "reingest" or (type(index) is int and index >= 0):
                return
    elif kind in {"setLimit", "reloadConfig"}:
        value = command.get("n" if kind == "setLimit" else "configRevision")
        if type(value) is int and value >= (1 if kind == "setLimit" else 0):
            return
    raise ApiError(400, "Invalid ingest command or payload")


def _scheduled_config(settings: config.Settings, project: dict[str, Any]) -> dict[str, Any]:
    persisted = _read_json_file(Path(project["path"]) / SCHEDULED_CONFIG_FILE)
    if persisted is not None:
        return persisted
    state = config.load_app_state(settings) or {}
    normalized = str(project["path"]).replace("\\", "/").rstrip("/")
    legacy = state.get(f"scheduledImportConfig:{normalized}")
    if not isinstance(legacy, dict) and project.get("current"):
        legacy = state.get("scheduledImportConfig")
    return legacy if isinstance(legacy, dict) else {
        "enabled": False, "path": "", "interval": 5, "lastScan": None,
    }


def _persist_scheduled_status(request: Request, body: dict[str, Any]) -> None:
    if body.get("name") != EVENT_SCHEDULED_IMPORT_STATUS:
        return
    payload = body["payload"]
    project = _resolve_project(request, str(payload.get("projectId") or ""))
    status = payload.get("status", payload)
    if not isinstance(status, dict):
        raise ApiError(400, "scheduled import status must be an object")
    _atomic_write_json(Path(project["path"]) / SCHEDULED_STATUS_FILE, status)


def _read_queue_file(path: Path) -> dict[str, Any] | list[Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, (dict, list)) else None


def _mutation_project(request: Request) -> Path | None:
    """Locate the project for a server-mediated filesystem or project mutation."""
    path = request.url.path
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    # `/file-sync/` control endpoints run a synchronous whole-project rescan
    # inside the response; holding the project lease for their duration would
    # fence every ingest-task start behind the WebUI refresh path. Their file
    # writes go through the same unfenced engine thread as background watching.
    if any(segment in path for segment in ("/ingest/", "/scheduled-import/", "/file-sync/")):
        return None
    registry = projects.load_projects(_settings(request))
    if path.startswith(f"{API_PREFIX}/fs"):
        target = request.query_params.get("path")
        if path.endswith(("/dir", "/copy")):
            # JSON targets are parsed by protect_project_write before this helper.
            target = getattr(request.state, "fs_write_target", None)
        if not target:
            return None
        candidate = Path(target).resolve(strict=False)
        for project in sorted(registry, key=lambda item: len(item["path"]), reverse=True):
            root = Path(project["path"]).resolve(strict=False)
            if candidate.is_relative_to(root):
                return root
        return None
    prefix = f"{API_PREFIX}/projects/"
    if path.startswith(prefix):
        tail = path[len(prefix):]
        for project in registry:
            aliases = [project["id"], project["path"]]
            if project.get("current"):
                aliases.append("current")
            if any(tail.startswith(alias + "/") for alias in aliases):
                return Path(project["path"])
    return None


async def protect_project_write(request: Request, call_next):
    """Hold a renewable lease until the response stream finishes (including chat)."""
    if request.url.path.endswith(("/fs/dir", "/fs/copy")) and request.method == "POST":
        try:
            raw = await read_body_limited(request)
            body = json.loads(raw) if raw else None
            if isinstance(body, dict):
                request.state.fs_write_target = body.get("destination", body.get("path"))
        except (ValueError, UnicodeError):
            pass  # The route returns the usual malformed-body error.
    root = _mutation_project(request)
    if root is None:
        return await call_next(request)
    supplied = request.headers.get("x-llm-wiki-lease") if worker_token_valid(request) else None
    if supplied and not ingest_leases.held_by_other(root, supplied):
        # An expired or removed lease cannot authorize writes after another owner.
        if await asyncio.to_thread(ingest_leases.renew, root, supplied):
            request.state.project_write_token = supplied
            context = ingest_leases.write_token.set(supplied)
            project_context = ingest_leases.write_project.set(root)
            try:
                return await call_next(request)
            finally:
                ingest_leases.write_token.reset(context)
                ingest_leases.write_project.reset(project_context)
        raise ApiError(409, "project lease has expired")
    holder = f"http:{uuid.uuid4().hex}"
    token = await asyncio.to_thread(ingest_leases.acquire, root, holder=holder)
    request.state.project_write_token = token
    context = ingest_leases.write_token.set(token)
    project_context = ingest_leases.write_project.set(root)

    async def keep_alive() -> None:
        while True:
            await asyncio.sleep(10)
            if not await asyncio.to_thread(ingest_leases.renew, root, token):
                return

    heartbeat = asyncio.create_task(keep_alive())

    async def release() -> None:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
        await asyncio.to_thread(ingest_leases.release, root, token)

    try:
        response = await call_next(request)
    except BaseException:
        await asyncio.shield(release())
        raise
    finally:
        ingest_leases.write_token.reset(context)
        ingest_leases.write_project.reset(project_context)
    original = response.body_iterator

    async def stream():
        try:
            async for chunk in original:
                yield chunk
        finally:
            await asyncio.shield(release())

    response.body_iterator = stream()
    return response


def _settings(request: Request) -> config.Settings:
    return request.app.state.settings


def _bus(request: Request) -> EventBus:
    return request.app.state.events


def _manager(request: Request) -> ingest_worker.IngestWorkerManager:
    return request.app.state.ingest_worker


def _ok(body: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"ok": True, **body})


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await read_body_limited(request)
    try:
        data = json.loads(raw) if raw else {}
    except Exception as err:  # noqa: BLE001 - bad client JSON is a 400
        raise ApiError(400, f"Invalid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ApiError(400, "JSON body must be an object")
    return data


def _resolve_project(request: Request, project_id: str) -> dict[str, Any]:
    try:
        return projects.resolve_project(_settings(request), project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err


# Command-arrival notification for the ingest worker's idle backoff. The
# version is authoritative (a missed wake only delays until the next
# compensation poll); pending futures are just a cheap way to block one
# waiter, created per call so they always bind to the running loop.
_inbox_notify_version = 0
_inbox_notify_waiters: set[asyncio.Future[Any]] = set()


def _bump_inbox_notify() -> int:
    global _inbox_notify_version
    _inbox_notify_version += 1
    for waiter in _inbox_notify_waiters:
        if not waiter.done():
            waiter.set_result(None)
    return _inbox_notify_version


async def _wait_inbox_notify(since: int, wait_seconds: float) -> int:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        if _inbox_notify_version > since:
            return _inbox_notify_version
        remaining = deadline - loop.time()
        if remaining <= 0:
            return _inbox_notify_version
        future = loop.create_future()
        _inbox_notify_waiters.add(future)
        try:
            await asyncio.wait_for(future, timeout=remaining)
        except asyncio.TimeoutError:
            pass
        finally:
            _inbox_notify_waiters.discard(future)


def _inbox(project: dict[str, Any]) -> IngestInbox:
    return IngestInbox(Path(project["path"]))


def worker_token_valid(request: Request) -> bool:
    """True when the request carries a valid current-generation worker token."""
    manager = getattr(request.app.state, "ingest_worker", None)
    if manager is None:
        return False
    auth = request.headers.get("authorization", "")
    token = request.headers.get("x-llm-wiki-worker-token")
    if token is None and auth.startswith("Bearer "):
        token = auth[7:]
    return manager.authorize(
        token,
        request.headers.get("x-llm-wiki-worker-instance"),
        request.headers.get("x-llm-wiki-worker-generation"),
    )


def assert_not_lease_blocked(request: Request, target: Path) -> None:
    """Reject non-worker writes while the target project has an active lease."""
    token = getattr(request.state, "project_write_token", None) or request.headers.get("x-llm-wiki-lease")
    for project in projects.load_projects(getattr(request.app.state, "settings", None)):
        root = Path(project["path"])
        try:
            relative = target.resolve(strict=False).relative_to(root.resolve(strict=False))
        except ValueError:
            continue
        if (relative.as_posix().startswith(".llm-wiki/ingest-queue.json")
                and not worker_token_valid(request)):
            raise ApiError(409, "Queue snapshots are owned by the ingest worker; submit a command")
        if ingest_leases.held_by_other(root, token):
            raise ApiError(409, "project is currently locked by the ingest worker")
        return


def _authorize_worker(
    request: Request, body: dict[str, Any] | None = None, *, allow_shutdown: bool = False
) -> None:
    payload = body or {}
    token = request.headers.get("x-llm-wiki-worker-token")
    if not token:
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not _manager(request).authorize(
        token,
        payload.get("instanceId") or request.headers.get("x-llm-wiki-worker-instance"),
        payload.get("generation") or request.headers.get("x-llm-wiki-worker-generation"),
        allow_shutdown=allow_shutdown,
    ):
        raise ApiError(401, "Invalid worker credential or stale instance")


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with open(tmp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def bump_config_revision(settings: config.Settings) -> int:
    """Increment the global LLM/config revision when persisted state changes."""
    path = None if settings.data_dir is None else settings.data_dir / CONFIG_REVISION_FILE
    if path is None:
        return 1
    with file_lock(path.parent / "ingest-config.lock"):
        current = _read_json_file(path) or {"revision": 0}
        revision = int(current.get("revision", 0)) + 1
        _atomic_write_json(path, {"revision": revision, "ts": time.time()})
    return revision


def current_config_revision(settings: config.Settings) -> int:
    path = None if settings.data_dir is None else settings.data_dir / CONFIG_REVISION_FILE
    if path is None:
        return 0
    current = _read_json_file(path)
    return int(current.get("revision", 0)) if current else 0


# ── Global worker status / internal session ───────────────────────────────


@router.get(f"{API_PREFIX}/ingest/status")
async def ingest_status(request: Request) -> JSONResponse:
    status = _manager(request).status()
    status["configRevision"] = current_config_revision(_settings(request))
    return _ok({"status": status})


@router.get(f"{API_PREFIX}/ingest/config")
async def worker_config(request: Request) -> JSONResponse:
    _authorize_worker(request)
    settings = _settings(request)
    def read_config() -> tuple[dict[str, Any], int]:
        if settings.data_dir is None:
            return config.load_app_state(settings) or {}, 0
        with file_lock(settings.data_dir / "ingest-config.lock"):
            return config.load_app_state(settings) or {}, current_config_revision(settings)
    state, revision = await asyncio.to_thread(read_config)
    return _ok(
        {
            "state": state,
            "configRevision": revision,
            "shutdown": _manager(request).status().get("shutdown", False),
        }
    )


@router.get(f"{API_PREFIX}/ingest/worker/session")
async def worker_session(request: Request) -> JSONResponse:
    _authorize_worker(request, allow_shutdown=True)
    return _ok({"ok": True, "shutdown": _manager(request).status().get("shutdown", False)})


@router.post(f"{API_PREFIX}/ingest/worker/heartbeat")
async def worker_heartbeat(request: Request) -> JSONResponse:
    body = await _json_body(request)
    _authorize_worker(request, body)
    return _ok(_manager(request).heartbeat(body))


@router.post(f"{API_PREFIX}/ingest/worker-events")
async def worker_events_relay(request: Request) -> JSONResponse:
    body = await _json_body(request)
    _authorize_worker(request, body)
    result = _manager(request).relay_event(body)
    if not result.get("ok"):
        raise ApiError(400, str(result.get("error", "invalid worker event")))
    _persist_scheduled_status(request, body)
    return _ok(result)


# ── Project-scoped queue & commands ───────────────────────────────────────


@router.get(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/queue")
async def ingest_queue_snapshot(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    path = Path(project["path"]) / QUEUE_FILE
    data = _read_queue_file(path)
    if data is None:
        backup = _read_queue_file(path.with_name(path.name + ".bak"))
        if backup is not None:
            return _ok({"queue": backup, "recovered": True})
        if path.exists() or list(path.parent.glob(path.name + ".corrupt-*")):
            raise ApiError(409, "Queue snapshot is corrupt; project processing is halted")
        return _ok({"queue": {"revision": 0, "tasks": []}, "missing": True})
    return _ok({"queue": data})


@router.get(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/traces")
async def ingest_trace_snapshots(request: Request, project_id: str) -> JSONResponse:
    """Latest full trace snapshots for session rehydration after a page refresh."""
    project = _resolve_project(request, project_id)
    return _ok({"traces": _manager(request).trace_snapshots(project["id"])})


@router.post(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/commands")
async def ingest_post_command(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    nested_command = body.get("command")
    command = nested_command if isinstance(nested_command, dict) else body
    key = body.get("idempotencyKey") or command.get("idempotencyKey")
    if not isinstance(key, str) or not key:
        key = uuid.uuid4().hex
    command = {k: v for k, v in command.items() if k != "idempotencyKey"}
    _validate_command(command)
    try:
        result = await asyncio.to_thread(
            _inbox(project).append, command, key
        )
    except RuntimeError as err:
        raise ApiError(409, str(err)) from err
    except ValueError as err:
        raise ApiError(400, str(err)) from err
    _bump_inbox_notify()
    return _ok(result)


@router.get(f"{API_PREFIX}/ingest/inbox-notification")
async def ingest_inbox_notification(request: Request) -> JSONResponse:
    """Long-poll hint for the worker: resolves as soon as any project's inbox
    gains a new command, or after ``waitMs``. Lost hints are harmless — the
    worker keeps its compensation poll, so this only shortens idle latency."""
    _authorize_worker(request)
    try:
        since = int(request.query_params.get("since", "-1"))
        wait_ms = min(10_000, max(0, int(request.query_params.get("waitMs", "8_000"))))
    except ValueError as err:
        raise ApiError(400, "invalid since or waitMs") from err
    version = await _wait_inbox_notify(since, wait_ms / 1000)
    return _ok({"version": version, "woke": version > since})


@router.get(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/commands")
async def ingest_read_commands(request: Request, project_id: str) -> JSONResponse:
    _authorize_worker(request)
    project = _resolve_project(request, project_id)
    try:
        offset = max(0, int(request.query_params.get("offset", "0")))
    except ValueError as err:
        raise ApiError(400, "invalid offset") from err
    try:
        result = await asyncio.to_thread(_inbox(project).read, offset)
    except ValueError as err:
        raise ApiError(400, str(err)) from err
    return _ok(
        {
            "records": [
                {
                    "commandId": r.command_id,
                    "idempotencyKey": r.idempotency_key,
                    "command": r.command,
                    "ts": r.ts,
                    "seq": r.seq,
                    "offset": r.offset,
                }
                for r in result.records
            ],
            "nextOffset": result.next_offset,
            "corrupt": result.corrupt,
            "error": result.error,
            "quarantinePath": result.quarantine_path,
            "shutdown": _manager(request).status().get("shutdown", False),
        }
    )


@router.post(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/commands/ack")
async def ingest_ack_commands(request: Request, project_id: str) -> JSONResponse:
    _authorize_worker(request)
    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    try:
        offset = max(0, int(body.get("offset", 0)))
    except (TypeError, ValueError) as err:
        raise ApiError(400, "invalid offset") from err
    command_ids = body.get("commandIds")
    if command_ids is not None and (
        not isinstance(command_ids, list) or not all(isinstance(value, str) for value in command_ids)
    ):
        raise ApiError(400, "commandIds must be a list of command IDs")
    try:
        next_offset = await asyncio.to_thread(_inbox(project).ack, offset, command_ids)
    except ValueError as err:
        raise ApiError(400, str(err)) from err
    except RuntimeError as err:
        raise ApiError(409, str(err)) from err
    return _ok({"nextOffset": next_offset})


@router.post(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/worker-events")
async def ingest_project_worker_events(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    _authorize_worker(request, body)
    payload = body.get("payload")
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid worker event payload")
    if payload.get("projectId") not in (None, project["id"]):
        raise ApiError(400, "worker event projectId does not match URL")
    payload["projectId"] = project["id"]
    result = _manager(request).relay_event(body)
    if not result.get("ok"):
        raise ApiError(400, str(result.get("error", "invalid worker event")))
    _persist_scheduled_status(request, body)
    return _ok(result)


@router.get(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/status")
async def ingest_project_status(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    inbox_status = await asyncio.to_thread(_inbox(project).status)
    queue_path = Path(project["path"]) / QUEUE_FILE
    raw_queue = _read_queue_file(queue_path)
    queue = raw_queue if isinstance(raw_queue, dict) else {}
    queue_error = raw_queue is None and (queue_path.exists() or bool(list(
        queue_path.parent.glob(queue_path.name + ".corrupt-*")
    )))
    worker_status = _manager(request).status()
    for key in ("projectId", "revision", "paused", "blockedOnLlmConfig"):
        worker_status.pop(key, None)
    return _ok(
        {
            "status": {
                **worker_status,
                "projectId": project["id"],
                "inbox": inbox_status,
                "revision": queue.get("revision", 0),
                "paused": bool(queue.get("paused", False)),
                "blockedOnLlmConfig": bool(queue.get("blockedOnLlmConfig", False)),
                "configRevision": current_config_revision(_settings(request)),
                "queueCorrupt": queue_error,
                "queueError": "Queue snapshot is corrupt; project processing is halted" if queue_error else None,
                "lease": ingest_leases.status(Path(project["path"])),
            }
        }
    )


@router.post(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/lease")
async def ingest_lease_acquire(request: Request, project_id: str) -> JSONResponse:
    _authorize_worker(request)
    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    try:
        token = ingest_leases.acquire(
            Path(project["path"]),
            holder=str(body.get("holder") or "ingest-worker"),
            ttl_s=float(body.get("ttlS", ingest_leases.DEFAULT_LEASE_TTL_S)),
            instance_id=str(_manager(request).status()["instanceId"]),
            generation=_manager(request).generation,
        )
    except ingest_leases.LeaseConflict as err:
        raise ApiError(409, str(err)) from err
    except (TypeError, ValueError) as err:
        raise ApiError(400, str(err)) from err
    return _ok({"token": token})


@router.delete(f"{API_PREFIX}/projects/{{project_id:path}}/ingest/lease")
async def ingest_lease_release(request: Request, project_id: str) -> JSONResponse:
    _authorize_worker(request)
    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    released = ingest_leases.release(Path(project["path"]), str(body.get("token") or ""))
    return _ok({"released": released})


# ── scheduled-import config / status ──────────────────────────────────────


@router.get(f"{API_PREFIX}/projects/{{project_id:path}}/scheduled-import/config")
async def scheduled_import_get_config(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    settings = _settings(request)
    def read_config() -> tuple[dict[str, Any], int]:
        lock = (settings.data_dir or Path(project["path"])) / "ingest-config.lock"
        with file_lock(lock):
            return _scheduled_config(settings, project), current_config_revision(settings)
    config_data, revision = await asyncio.to_thread(read_config)
    return _ok(
        {
            "config": config_data,
            "configRevision": revision,
        }
    )


@router.put(f"{API_PREFIX}/projects/{{project_id:path}}/scheduled-import/config")
async def scheduled_import_put_config(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    if "enabled" in body and not isinstance(body["enabled"], bool):
        raise ApiError(400, "enabled must be a boolean")
    if "path" in body and not isinstance(body["path"], str):
        raise ApiError(400, "path must be a string")
    if "interval" in body and (isinstance(body["interval"], bool)
            or not isinstance(body["interval"], (int, float))
            or not math.isfinite(body["interval"]) or body["interval"] <= 0):
        raise ApiError(400, "interval must be a positive number of minutes")
    settings = _settings(request)
    expected = body.pop("expectedConfigRevision", None)
    if expected is not None and (type(expected) is not int or expected < 0):
        raise ApiError(400, "expectedConfigRevision must be a nonnegative integer")
    path = Path(project["path"]) / SCHEDULED_CONFIG_FILE

    def persist() -> tuple[dict[str, Any], int, bool]:
        lock = (settings.data_dir or Path(project["path"])) / "ingest-config.lock"
        with file_lock(lock):
            revision = current_config_revision(settings)
            previous = _scheduled_config(settings, project)
            if expected is not None and expected != revision:
                return previous, revision, False
            merged = {**previous, **body}
            _atomic_write_json(path, merged)
            return merged, bump_config_revision(settings), True

    merged, revision, applied = await asyncio.to_thread(persist)
    if not applied:
        return _ok({"config": merged, "configRevision": revision, "applied": False})
    _bus(request).emit(
        EVENT_SCHEDULED_IMPORT_STATUS,
        {"projectId": project["id"], "config": merged, "configRevision": revision},
    )
    return _ok({"config": merged, "configRevision": revision, "applied": True})


@router.post(f"{API_PREFIX}/projects/{{project_id:path}}/extract-images")
async def extract_project_images(request: Request, project_id: str) -> JSONResponse:
    from ..commands import extract_images

    project = _resolve_project(request, project_id)
    body = await _json_body(request)
    root = await asyncio.to_thread(Path(project["path"]).resolve)

    def resolve_path(key: str, *, exists: bool) -> Path:
        raw = body.get(key)
        if not isinstance(raw, str) or not raw:
            raise ApiError(400, f"{key} is required")
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            candidate = candidate.resolve(strict=exists)
        except OSError as err:
            raise ApiError(404, str(err)) from err
        if not candidate.is_relative_to(root):
            raise ApiError(403, f"{key} must stay inside the project")
        return candidate

    source = resolve_path("sourcePath", exists=True)
    destination = resolve_path("destDir", exists=False)
    relative = resolve_path("relTo", exists=True)
    if not source.is_file() or not relative.is_dir():
        raise ApiError(400, "sourcePath must be a file and relTo must be a directory")
    options = body.get("options") or {}
    if not isinstance(options, dict):
        raise ApiError(400, "options must be an object")
    aliases = {
        "minWidth": "min_width", "minHeight": "min_height", "maxImages": "max_images",
        "skipFullPageImages": "skip_full_page_images",
        "fullPageCoverageRatio": "full_page_coverage_ratio",
        "fullPageMinTextChars": "full_page_min_text_chars",
    }
    try:
        knobs = extract_images.ExtractOptions(**{
            aliases.get(str(key), str(key)): value for key, value in options.items()
        })
        if not (0 <= knobs.min_width <= 10000 and 0 <= knobs.min_height <= 10000
                and 1 <= knobs.max_images <= 500):
            raise ValueError("invalid extraction image limits")
    except (TypeError, ValueError) as err:
        raise ApiError(400, str(err)) from err
    extractor = (extract_images.extract_and_save_pdf_images if source.suffix.lower() == ".pdf"
                 else extract_images.extract_and_save_office_images)

    @ingest_leases.project_mutation
    def extract(project_path: str) -> list[dict[str, Any]]:
        return [image.to_dict() for image in extractor(source, destination, relative, knobs)]

    try:
        images = await asyncio.to_thread(extract, str(root))
    except (OSError, ValueError, RuntimeError) as err:
        raise ApiError(400, str(err)) from err
    return _ok({"images": images})


@router.get(f"{API_PREFIX}/projects/{{project_id:path}}/scheduled-import/status")
async def scheduled_import_get_status(request: Request, project_id: str) -> JSONResponse:
    project = _resolve_project(request, project_id)
    status = _read_json_file(Path(project["path"]) / SCHEDULED_STATUS_FILE) or {
        "lastScan": None,
        "lastError": None,
    }
    return _ok({"status": status})
