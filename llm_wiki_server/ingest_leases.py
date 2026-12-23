"""Cross-process project lease used by the background ingest worker.

The worker holds a server-verifiable lease on a project while committing
ingest output files. Any other writer (WebUI lint/chat, MCP/agent, API writes)
that goes through the server is rejected with 409 while the lease is active,
eliminating the in-process-only ``withProjectLock`` gap described in §6 of the
background ingest worker design.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any

from .process_locks import file_lock

logger = logging.getLogger(__name__)

LEASE_FILENAME = "project-lease.json"
DEFAULT_LEASE_TTL_S = 30.0

write_token: ContextVar[str | None] = ContextVar("project_write_token", default=None)
write_project: ContextVar[Path | None] = ContextVar("project_write_root", default=None)


def project_mutation[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Protect a synchronous operation whose first argument is its project root."""
    @wraps(function)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            # File locks are blocking; calling this on the event-loop thread
            # would stall every request. Warn (do not fail) to catch drift.
            logger.warning(
                "project_mutation %s ran on the event loop; offload with asyncio.to_thread",
                getattr(function, "__qualname__", function),
            )
        root = args[0] if args else kwargs["project_path"]
        with mutation_guard(Path(str(root))):
            return function(*args, **kwargs)
    return guarded


def filesystem_mutation[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Fence filesystem work dispatched from a server request in its worker thread."""
    @wraps(function)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        root = write_project.get()
        if root is None:
            return function(*args, **kwargs)
        with mutation_guard(root):
            return function(*args, **kwargs)
    return guarded


@contextmanager
def _process_lock(project_dir: Path):
    """Serialize lease compare-and-write across server processes."""
    lock_path = Path(project_dir) / ".llm-wiki" / "project-lease.lock"
    with file_lock(lock_path):
        yield


class LeaseConflict(RuntimeError):
    """Another holder owns an unexpired project lease."""


@contextmanager
def mutation_guard(project_dir: Path):
    """Fence synchronous writers against lease acquisition, including direct agent tools."""
    with _process_lock(project_dir):
        token = write_token.get()
        current = _read(lease_path(project_dir))
        active = current is not None and float(current.get("expiresAt", 0)) > time.time()
        if token is not None and (not active or current is None or not hmac.compare_digest(
            str(current.get("token", "")), token
        )):
            raise LeaseConflict("project lease has expired or changed owner")
        if active and (token is None or current is None or not hmac.compare_digest(
            str(current.get("token", "")), token
        )):
            raise LeaseConflict("project is locked by another writer")
        yield


def lease_path(project_dir: Path) -> Path:
    return Path(project_dir) / ".llm-wiki" / LEASE_FILENAME


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    with open(tmp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def acquire(
    project_dir: Path,
    *,
    holder: str,
    ttl_s: float = DEFAULT_LEASE_TTL_S,
    instance_id: str = "",
    generation: int = 0,
) -> str:
    """Acquire or renew a lease; returns the bearer token."""
    if not math.isfinite(ttl_s) or not 1 <= ttl_s <= 300:
        raise ValueError("ttlS must be between 1 and 300 seconds")
    path = lease_path(project_dir)
    with _process_lock(project_dir):
        now = time.time()
        current = _read(path)
        if current is not None and float(current.get("expiresAt", 0)) > now:
            token = str(current.get("token", ""))
            if (current.get("holder") == holder and current.get("instanceId") == instance_id
                    and current.get("generation") == generation):
                current["expiresAt"] = now + ttl_s
                _write(path, current)
                return token
            if (holder.startswith("ingest-worker:") and current.get("holder") == holder
                    and (current.get("instanceId") != instance_id
                         or current.get("generation") != generation)):
                # A newly authenticated worker generation proves that its predecessor
                # can no longer commit. Replace the stale lease immediately instead
                # of making recovered tasks exhaust their retry budget while waiting
                # for the old TTL to expire.
                pass
            else:
                raise LeaseConflict("project is locked by another writer")
        token = uuid.uuid4().hex
        _write(
            path,
            {
                "holder": holder,
                "token": token,
                "instanceId": instance_id,
                "generation": generation,
                "expiresAt": now + ttl_s,
            },
        )
        return token


def renew(project_dir: Path, token: str, *, ttl_s: float = DEFAULT_LEASE_TTL_S) -> bool:
    if not math.isfinite(ttl_s) or not 1 <= ttl_s <= 300:
        raise ValueError("ttlS must be between 1 and 300 seconds")
    path = lease_path(project_dir)
    with _process_lock(project_dir):
        current = _read(path)
        if current is None or not hmac.compare_digest(str(current.get("token", "")), token):
            return False
        if float(current.get("expiresAt", 0)) <= time.time():
            return False
        current["expiresAt"] = time.time() + ttl_s
        _write(path, current)
        return True


def release(project_dir: Path, token: str) -> bool:
    path = lease_path(project_dir)
    with _process_lock(project_dir):
        current = _read(path)
        if current is not None and hmac.compare_digest(str(current.get("token", "")), token):
            path.unlink(missing_ok=True)
            return True
        return False


def held_by_other(project_dir: Path, token: str | None = None) -> bool:
    current = _read(lease_path(project_dir))
    if current is None or float(current.get("expiresAt", 0)) <= time.time():
        return False
    return not (token is not None and hmac.compare_digest(str(current.get("token", "")), token))


def status(project_dir: Path) -> dict[str, Any]:
    current = _read(lease_path(project_dir))
    if current is None or float(current.get("expiresAt", 0)) <= time.time():
        return {"held": False}
    return {
        "held": True,
        "holder": current.get("holder"),
        "instanceId": current.get("instanceId"),
        "generation": current.get("generation"),
        "expiresAt": current.get("expiresAt"),
    }
