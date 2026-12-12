"""HTTP layer: FastAPI app, guards and the WebUI static host."""

from __future__ import annotations

from .app import create_app

__all__ = ["create_app"]
