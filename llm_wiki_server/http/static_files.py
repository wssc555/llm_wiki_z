"""WebUI bundle hosting — Python port of ``api_server.rs::respond_static``.

Same rules as Rust: no directory listing, SPA fallback only for extension-less
paths, ``assets/*`` immutable for a year, everything else revalidated, a strict
CSP, and the per-run bootstrap payload injected into ``index.html`` for every
peer. The per-run ``web_token`` is only included while no password is
configured; once the login gate exists the page must authenticate with its
session token.
"""

from __future__ import annotations

import json
from pathlib import Path

from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from .. import config
from ..errors import ApiError

WEBUI_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: http: https:; "
    "media-src 'self' blob: data:; font-src 'self' data:; connect-src 'self' http: https:"
)

_CONTENT_TYPES = {
    "html": "text/html; charset=utf-8",
    "htm": "text/html; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "mjs": "text/javascript; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "map": "application/json; charset=utf-8",
    "svg": "image/svg+xml",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "avif": "image/avif",
    "ico": "image/x-icon",
    "woff": "font/woff",
    "woff2": "font/woff2",
    "ttf": "font/ttf",
    "otf": "font/otf",
    "wasm": "application/wasm",
    "txt": "text/plain; charset=utf-8",
    "md": "text/plain; charset=utf-8",
}

BOOTSTRAP_MARKER = "__LLM_WIKI_BOOTSTRAP__"


def content_type_for(path: Path) -> str:
    suffix = path.suffix.lstrip(".").lower()
    return _CONTENT_TYPES.get(suffix, "application/octet-stream")


def safe_join(root: Path, relative: str) -> Path | None:
    """Resolve ``relative`` under ``root``; ``None`` if it escapes."""
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def inject_bootstrap(
    html: bytes, settings: config.Settings, *, include_token: bool = True
) -> bytes:
    """Insert ``window.__LLM_WIKI_BOOTSTRAP__`` before ``</head>`` once.

    ``include_token=False`` drops the per-run ``web_token`` from the payload —
    the login gate is active, so the local page must authenticate with its
    session token (or show the setup/login screen). ``authRequired`` tells the
    frontend which token source to read.
    """
    from .. import __version__

    if BOOTSTRAP_MARKER.encode() in html:
        return html
    try:
        text = html.decode("utf-8")
    except UnicodeDecodeError:
        return html
    auth_required = config.auth_configured(settings)
    payload = json.dumps(
        {
            "apiBase": "/api/v1",
            "token": settings.web_token if include_token else "",
            "authRequired": auth_required,
            "version": __version__,
            "headless": True,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    snippet = f"<script>window.{BOOTSTRAP_MARKER}={payload};</script>"
    index = text.find("</head>")
    if index < 0:
        return snippet.encode("utf-8") + html
    return (text[:index] + snippet + text[index:]).encode("utf-8")


def _cache_control(relative: str, is_html: bool) -> str:
    if is_html:
        return "no-store"
    if relative.startswith("assets/"):
        return "public, max-age=31536000, immutable"
    return "no-cache"


def resolve_asset(root: Path, raw_path: str) -> Path:
    """Map a request path to a file, applying the SPA fallback rule.

    ``raw_path`` is the decoded request path (ASGI/uvicorn already percent-
    decoded it once, matching the Rust single ``percent_decode``); decoding
    again would corrupt filenames containing literal ``%XX`` sequences.
    """
    relative = raw_path.lstrip("/") or "index.html"
    resolved = safe_join(root, relative)
    if resolved is not None and resolved.is_file():
        return resolved
    if Path(relative).suffix == "":
        index = root / "index.html"
        if index.is_file():
            return index
    raise ApiError(404, "Not found")


def build_file_response(
    resolved: Path,
    relative: str,
    *,
    settings: config.Settings,
    cors: dict[str, str],
    head_only: bool = False,
) -> Response:
    try:
        body = resolved.read_bytes()
    except OSError as err:
        raise ApiError(500, f"Failed to read asset: {err}") from err

    is_html = resolved.name.lower() == "index.html"
    if is_html:
        body = inject_bootstrap(
            body,
            settings,
            include_token=not config.auth_configured(settings),
        )

    headers = {
        "Content-Type": content_type_for(resolved),
        "Cache-Control": _cache_control(relative, is_html),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": WEBUI_CSP,
    }
    headers.update(cors)
    if head_only:
        headers["Content-Length"] = str(len(body))
        return Response(status_code=200, headers=headers)
    return Response(content=body, status_code=200, headers=headers)


class RawBodyResponse(StreamingResponse):
    """Streaming helper used by the proxy and chat SSE handlers."""

    def __init__(self, iterator, status_code: int = 200, headers: dict[str, str] | None = None) -> None:
        super().__init__(iterator, status_code=status_code, headers=headers or {})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await super().__call__(scope, receive, send)
