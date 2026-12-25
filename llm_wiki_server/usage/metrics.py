"""Selectable-window RPM/TPM aggregation (completion-time scope) plus totals."""

from __future__ import annotations

import time
from typing import Any

from .inflight import inflight_request_count
from .schema import ROLLING_WINDOW_MS, UsageStore


def current_rpm_tpm(
    store: UsageStore | None,
    *,
    now_ms: int | None = None,
    window_ms: int = ROLLING_WINDOW_MS,
    dropped_count: int = 0,
) -> dict[str, Any]:
    """Completed-request RPM/TPM averaged per minute over ``window_ms``."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    in_flight = inflight_request_count()
    if store is None:
        return {
            "rpm": 0,
            "tpm": 0,
            "requestsInWindow": 0,
            "tokensInWindow": 0,
            "windowMs": int(window_ms),
            "windowMinutes": round(int(window_ms) / 60_000, 4),
            "metricScope": "completion",
            "inFlight": in_flight,
            "totalRequests": 0,
            "totalTokens": 0,
            "droppedCount": int(dropped_count),
        }
    stats = store.rolling_metrics(now_ms=now, window_ms=window_ms)
    return {
        **stats,
        "windowMinutes": round(int(window_ms) / 60_000, 4),
        "metricScope": "completion",
        "inFlight": in_flight,
        "droppedCount": int(dropped_count),
    }
