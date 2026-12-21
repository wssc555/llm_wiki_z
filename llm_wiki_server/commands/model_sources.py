"""Shared model-download source helpers (PDF engines + embedding models).

``source`` is either ``"official"`` (hit the upstream host directly) or
``"cn-mirror"`` (route Hugging Face traffic through ``hf-mirror.com``). The
overrides are applied to a subprocess environment or temporarily to this
process only — the global environment is never left pointing at a mirror.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

#: Download sources accepted by the model download endpoints.
MODEL_SOURCES = ("official", "cn-mirror")


def download_env(source: str) -> dict[str, str]:
    """Environment overrides for a model download.

    ``source`` is ``"official"`` or ``"cn-mirror"``. Applied to a subprocess
    environment or a scoped in-process context only.
    """
    if source != "cn-mirror":
        return {}
    return {
        "HF_ENDPOINT": "https://hf-mirror.com",
        # The xet backend 404s behind some mirrors; the plain HTTP path works.
        "HF_HUB_DISABLE_XET": "1",
        "PADDLE_PDX_MODEL_SOURCE": "BOS",
    }


@contextmanager
def apply_download_env(source: str) -> Iterator[None]:
    """Temporarily apply the download-mirror environment to this process.

    Engines that download in-process (Marker via ``huggingface_hub``, PaddleOCR
    via the pipeline constructor, sentence-transformers weights) read their
    mirror configuration from the environment. The variables are restored on
    exit so the global environment is never left pointing at a mirror.
    """
    overrides = download_env(source)
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


__all__ = ["MODEL_SOURCES", "apply_download_env", "download_env"]
