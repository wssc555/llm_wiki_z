"""Shared request-body limits and bounded streaming read.

Kept out of ``app.py``/``api.py`` so both the middleware (early
``Content-Length`` rejection) and handlers (chunked-transfer rejection) use the
same per-route limit without a circular import.
"""

from __future__ import annotations

from starlette.requests import Request

from ..errors import ApiError

MAX_BODY_BYTES = 1024 * 1024
MAX_CHAT_BODY_BYTES = 40 * 1024 * 1024
MAX_PAGE_WRITE_BODY_BYTES = 6 * 2 * 1024 * 1024 + 16 * 1024
MAX_FILE_CONTENT_BYTES = 2 * 1024 * 1024
#: Uploaded project archives (Settings → Maintenance → Import) — the only
#: endpoint that legitimately carries a large binary body.
MAX_IMPORT_ARCHIVE_BODY_BYTES = 512 * 1024 * 1024


def body_limit(method: str, path: str) -> int:
    if method == "POST" and path.endswith("/chat"):
        return MAX_CHAT_BODY_BYTES
    if method == "POST" and path.endswith("/pages/write"):
        return MAX_PAGE_WRITE_BODY_BYTES
    if method in ("PUT", "POST") and path.endswith("/fs/text"):
        return MAX_FILE_CONTENT_BYTES
    if method == "POST" and path.endswith("/import-archive"):
        return MAX_IMPORT_ARCHIVE_BODY_BYTES
    if method == "POST" and path.endswith("/vector/upsert-chunks"):
        return MAX_PAGE_WRITE_BODY_BYTES
    return MAX_BODY_BYTES


async def read_body_limited(request: Request) -> bytes:
    """Read the whole body while enforcing the route's cap on every chunk.

    Covers chunked transfer encoding (no ``Content-Length`` header) without
    ever buffering more than ``limit`` bytes.
    """
    limit = body_limit(request.method, request.url.path)
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise ApiError(413, "Request body is too large")
        chunks.append(chunk)
    data = b"".join(chunks)
    # Starlette's own body() caches here; middleware that reads the body
    # before dispatch needs downstream handlers to see the same bytes.
    request._body = data  # pyright: ignore[reportPrivateUsage]
    return data
