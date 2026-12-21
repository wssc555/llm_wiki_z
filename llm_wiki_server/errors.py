"""Error envelope shared by every route.

Rust responses are always JSON: ``{"ok": true, ...}`` or
``{"ok": false, "error": "<message>"}`` with an HTTP status carrying the
semantics (400/401/403/404/409/413/415/429/503/504). Raising :class:`ApiError`
from a handler reproduces exactly that shape, so the frontend keeps parsing the
same contract.
"""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """HTTP error that serialises to ``{"ok": false, "error": message}``.

    ``extra`` carries optional machine-readable fields (e.g. ``retryAfter`` /
    ``remaining`` for the login gate) merged into the same JSON envelope.
    """

    def __init__(self, status: int, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}

    def body(self) -> dict[str, Any]:
        return {"ok": False, "error": self.message, **self.extra}


def bad_request(message: str) -> ApiError:
    return ApiError(400, message)


def unauthorized(message: str = "Unauthorized") -> ApiError:
    return ApiError(401, message)


def forbidden(message: str) -> ApiError:
    return ApiError(403, message)


def not_found(message: str = "Not found") -> ApiError:
    return ApiError(404, message)


def too_large(message: str) -> ApiError:
    return ApiError(413, message)


def unsupported_media(message: str) -> ApiError:
    return ApiError(415, message)


def unavailable(message: str) -> ApiError:
    return ApiError(503, message)
