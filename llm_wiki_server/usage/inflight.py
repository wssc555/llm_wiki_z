"""In-process count of LLM requests that have started but not completed.

Counts are paired at the provider/proxy/embedding entry points and reset when
the process restarts. The counter is intentionally independent from finished
usage rows so long-running requests stay visible while streaming.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_active = 0


def begin_inflight_request() -> None:
    global _active
    with _lock:
        _active += 1


def end_inflight_request() -> None:
    global _active
    with _lock:
        if _active > 0:
            _active -= 1


def inflight_request_count() -> int:
    with _lock:
        return _active


def reset_inflight_requests() -> None:
    """Tests / process teardown only."""
    global _active
    with _lock:
        _active = 0
