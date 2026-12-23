"""Runtime configuration — the Python counterpart of ``src-tauri/src/host.rs``.

The Rust server resolves everything once at startup: the app-data directory
(shared with the old desktop shell so ``app-state.json`` stays the same file),
the WebUI bundle, and the API token. This module keeps the same lookup order so
an existing installation keeps working after the switch.

Cache policy also mirrors Rust: ``app-state.json`` is re-read at most once every
``APP_STATE_CACHE_TTL`` seconds, and ``PUT /api/v1/state`` invalidates the cache
immediately so a settings change is visible on the next request.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_DIR_ID = "com.llmwiki.app"
DATA_DIR_ENV = "LLM_WIKI_DATA_DIR"
STATIC_DIR_ENV = "LLM_WIKI_STATIC_DIR"
API_TOKEN_ENV = "LLM_WIKI_API_TOKEN"
APP_STATE_FILE = "app-state.json"
APP_STATE_CACHE_TTL = 5.0
AUTH_STATE_FILE = "auth.json"
AUTH_STATE_CACHE_TTL = 5.0

#: Default HTTP port of the headless service (the clip bridge uses 19827).
DEFAULT_PORT = 19828


@dataclass(slots=True)
class Settings:
    """Process-wide settings, created once in :mod:`llm_wiki_server.main`."""

    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    static_dir: Path | None = None
    data_dir: Path | None = None
    no_browser: bool = False
    #: Per-run token injected into the served ``index.html`` so the browser
    #: build authenticates without the user copying a token by hand.
    web_token: str = field(default_factory=lambda: str(uuid.uuid4()))

    def app_data_dir(self) -> Path | None:
        return self.data_dir

    def app_state_path(self) -> Path | None:
        return None if self.data_dir is None else self.data_dir / APP_STATE_FILE

    def auth_state_path(self) -> Path | None:
        """``auth.json`` sits next to ``app-state.json`` (never in a temp dir)."""
        return None if self.data_dir is None else self.data_dir / AUTH_STATE_FILE


_cache_lock = threading.Lock()
_cached_state: dict[str, Any] | None = None
_cached_at = 0.0
_cached_present = False

#: Password-gate state cache keyed by resolved ``auth.json`` path (tests and
#: multiple settings instances must not share one entry).
_auth_cache_lock = threading.Lock()
_auth_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def invalidate_auth_cache() -> None:
    """Drop cached ``auth.json`` contents (called right after setup writes)."""
    with _auth_cache_lock:
        _auth_cache.clear()


def auth_state_path(settings: Settings | None = None) -> Path | None:
    if settings is not None:
        return settings.auth_state_path()
    data_dir = default_app_data_dir()
    return None if data_dir is None else data_dir / AUTH_STATE_FILE


def _valid_auth_state(value: Any) -> dict[str, Any] | None:
    """A parseable, structurally valid ``auth.json`` — corruption means unset."""
    if not isinstance(value, dict):
        return None
    if value.get("version") != 1:
        return None
    for field_name in ("salt", "hash", "sessionKey"):
        raw = value.get(field_name)
        if not isinstance(raw, str) or not raw:
            return None
        try:
            if not bytes.fromhex(raw):
                return None
        except ValueError:
            return None
    return value


def load_auth_state(settings: Settings | None = None) -> dict[str, Any] | None:
    """Read ``auth.json`` with the same short TTL cache as ``app-state.json``."""
    path = auth_state_path(settings)
    if path is None:
        return None
    key = str(path)
    now = time.monotonic()
    with _auth_cache_lock:
        cached = _auth_cache.get(key)
        if cached is not None and now - cached[0] < AUTH_STATE_CACHE_TTL:
            return cached[1]
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        state = None
    else:
        try:
            state = _valid_auth_state(json.loads(raw))
        except json.JSONDecodeError:
            state = None
    with _auth_cache_lock:
        _auth_cache[key] = (now, state)
    return state


def auth_configured(settings: Settings | None = None) -> bool:
    """Whether a usable password gate exists (``auth.json`` present and valid)."""
    return load_auth_state(settings) is not None


def default_app_data_dir() -> Path | None:
    """Resolve the directory the Rust binary used for ``app_data_dir``.

    ``LLM_WIKI_DATA_DIR`` wins, then the platform conventions (APPDATA on
    Windows, Application Support on macOS, XDG on Linux).
    """
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return Path(override)
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return None if base is None else Path(base) / APP_DIR_ID
    if os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        home = os.environ.get("HOME")
        return None if home is None else Path(home) / "Library" / "Application Support" / APP_DIR_ID
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base) / APP_DIR_ID
    home = os.environ.get("HOME")
    return None if home is None else Path(home) / ".local" / "share" / APP_DIR_ID


def resolve_static_dir(explicit: str | Path | None = None) -> Path | None:
    """Locate the built WebUI bundle, in the same order as ``host.rs``.

    Explicit argument → ``LLM_WIKI_STATIC_DIR`` → next to the executable
    (packaged ``bin/`` + ``dist/`` layout) → repo ``dist/``.
    """
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get(STATIC_DIR_ENV)
    if env:
        candidates.append(Path(env))

    import sys

    exe = Path(sys.argv[0]).resolve()
    if exe.name:
        root = exe.parent
        candidates += [root / "dist", root / "webui", root.parent / "dist"]
    repo_root = Path(__file__).resolve().parent.parent
    candidates.append(repo_root / "dist")

    for candidate in candidates:
        try:
            if (candidate / "index.html").is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def invalidate_app_state_cache() -> None:
    global _cached_state, _cached_at, _cached_present
    with _cache_lock:
        _cached_state = None
        _cached_at = 0.0
        _cached_present = False


def load_app_state(settings: Settings | None = None) -> dict[str, Any] | None:
    """Read ``app-state.json`` (cached), ``None`` when absent or unreadable."""
    global _cached_state, _cached_at, _cached_present
    path = settings.app_state_path() if settings else _default_state_path()
    if path is None:
        return None
    now = time.monotonic()
    with _cache_lock:
        if _cached_present and now - _cached_at < APP_STATE_CACHE_TTL:
            return _cached_state
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        with _cache_lock:
            _cached_state, _cached_at, _cached_present = None, now, True
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    state = parsed if isinstance(parsed, dict) else None
    with _cache_lock:
        _cached_state, _cached_at, _cached_present = state, now, True
    return state


def _default_state_path() -> Path | None:
    data_dir = default_app_data_dir()
    return None if data_dir is None else data_dir / APP_STATE_FILE


def _api_config(settings: Settings | None = None) -> dict[str, Any]:
    state = load_app_state(settings)
    if not isinstance(state, dict):
        return {}
    config = state.get("apiConfig")
    return config if isinstance(config, dict) else {}


def api_token(settings: Settings | None = None) -> str | None:
    """Token from ``LLM_WIKI_API_TOKEN`` (trimmed) or ``apiConfig.token``."""
    env = os.environ.get(API_TOKEN_ENV)
    if env and env.strip():
        return env.strip()
    value = _api_config(settings).get("token")
    return value if isinstance(value, str) and value else None


def api_token_source(settings: Settings | None = None) -> str:
    env = os.environ.get(API_TOKEN_ENV)
    if env and env.strip():
        return "env"
    value = _api_config(settings).get("token")
    if isinstance(value, str) and value:
        return "store"
    return "none"


def api_allow_unauthenticated(settings: Settings | None = None) -> bool:
    return bool(_api_config(settings).get("allowUnauthenticated", False))


def api_allow_lan_access(settings: Settings | None = None) -> bool:
    return bool(_api_config(settings).get("allowLanAccess", False))


def api_proxy_allow_private(settings: Settings | None = None) -> bool:
    """Explicit opt-in for /proxy to reach loopback/private targets."""
    return _api_config(settings).get("proxyAllowPrivate", False) is True


def api_auth_required(settings: Settings | None = None) -> bool:
    # The login gate always wins: "allow unauthenticated reads" must not open
    # every read endpoint to LAN peers once a password is configured.
    return not api_allow_unauthenticated(settings) or auth_configured(settings)


def api_enabled(settings: Settings | None = None) -> bool:
    """Kill switch; defaults to ``True`` so env-token-only setups keep working."""
    config = _api_config(settings)
    value = config.get("enabled")
    return True if value is None else bool(value)


def api_mcp_enabled(settings: Settings | None = None) -> bool:
    return bool(_api_config(settings).get("mcpEnabled", False))
