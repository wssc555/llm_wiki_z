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
from ..usage.schema import (
    ALLOWED_METRIC_WINDOW_MS,
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    MAX_TIMESERIES_BUCKETS,
    MAX_TIMESERIES_RANGE_MS,
    ROLLING_WINDOW_MS,
)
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


def _validate_filters(params: dict[str, str]) -> tuple[str | None, str | None, str | None, str | None]:
    source = params.get("source") or None
    if source is not None and source not in _ALLOWED_SOURCES:
        raise ApiError(400, f"Invalid source: {source}")
    status = params.get("status") or None
    if status is not None and status not in _ALLOWED_STATUSES:
        raise ApiError(400, f"Invalid status: {status}")
    provider = params.get("provider") or None
    model = params.get("model") or None
    return source, provider, model, status


def _validate_timeseries_window(
    bucket_ms: int,
    start_ms: int,
    end_ms: int,
    bucket_origin_ms: int | None = None,
) -> None:
    if bucket_ms <= 0:
        raise ApiError(400, "bucketMs must be a positive integer")
    if start_ms >= end_ms:
        raise ApiError(400, "startMs must be less than endMs")
    if bucket_origin_ms is not None and bucket_origin_ms != start_ms:
        raise ApiError(400, "bucketOriginMs must equal startMs")
    if end_ms - start_ms > MAX_TIMESERIES_RANGE_MS:
        raise ApiError(400, "Time range exceeds maximum")
    if bucket_origin_ms is not None:
        first_bucket = start_ms
        last_bucket = start_ms + ((end_ms - 1 - start_ms) // bucket_ms) * bucket_ms
    else:
        first_bucket = (start_ms // bucket_ms) * bucket_ms
        last_bucket = ((end_ms - 1) // bucket_ms) * bucket_ms
    if (last_bucket - first_bucket) // bucket_ms + 1 > MAX_TIMESERIES_BUCKETS:
        raise ApiError(400, "Too many time buckets")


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

    source, provider, model, status = _validate_filters(params)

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
    params = security.raw_query_params(request)
    window_ms = _int_query(params, "windowMs")
    if window_ms is None:
        window_ms = ROLLING_WINDOW_MS
    if window_ms not in ALLOWED_METRIC_WINDOW_MS:
        raise ApiError(400, f"Unsupported windowMs: {window_ms}")
    recorder = get_recorder()
    store = get_store()
    dropped = recorder.dropped_count if recorder is not None else 0
    result = await asyncio.to_thread(
        current_rpm_tpm, store, window_ms=window_ms, dropped_count=dropped
    )
    return JSONResponse({"ok": True, **result})


@router.get(f"{API_PREFIX}/usage/timeseries")
async def get_usage_timeseries(request: Request) -> JSONResponse:
    _guard(request)
    params = security.raw_query_params(request)
    bucket_ms = _int_query(params, "bucketMs")
    start_ms = _int_query(params, "startMs")
    end_ms = _int_query(params, "endMs")
    bucket_origin_ms = _int_query(params, "bucketOriginMs")
    if bucket_ms is None or start_ms is None or end_ms is None:
        raise ApiError(400, "bucketMs, startMs and endMs are required")
    _validate_timeseries_window(bucket_ms, start_ms, end_ms, bucket_origin_ms)
    source, provider, model, status = _validate_filters(params)
    store = get_store()
    if store is None:
        buckets: list[dict[str, int]] = []
        cursor = (
            start_ms
            if bucket_origin_ms is not None
            else (start_ms // bucket_ms) * bucket_ms
        )
        while cursor < end_ms:
            buckets.append({"bucketStart": cursor, "requests": 0, "tokens": 0})
            cursor += bucket_ms
    else:
        try:
            buckets = await asyncio.to_thread(
                lambda: store.query_timeseries(
                    bucket_ms=bucket_ms,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    bucket_origin_ms=bucket_origin_ms,
                    source=source,
                    provider=provider,
                    model=model,
                    status=status,
                )
            )
        except ValueError as err:
            raise ApiError(400, str(err)) from err
    return JSONResponse(
        {
            "ok": True,
            "bucketMs": bucket_ms,
            "startMs": start_ms,
            "endMs": end_ms,
            "buckets": buckets,
        }
    )
