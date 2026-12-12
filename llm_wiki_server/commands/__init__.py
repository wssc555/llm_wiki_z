"""Capability layer — Python ports of ``src-tauri/src/commands/*.rs``.

Each module keeps the Rust function names and return shapes so the HTTP layer is
a thin adapter: the WebUI talks to the same routes, the same JSON, and the same
error messages as it did against the Rust server.
"""

from __future__ import annotations

__all__: list[str] = []
