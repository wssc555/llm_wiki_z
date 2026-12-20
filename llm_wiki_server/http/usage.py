"""HTTP API for LLM usage logs: list, detail, rolling RPM/TPM metrics.

Routes live under ``/api/v1/usage/*`` and must be included before
``api.router`` (its ``{rest:path}`` catch-all would swallow them).
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import config
from ..errors import ApiError
from ..usage import get_recorder, get_store
from ..usage.metrics import current_rpm_tpm
from ..usage.schema import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT
from . import security

API_PREFIX = "/api/v1"

router = APIRouter()

_ALLOWED_SOURCES = frozenset({"agent", "proxy", "embedding"})
_ALLOWED_STATUSES = frozenset({"ok", "error", "cancelled"})


def _guard(request: Request) -> None:
    settings = request.app.state.settings
    if not config.api_enabled(settings):
        raise ApiError(503, "API server is disabled in Settings → API Server")
    if not security.is_token_authorized(settings, request):
        raise ApiError(401, "Unauthorized")


def _int_query(params: dict[str, str], name: str) -> int | None:
    raw = params.get(name)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError as err:
        raise ApiError(400, f"Invalid integer query parameter: {name}") from err


@router.get(f"{API_PREFIX}/usage/logs")
async def list_usage_logs(request: Request) -> JSONResponse:
    _guard(request)
    params = security.raw_query_params(request)
    start_ms = _int_query(params, "startMs")
    end_ms = _int_query(params, "endMs")
    limit = _int_query(params, "limit")
    offset = _int_query(params, "offset")
    if limit is None:
        limit = DEFAULT_LIST_LIMIT
    limit = max(1, min(limit, MAX_LIST_LIMIT))
    offset = max(0, offset or 0)

    source = params.get("source") or None
    if source is not None and source not in _ALLOWED_SOURCES:
        raise ApiError(400, f"Invalid source: {source}")
    status = params.get("status") or None
    if status is not None and status not in _ALLOWED_STATUSES:
        raise ApiError(400, f"Invalid status: {status}")
    provider = params.get("provider") or None
    model = params.get("model") or None

    store = get_store()
    if store is None:
        logs: list[dict] = []
        total = 0
    else:
        logs, total = await asyncio.to_thread(
            lambda: store.query_logs(
                start_ms=start_ms,
                end_ms=end_ms,
                source=source,
                provider=provider,
                model=model,
                status=status,
                limit=limit,
                offset=offset,
            )
        )
    return JSONResponse(
        {
            "ok": True,
            "logs": logs,
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    )


@router.get(f"{API_PREFIX}/usage/logs/{{log_id}}")
async def get_usage_log(request: Request, log_id: str) -> JSONResponse:
    _guard(request)
    try:
        parsed_id = int(log_id)
    except ValueError as err:
        raise ApiError(400, f"Invalid usage log id: {log_id}") from err
    store = get_store()
    if store is None:
        raise ApiError(404, "Usage log not found")
    row = await asyncio.to_thread(store.get_log, parsed_id)
    if row is None:
        raise ApiError(404, "Usage log not found")
    return JSONResponse({"ok": True, "log": row})


@router.get(f"{API_PREFIX}/usage/metrics")
async def get_usage_metrics(request: Request) -> JSONResponse:
    _guard(request)
    recorder = get_recorder()
    store = get_store()
    dropped = recorder.dropped_count if recorder is not None else 0
    result = await asyncio.to_thread(current_rpm_tpm, store, dropped_count=dropped)
    return JSONResponse({"ok": True, **result})
