"""ASGI application assembly.

The Rust server hand-rolled its request pipeline on ``tiny_http``; here the same
order is expressed as one HTTP middleware:

1. CORS preflight (``OPTIONS``) — never rate limited, never authenticated;
2. body-size cap from ``Content-Length`` (413 before reading a byte);
3. kill switch (``apiConfig.enabled == false`` → 503, ``/health`` exempt);
4. token check (``allowUnauthenticated`` relaxes reads only);
5. rate limit (120 req/s, ``/health`` and static assets exempt).

Static assets skip 2–5: one page load legitimately fires dozens of requests and
the bundle itself carries no secrets (only loopback ``index.html`` does).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import config
from .. import usage as usage_store
from ..auth import LoginLockout
from ..errors import ApiError
from ..events import EventBus
from ..ingest_leases import LeaseConflict
from ..ingest_worker import IngestWorkerManager
from . import (
    api,
    dialog,
    file_history,
    maintenance,
    security,
    source_import,
)
from . import auth as auth_routes
from . import ingest as ingest_routes
from . import usage as usage_api

API_PREFIX = api.API_PREFIX

_SERVICE_PREFIX = f"{API_PREFIX}/projects/"
_API_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

#: Uploaded project archives (Settings → Maintenance → Import) — the only
#: endpoint that legitimately carries a large binary body.
MAX_IMPORT_ARCHIVE_BODY_BYTES = 512 * 1024 * 1024


def _body_limit(method: str, path: str) -> int:
    if method == "POST" and path.endswith("/chat"):
        return api.MAX_CHAT_BODY_BYTES
    if method == "POST" and path.endswith("/pages/write"):
        return api.MAX_PAGE_WRITE_BODY_BYTES
    if method in ("PUT", "POST") and path.endswith("/fs/text"):
        return api.MAX_FILE_CONTENT_BYTES
    if method == "POST" and path.endswith("/import-archive"):
        return MAX_IMPORT_ARCHIVE_BODY_BYTES
    if method == "POST" and path.endswith("/vector/upsert-chunks"):
        return api.MAX_PAGE_WRITE_BODY_BYTES
    return api.MAX_BODY_BYTES


def create_app(
    settings: config.Settings, bus: EventBus | None = None, *, enable_worker: bool = False
) -> FastAPI:
    app = FastAPI(
        title="LLM Wiki",
        version=_service_version(),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.events = bus or EventBus()
    app.state.api_status = "running"
    app.state.limiter = security.RateLimiter()
    app.state.auth_lockout = LoginLockout()
    app.state.ingest_worker = IngestWorkerManager(settings, app.state.events)

    # Usage log storage lives next to `app-state.json`; initialize eagerly so
    # hooks always have a recorder before the first LLM request arrives.
    usage_store.configure_usage(settings)

    @app.on_event("startup")
    async def _start_usage_recorder() -> None:
        await usage_store.start_usage()
        if enable_worker:
            app.state.ingest_worker.start()

    @app.on_event("shutdown")
    async def _stop_usage_recorder() -> None:
        await asyncio.to_thread(app.state.ingest_worker.stop)
        await usage_store.stop_usage()

    @app.middleware("http")
    async def pipeline(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        method = request.method
        origin = request.headers.get("origin")

        if method == "OPTIONS":
            headers = security.api_cors_headers(origin)
            headers["Access-Control-Max-Age"] = "600"
            return Response(status_code=204, headers=headers)

        is_api = path.startswith(API_PREFIX)
        is_health = path in ("/health", f"{API_PREFIX}/health")
        # `/api/v1/auth/*` are the login-gate endpoints: reachable without a
        # token (and even with the kill switch on) or the browser could never
        # set up / unlock the gate. Their own guard is the lockout state machine.
        is_auth_endpoint = path.startswith(f"{API_PREFIX}/auth/")
        # Worker-internal routes use a per-instance short-lived credential,
        # never the ordinary API/session token; their handlers validate it.
        is_worker_endpoint = path.startswith(f"{API_PREFIX}/ingest/worker/") or (
            method == "GET" and path.endswith("/ingest/commands")
        ) or path.endswith("/ingest/commands/ack") or path.endswith("/ingest/worker-events") or path.endswith(
            "/ingest/lease"
        )

        if is_api or is_health:
            declared = request.headers.get("content-length")
            if (
                declared is not None
                and declared.isdigit()
                and int(declared) > _body_limit(method, path)
            ):
                return _error(413, "Request body is too large", origin)

            worker_request = False
            if not is_health and not is_auth_endpoint and not is_worker_endpoint:
                worker_request = ingest_routes.worker_token_valid(request)
                if not config.api_enabled(settings):
                    return _error(
                        503, "API server is disabled in Settings → API Server", origin
                    )
                if not (security.is_authorized(settings, request) or worker_request):
                    return _error(401, "Unauthorized", origin)
                # The worker's fs/stat scans and pipeline write bursts are
                # machine-to-machine traffic; sharing the browser's 120 req/s
                # window throttled ingest runs and scheduled-import scans.
                if not worker_request:
                    limiter: security.RateLimiter = request.app.state.limiter
                    if limiter.should_limit(path) and not limiter.allow():
                        return _error(429, "Too many requests", origin)

        # Rust answers unsupported methods with the JSON envelope, never
        # Starlette's ``{"detail": ...}``: API paths accept the five verbs above,
        # everything else is a GET/HEAD-only static asset.
        if not is_health:
            allowed = _API_METHODS if is_api else ("GET", "HEAD")
            if method not in allowed:
                return _error(405, "Method not allowed", origin)

        try:
            return await ingest_routes.protect_project_write(request, call_next)
        except LeaseConflict as err:
            return _error(409, str(err), origin)
        except ApiError as err:
            return _error(err.status, err.message, origin, err.extra)

    # `dialog.router` must be registered BEFORE `api.router`: api ends with a
    # `{rest:path}` catch-all that would swallow `/api/v1/dialog/*` into a
    # JSON 404 otherwise (route matching follows include order).
    app.include_router(dialog.router)
    # Same story for maintenance (concrete `/projects/{id}/rebuild-index`,
    # `/export-archive`, `/import-archive` routes).
    app.include_router(maintenance.router)
    # And for file history (Settings → Maintenance history card, editor
    # version panel): concrete `/projects/{id}/file-history/*` routes.
    app.include_router(file_history.router)
    # Source import (原始资料 → 导入文件夹): `/import-source/tree` plus the
    # concrete `/projects/{id}/sources/import-folder` copy route. Both must
    # beat api.py's `{rest:path}` wildcard (route order matters).
    app.include_router(source_import.router)
    # Usage log endpoints (/api/v1/usage/*) must beat api.py's wildcard too.
    app.include_router(usage_api.router)
    # Login-gate endpoints (/api/v1/auth/*) likewise — registered before
    # `api.router` so the `{rest:path}` catch-all cannot swallow them.
    app.include_router(auth_routes.router)
    # Background ingest worker control plane (concrete `/projects/{id:path}/ingest/*`
    # and `/ingest/worker*` routes) must beat `api.router`'s wildcard too.
    app.include_router(ingest_routes.router)
    # `api.router` owns the whole `/api/v1/projects/{rest}` namespace: it ends
    # with a wildcard dispatcher that parses the action suffix and delegates to
    # `reviews` / `graph`. Registering those modules' routers here as well would
    # be dead code — the wildcard matches first for every id shape.
    app.include_router(api.router)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.message, request.headers.get("origin"), exc.extra)

    # Starlette answers router-level mismatches (e.g. GET /api/v1/proxy, which
    # is POST-only) with ``{"detail": ...}``. The Rust server always speaks the
    # JSON envelope, so remap every HTTPException through it.
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        message = str(exc.detail) if exc.detail else "Request failed"
        return _error(exc.status_code, message, request.headers.get("origin"))

    @app.exception_handler(LookupError)
    async def lookup_error_handler(request: Request, exc: LookupError) -> JSONResponse:
        return _error(404, str(exc), request.headers.get("origin"))

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        import logging

        logging.getLogger(__name__).exception("Unhandled API error on %s", request.url.path)
        return _error(500, "Internal API server error", request.headers.get("origin"))

    return app


def _error(
    status: int, message: str, origin: str | None, extra: dict | None = None
) -> JSONResponse:
    body: dict = {"ok": False, "error": message}
    if extra:
        body.update(extra)
    return JSONResponse(
        body,
        status_code=status,
        headers=security.api_cors_headers(origin),
    )


def _service_version() -> str:
    from .. import __version__

    return __version__
