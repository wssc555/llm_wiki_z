"""Lifecycle, internal authentication, and event relay for the Node ingest worker.

The Python server owns exactly one global worker subprocess per server
instance. Each spawn gets a fresh short-lived bearer credential and a
monotonically increasing generation; old instances cannot inject events or
heartbeats into a newer server. Spawn failures degrade to
``workerUnavailable`` (the browser never falls back to executing the queue).
"""
from __future__ import annotations

import hmac
import logging
import math
import os
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .events import EventBus
from .process_locks import try_file_lock

LOG = logging.getLogger("llm_wiki_server.ingest_worker")

HEARTBEAT_TTL_S = 15.0
RESTART_BASE_S = 1.0
RESTART_MAX_S = 60.0
GRACEFUL_STOP_WAIT_S = 5.0
TRACE_CACHE_MAX_TASKS = 200

ALLOWED_WORKER_EVENTS = frozenset(
    {
        "ingest://queue-updated",
        "ingest://trace",
        "ingest://status",
        "scheduled-import://status",
    }
)


class IngestWorkerManager:
    """Supervisor for ``node dist-worker/index.mjs``."""

    def __init__(
        self,
        settings: Any,
        bus: EventBus,
        *,
        app_root: Path | None = None,
        server_instance_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.bus = bus
        self.app_root = Path(app_root) if app_root else Path(__file__).resolve().parent.parent
        self.worker_script = self.app_root / "dist-worker" / "index.mjs"
        self.server_instance_id = server_instance_id or uuid.uuid4().hex
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._generation = 0
        self._credential = ""
        self._instance_id = ""
        self._worker_unavailable = False
        self._unavailable_reason: str | None = None
        self._last_heartbeat_at = 0.0
        self._last_event_ts = 0.0
        self._last_status: dict[str, Any] = {}
        # Latest full trace snapshot per (projectId, taskId), so a browser
        # refresh can rehydrate step records for tasks already processing.
        # Traces are session-scoped (never persisted to disk); bounded in memory.
        self._trace_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._started = False
        self._worker_lock_cm: Any = None
        self._worker_lock_path: Path | None = None

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            data_dir = getattr(self.settings, "data_dir", None)
            lock_root = Path(data_dir) if data_dir else self.app_root / "data"
            lock_path = lock_root / "ingest-worker.lock"
            lock_cm = try_file_lock(lock_path)
            if not lock_cm.__enter__():
                self._worker_unavailable = True
                self._unavailable_reason = (
                    f"another server instance owns the ingest worker lock at {lock_path}"
                )
                LOG.warning("%s", self._unavailable_reason)
                lock_cm.__exit__(None, None, None)
                self._started = True
                return
            self._worker_lock_cm = lock_cm
            self._worker_lock_path = lock_path
            self._started = True
            self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._supervise, name="ingest-worker-supervisor", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = GRACEFUL_STOP_WAIT_S) -> None:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
        if proc is not None:
            # The worker polls /api/v1/ingest/worker/session and exits on
            # shutdown; terminate/kill are the bounded fallback.
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout + 3.0)
        with self._lock:
            self._proc = None
            self._credential = ""
            self._started = False
            lock_cm = self._worker_lock_cm
            self._worker_lock_cm = None
            self._worker_lock_path = None
        if lock_cm is not None:
            lock_cm.__exit__(None, None, None)

    def _supervise(self) -> None:
        backoff = RESTART_BASE_S
        while not self._stop_event.is_set():
            started = self._spawn()
            if started:
                proc = self._spawned_proc()
                if proc is None:
                    return
                started_at = time.monotonic()
                code = proc.wait()
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                        self._credential = ""
                if self._stop_event.is_set():
                    return
                if time.monotonic() - started_at >= HEARTBEAT_TTL_S:
                    backoff = RESTART_BASE_S
                LOG.warning("ingest worker exited (code=%s); restarting in %.0fs", code, backoff)
            if self._stop_event.wait(backoff):
                return
            backoff = min(backoff * 2, RESTART_MAX_S)

    def _spawned_proc(self) -> subprocess.Popen[bytes] | None:
        with self._lock:
            return self._proc

    def _spawn(self) -> bool:
        with self._lock:
            if self._stop_event.is_set():
                return False
            if shutil.which("node") is None:
                self._worker_unavailable = True
                self._unavailable_reason = (
                    "Node.js is not installed; install Node 20+ to run the background ingest worker"
                )
                LOG.warning("%s", self._unavailable_reason)
                return False
            if not self.worker_script.is_file():
                self._worker_unavailable = True
                self._unavailable_reason = (
                    f"Worker bundle not found at {self.worker_script}; run `npm run build:worker`"
                )
                LOG.warning("%s", self._unavailable_reason)
                return False

            self._generation += 1
            self._credential = secrets.token_urlsafe(32)
            self._instance_id = uuid.uuid4().hex
            self._last_heartbeat_at = 0.0
            self._last_event_ts = 0.0
            self._last_status = {}
            # A fresh worker generation emits new full snapshots; drop stale traces.
            self._trace_cache = {}
            self._worker_unavailable = False
            self._unavailable_reason = None

            port = getattr(self.settings, "port", 19828)
            env = os.environ.copy()
            env.update(
                {
                    "LLM_WIKI_WORKER": "1",
                    "LLM_WIKI_SERVER_URL": f"http://127.0.0.1:{port}",
                    "LLM_WIKI_WORKER_TOKEN": self._credential,
                    "LLM_WIKI_SERVER_INSTANCE_ID": self.server_instance_id,
                    "LLM_WIKI_WORKER_INSTANCE_ID": self._instance_id,
                    "LLM_WIKI_WORKER_GENERATION": str(self._generation),
                    "LLM_WIKI_DATA_DIR": str(
                        getattr(self.settings, "data_dir", None) or self.app_root / "data"
                    ),
                }
            )
            try:
                proc = subprocess.Popen(
                    ["node", str(self.worker_script)],
                    cwd=str(self.app_root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
            except OSError as err:
                self._credential = ""
                self._worker_unavailable = True
                self._unavailable_reason = f"failed to spawn ingest worker: {err}"
                LOG.warning("%s", self._unavailable_reason)
                return False
            self._proc = proc
            threading.Thread(
                target=self._drain_output,
                args=(proc,),
                name="ingest-worker-output",
                daemon=True,
            ).start()
            LOG.info(
                "ingest worker started (instance=%s generation=%s pid=%s)",
                self._instance_id,
                self._generation,
                proc.pid,
            )
            return True

    def _drain_output(self, proc: subprocess.Popen[bytes]) -> None:
        """Consume child output so a verbose worker cannot block on its pipe."""
        stream = proc.stdout
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    LOG.info("ingest worker: %s", line)
        finally:
            stream.close()

    def authorize(
        self, token: str | None, instance_id: str | None, generation: Any,
        *, allow_shutdown: bool = False,
    ) -> bool:
        """Validate the per-instance internal credential, instance and generation."""
        if not token or not instance_id:
            return False
        try:
            gen = int(generation)
        except (TypeError, ValueError):
            return False
        with self._lock:
            if not self._credential or (self._stop_event.is_set() and not allow_shutdown):
                return False
            return (
                gen == self._generation
                and hmac.compare_digest(str(instance_id), self._instance_id)
                and hmac.compare_digest(token, self._credential)
            )

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Record worker liveness and return the current session state."""
        with self._lock:
            self._last_heartbeat_at = time.time()
            self._last_status.update({key: payload[key] for key in (
                "revision", "projectId", "paused", "blockedOnLlmConfig", "version"
            ) if key in payload})
            return {
                "ok": True,
                "generation": self._generation,
                "instanceId": self._instance_id,
                "serverInstanceId": self.server_instance_id,
                "shutdown": self._stop_event.is_set(),
            }

    def relay_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and fan out a worker event to the SSE EventBus."""
        name = payload.get("name")
        event_payload = payload.get("payload")
        if name not in ALLOWED_WORKER_EVENTS or not isinstance(event_payload, dict):
            return {"ok": False, "error": "invalid worker event"}
        try:
            event_ts = float(payload.get("ts") or time.time())
            if not math.isfinite(event_ts):
                raise ValueError
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid worker event timestamp"}
        with self._lock:
            self._last_heartbeat_at = time.time()
            self._last_event_ts = event_ts
        body = dict(event_payload)
        if payload.get("revision") is not None:
            body.setdefault("revision", payload["revision"])
        if payload.get("ts") is not None:
            body.setdefault("ts", payload["ts"])
        body.setdefault("workerOnline", True)
        body.setdefault("serverInstanceId", self.server_instance_id)
        if name == "ingest://trace" and isinstance(body.get("trace"), dict):
            project_id = body.get("projectId")
            task_id = body.get("taskId")
            if isinstance(project_id, str) and isinstance(task_id, str):
                with self._lock:
                    bucket = self._trace_cache.setdefault(project_id, {})
                    # Re-insert (pop first) so the dict keeps insertion order by
                    # last update; plain assignment on an existing key would leave
                    # an actively-updating trace at the head and get evicted first.
                    bucket.pop(task_id, None)
                    bucket[task_id] = body
                    # Bound memory across long sessions; keep the newest entries.
                    if len(bucket) > TRACE_CACHE_MAX_TASKS:
                        for stale in list(bucket)[: len(bucket) - TRACE_CACHE_MAX_TASKS]:
                            bucket.pop(stale, None)
        self.bus.emit(name, body)
        return {"ok": True, "generation": self.generation}

    def trace_snapshots(self, project_id: str) -> list[dict[str, Any]]:
        """Latest full trace snapshot per task for session rehydration.

        Lets a fresh browser view restore step records for tasks that are
        already processing (or just finished) without waiting for the worker's
        next step mark, which may be minutes away while waiting on an LLM.
        """
        with self._lock:
            return list(self._trace_cache.get(project_id, {}).values())

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            online = (
                not self._stop_event.is_set()
                and not self._worker_unavailable
                and self._proc is not None
                and self._proc.poll() is None
                and bool(self._instance_id)
                and (now - self._last_heartbeat_at) <= HEARTBEAT_TTL_S
            )
            status: dict[str, Any] = {
                "workerOnline": online,
                "workerUnavailable": self._worker_unavailable,
                "unavailableReason": self._unavailable_reason,
                "instanceId": self._instance_id,
                "generation": self._generation,
                "serverInstanceId": self.server_instance_id,
                "pid": self._proc.pid if self._proc is not None else None,
                "lastEventTs": self._last_event_ts or None,
                "heartbeatAt": self._last_heartbeat_at or None,
                "shutdown": self._stop_event.is_set(),
            }
            status.update(self._last_status)
            return status
