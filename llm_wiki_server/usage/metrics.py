"""Rolling 60-second RPM/TPM aggregation plus global totals."""

from __future__ import annotations

import time

from .schema import ROLLING_WINDOW_MS, UsageStore


def current_rpm_tpm(
    store: UsageStore | None,
    *,
    now_ms: int | None = None,
    window_ms: int = ROLLING_WINDOW_MS,
    dropped_count: int = 0,
) -> dict[str, int]:
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if store is None:
        return {
            "rpm": 0,
            "tpm": 0,
            "totalRequests": 0,
            "totalTokens": 0,
            "droppedCount": int(dropped_count),
        }
    stats = store.rolling_metrics(now_ms=now, window_ms=window_ms)
    return {**stats, "droppedCount": int(dropped_count)}
