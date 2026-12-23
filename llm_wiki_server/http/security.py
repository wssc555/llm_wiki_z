"""Auth, CORS and rate limiting — Python port of the guards in ``api_server.rs``.

Behaviour that the frontend depends on and therefore must not drift:

* the API token is accepted as ``?token=`` (``EventSource`` cannot set headers),
  ``x-llm-wiki-token:`` or ``Authorization: Bearer …``;
* comparison is constant time, over the configured token, stateless session
  tokens (when the password gate is configured) and the per-run WebUI token
  (only while no password is configured);
* ``apiConfig.allowUnauthenticated`` only relaxes read endpoints — agent chat,
  ``/fs/*``, ``/files/raw``, ``/events`` and ``/proxy`` always require a token;
* CORS reflects only the narrow local origin allowlist (extensions, localhost,
  the old tauri origins) and adds ``Access-Control-Allow-Private-Network``;
* 120 requests/second sliding window, with ``/health`` exempt.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from typing import Any, Final
from urllib.parse import unquote

from starlette.requests import Request

from .. import auth, config

RATE_LIMIT_WINDOW: Final = 1.0
RATE_LIMIT_MAX_REQUESTS: Final = 120

API_PREFIX: Final = "/api/v1"

#: Path prefixes that always need the token, even with ``allowUnauthenticated``.
_TOKEN_ALWAYS_REQUIRED: Final = (
    "/api/v1/events",
    "/api/v1/proxy",
    "/api/v1/files/raw",
    "/api/v1/fs",
)

#: POST suffixes that always need the token — mirrors Rust
#: ``is_token_required_request`` (agent chat, chat cancel, page writes/embeds).
#: Matches on the action suffix rather than segment count so project ids that
#: are themselves paths (``/api/v1/projects/G:/repo/chat``) stay protected too.
_TOKEN_ALWAYS_POST_SUFFIXES: Final = (
    "/pages/write",
    "/pages/embed",
    "/chat",
    "/chat/cancel",
)

#: Read semantics POSTs that stay relaxed under ``allowUnauthenticated``;
#: every other non-safe method needs the token.
_UNAUTHED_READ_POST: Final = (
    "/search",  # POST /api/v1/projects/{id}/search
    "/vector/search",  # POST /api/v1/projects/{id}/vector/search
    "/embedding/fetch",  # POST /api/v1/embedding/fetch
)

_ALLOWED_ORIGIN_PREFIXES: Final = (
    "chrome-extension://",
    "moz-extension://",
)
_ALLOWED_ORIGINS: Final = (
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
)


def constant_time_eq(left: str, right: str) -> bool:
    """Compare without short-circuiting on the first differing byte."""
    left_b, right_b = left.encode("utf-8"), right.encode("utf-8")
    length = max(len(left_b), len(right_b))
    diff = len(left_b) ^ len(right_b)
    for index in range(length):
        a = left_b[index] if index < len(left_b) else 0
        b = right_b[index] if index < len(right_b) else 0
        diff |= a ^ b
    return diff == 0


def is_allowed_browser_origin(origin: str) -> bool:
    """Narrow allowlist: extension pages, loopback dev servers, legacy tauri.

    The Rust check was a bare ``starts_with``; this version additionally proves
    the remainder is a numeric port, so ``http://127.0.0.1:19828/evil`` cannot
    borrow the allowlist.
    """
    if origin in _ALLOWED_ORIGINS:
        return True
    for prefix in ("chrome-extension://", "moz-extension://"):
        if origin.startswith(prefix) and len(origin) > len(prefix):
            return True
    for host in ("http://localhost", "http://127.0.0.1", "http://[::1]"):
        if origin == host:
            return True
        if origin.startswith(f"{host}:"):
            port = origin[len(host) + 1 :]
            if port.isdigit():
                return True
    return False


def static_cors_headers(origin: str | None) -> dict[str, str]:
    if origin and is_allowed_browser_origin(origin):
        return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
    return {}


def api_cors_headers(origin: str | None, allow_headers: str = "Content-Type, Authorization, X-LLM-Wiki-Token") -> dict[str, str]:
    """Preflight/JSON envelope CORS — mirrors Rust ``cors_headers``.

    Note the method list has no ``PUT`` (Rust never allowed it here) and
    preflight adds ``Access-Control-Max-Age: 600`` in ``app.py``.
    """
    headers = {
        "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": allow_headers,
        "Content-Type": "application/json",
    }
    if origin and is_allowed_browser_origin(origin):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
        headers["Access-Control-Allow-Private-Network"] = "true"
    return headers


def request_origin(request: Request) -> str | None:
    return request.headers.get("origin")


def raw_query_params(request: Request) -> dict[str, str]:
    """Parse the query string exactly like Rust ``parse_query``.

    Starlette's ``QueryParams`` runs ``parse_qsl``, which turns a literal
    ``+`` into a space; the Rust server only percent-decodes. A path or token
    containing ``+`` (``C++ Primer.md``) must survive the round trip, so we
    split the raw query ourselves and use :func:`urllib.parse.unquote`, which
    leaves ``+`` alone. Duplicate keys: last one wins (BTreeMap insert order).
    """
    query = request.url.query or ""
    out: dict[str, str] = {}
    for pair in query.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        out[unquote(key)] = unquote(value)
    return out


def raw_query_param(request: Request, name: str, default: str | None = None) -> str | None:
    return raw_query_params(request).get(name, default)


def _candidate_tokens(settings: config.Settings) -> list[str]:
    tokens: list[str] = []
    configured = config.api_token(settings)
    if configured:
        tokens.append(configured)
    # The per-run WebUI token is only a credential until a password exists;
    # afterwards the bootstrap injection is stopped and this candidate must
    # disappear so the local page cannot bypass the login gate.
    if settings.web_token and not config.auth_configured(settings):
        tokens.append(settings.web_token)
    return tokens


def request_tokens(request: Request) -> list[str]:
    """Every credential the request carries, in the three accepted forms."""
    tokens: list[str] = []
    query_token = raw_query_param(request, "token")
    if query_token:
        tokens.append(query_token)
    header_token = request.headers.get("x-llm-wiki-token")
    if header_token:
        tokens.append(header_token)
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        bearer = authorization[len("Bearer ") :]
        if bearer:
            tokens.append(bearer)
    return tokens


def is_token_authorized(settings: config.Settings, request: Request) -> bool:
    candidates = _candidate_tokens(settings)
    presented = request_tokens(request)
    if not presented:
        return False
    for token in presented:
        if candidates and any(constant_time_eq(token, candidate) for candidate in candidates):
            return True
        # Not a configured API token: try it as a signed session token.
        if auth.verify_session_for_settings(settings, token) is not None:
            return True
    return False


def token_always_required(method: str, path: str) -> bool:
    if any(path == prefix or path.startswith(f"{prefix}/") for prefix in _TOKEN_ALWAYS_REQUIRED):
        return True
    if (
        method.upper() == "POST"
        and path.startswith(f"{API_PREFIX}/projects/")
        and path.rstrip("/").endswith(_TOKEN_ALWAYS_POST_SUFFIXES)
    ):
        return True
    if method.upper() in ("GET", "HEAD"):
        return False
    # Every other POST/PUT/PATCH/DELETE needs a token even when anonymous
    # read access is enabled: writes could otherwise replace apiConfig.token.
    return not any(path.rstrip("/").endswith(suffix) for suffix in _UNAUTHED_READ_POST)


def is_authorized(settings: config.Settings, request: Request) -> bool:
    """``allowUnauthenticated`` relaxes ordinary reads; the list above never."""
    path = request.url.path
    if token_always_required(request.method, path):
        return is_token_authorized(settings, request)
    if not config.api_auth_required(settings):
        return True
    return is_token_authorized(settings, request)


class RateLimiter:
    """Sliding-window limiter mirroring ``RATE_LIMIT``/``allow_request``."""

    def __init__(
        self,
        window: float = RATE_LIMIT_WINDOW,
        limit: int = RATE_LIMIT_MAX_REQUESTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window
        self._limit = limit
        self._clock = clock
        self._hits: deque[float] = deque()

    def should_limit(self, path: str) -> bool:
        """Static assets and health probes are never throttled."""
        if path in ("/health", "/api/v1/health"):
            return False
        return path.startswith("/api/v1")

    def allow(self) -> bool:
        now = self._clock()
        while self._hits and now - self._hits[0] > self._window:
            self._hits.popleft()
        if len(self._hits) >= self._limit:
            return False
        self._hits.append(now)
        return True


def client_host(request: Request) -> str:
    """Peer host as reported by the transport (never X-Forwarded-For)."""
    client = request.client
    if client is None:
        return ""
    return client.host or ""


def client_is_loopback(request: Request) -> bool:
    """Whether the peer is local — the only peer that may receive the token."""
    host = client_host(request)
    return (
        host == "127.0.0.1"
        or host == "::1"
        or host == "localhost"
        or host.startswith("127.")
    )


def error_body(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}
