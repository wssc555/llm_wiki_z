"""Password-gate primitives: scrypt hashing, stateless sessions, IP lockout.

Everything here is stdlib-only (``hashlib.scrypt`` + ``hmac``) so the server
gains a login gate without adding a dependency. The HTTP surface lives in
``llm_wiki_server.http.auth``; ``http.security`` reuses the session verifier so
one token check covers every ``/api/v1/*`` request.

Storage shape (``settings.app_data_dir() / "auth.json"``)::

    {
      "version": 1,
      "salt": "<16 random bytes, hex>",
      "hash": "<scrypt(password, salt), 32 bytes hex>",
      "sessionKey": "<32 random bytes, hex>",
      "createdAt": "<ISO-8601 UTC>"
    }

Session tokens are stateless ``base64url(payload).base64url(sig)`` where
``sig = HMAC-SHA256(sessionKey, payload_b64)`` and the payload carries
``{"v":1,"exp":<unix seconds>,"nonce":"<16 random bytes hex>"}``. Tokens
survive restarts for their 7-day lifetime; deleting ``auth.json`` changes the
key and invalidates every old token at once.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import config
from .errors import ApiError

AUTH_VERSION = 1
PASSWORD_MIN_LENGTH = 6
SESSION_TTL_SECONDS = 7 * 86400

#: scrypt cost parameters (16 MiB working set; explicit maxmem keeps OpenSSL
#: builds with a conservative default from raising ``ValueError``).
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

MAX_LOGIN_FAILURES = 3
LOCKOUT_SECONDS = 60.0


# ── password hashing ──────────────────────────────────────────────────────


def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    """Return ``(salt_hex, hash_hex)`` for ``password``.

    Passing the same ``salt`` twice is deterministic (covered by tests); the
    production path lets the caller pass ``None`` so a fresh 16-byte salt is
    generated.
    """
    salt_bytes = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt_bytes,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return salt_bytes.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    """Constant-time password verification against stored hex fields."""
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    if not salt:
        return False
    try:
        expected = bytes.fromhex(hash_hex)
    except ValueError:
        return False
    if len(expected) != SCRYPT_DKLEN:
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            dklen=SCRYPT_DKLEN,
            maxmem=SCRYPT_MAXMEM,
        )
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


def validate_password(password: str) -> None:
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_LENGTH:
        raise ApiError(
            400, f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
        )


def create_auth_state(password: str) -> dict[str, Any]:
    salt_hex, hash_hex = hash_password(password)
    return {
        "version": AUTH_VERSION,
        "salt": salt_hex,
        "hash": hash_hex,
        "sessionKey": secrets.token_hex(32),
        "createdAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


_setup_lock = threading.Lock()


def _atomic_write_json(path: Path, state: dict[str, Any]) -> None:
    """Write via a sibling temp file + ``os.replace`` (no partial file wins)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".auth-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
            handle.write("\n")
        if os.name != "nt":
            os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise
    # Windows ignores most POSIX mode bits; best-effort there too.
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def setup_password(settings: config.Settings, password: str) -> dict[str, Any]:
    """Create ``auth.json`` once; raises 409 when a usable file already exists."""
    path = config.auth_state_path(settings)
    if path is None:
        raise ApiError(
            400,
            "App data directory is unavailable; cannot store auth.json "
            "(set LLM_WIKI_DATA_DIR or provide APPDATA)",
        )
    with _setup_lock:
        # Re-check under the lock: two concurrent setup calls both saw
        # ``!configured`` before hashing, only the first may win.
        if config.auth_configured(settings):
            raise ApiError(409, "Password is already configured")
        validate_password(password)
        state = create_auth_state(password)
        try:
            _atomic_write_json(path, state)
        except OSError as err:
            raise ApiError(500, f"Failed to write auth state: {err}") from err
        config.invalidate_auth_cache()
        return state


# ── stateless session tokens ──────────────────────────────────────────────


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes | None:
    padding = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + padding)
    except (binascii.Error, ValueError):
        return None


def create_session_token(
    session_key_hex: str,
    *,
    now: float | None = None,
    ttl: int = SESSION_TTL_SECONDS,
) -> tuple[str, int]:
    """Return ``(token, expires_at)``; ``expires_at`` is Unix seconds."""
    try:
        key = bytes.fromhex(session_key_hex)
    except ValueError as err:
        raise ValueError("sessionKey must be hex") from err
    issued = int(now if now is not None else time.time())
    expires_at = issued + ttl
    payload = json.dumps(
        {"v": 1, "exp": expires_at, "nonce": secrets.token_hex(16)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload)
    signature = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(signature)}", expires_at


def verify_session_token(
    token: str,
    session_key_hex: str,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return the payload when the signature and expiry check out, else None."""
    if not token or "." not in token:
        return None
    payload_b64, _, sig_b64 = token.partition(".")
    if not payload_b64 or not sig_b64 or "." in sig_b64:
        return None
    try:
        key = bytes.fromhex(session_key_hex)
    except ValueError:
        return None
    if not key:
        return None
    expected = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    signature = _b64url_decode(sig_b64)
    if signature is None or not hmac.compare_digest(signature, expected):
        return None
    raw_payload = _b64url_decode(payload_b64)
    if raw_payload is None:
        return None
    try:
        payload = json.loads(raw_payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    current = now if now is not None else time.time()
    if exp <= current:
        return None
    return payload


def verify_session_for_settings(
    settings: config.Settings,
    token: str,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Verify against the cached ``sessionKey``; None when unconfigured."""
    state = config.load_auth_state(settings)
    if state is None:
        return None
    return verify_session_token(token, state["sessionKey"], now=now)


# ── per-IP lockout state machine ──────────────────────────────────────────


@dataclass
class _LockoutBucket:
    failures: int = 0
    locked_until: float = 0.0


class LoginLockout:
    """3 failed logins → 60 s lockout; after expiry counting starts over.

    Pure in-memory (cleared by a restart). Callers key buckets by
    ``request.client.host`` directly — never ``X-Forwarded-For`` (spoofable).
    The clock is injectable so tests can step through the window.
    """

    def __init__(
        self,
        max_failures: int = MAX_LOGIN_FAILURES,
        lock_seconds: float = LOCKOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_failures = max_failures
        self._lock_seconds = lock_seconds
        self._clock = clock
        self._mutex = threading.Lock()
        self._buckets: dict[str, _LockoutBucket] = {}

    def retry_after(self, ip: str) -> int:
        """Seconds remaining on an active lock (0 = not locked).

        An expired lock drops the bucket so failures start fresh from zero.
        """
        now = self._clock()
        with self._mutex:
            bucket = self._buckets.get(ip)
            if bucket is None or bucket.locked_until <= 0:
                return 0
            if now < bucket.locked_until:
                return max(1, math.ceil(bucket.locked_until - now))
            del self._buckets[ip]
            return 0

    def status(self, ip: str) -> tuple[bool, int]:
        retry = self.retry_after(ip)
        return retry > 0, retry

    def record_failure(self, ip: str) -> tuple[int, int]:
        """Count one failure; returns ``(remaining, retry_after)``."""
        now = self._clock()
        with self._mutex:
            bucket = self._buckets.get(ip)
            if bucket is not None and bucket.locked_until > now:
                # Already locked: the caller should have short-circuited, but
                # never extend or reset an active lock from here.
                return 0, max(1, math.ceil(bucket.locked_until - now))
            if bucket is None or (
                bucket.locked_until > 0 and now >= bucket.locked_until
            ):
                bucket = _LockoutBucket()
                self._buckets[ip] = bucket
            bucket.failures += 1
            if bucket.failures >= self._max_failures:
                bucket.failures = 0
                bucket.locked_until = now + self._lock_seconds
                return 0, max(1, math.ceil(self._lock_seconds))
            return self._max_failures - bucket.failures, 0

    def record_success(self, ip: str) -> bool:
        """Clear the bucket; False when a concurrent failure locked the IP."""
        now = self._clock()
        with self._mutex:
            bucket = self._buckets.get(ip)
            if bucket is not None and bucket.locked_until > now:
                return False
            self._buckets.pop(ip, None)
            return True

    def reset(self) -> None:
        """Drop all buckets (used by tests and never on the request path)."""
        with self._mutex:
            self._buckets.clear()
