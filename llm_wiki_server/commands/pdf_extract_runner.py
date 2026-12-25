"""Runner for the killable PDF text-extraction boundary.

:func:`run_pdf_text_extract` spawns
:mod:`llm_wiki_server.commands.pdf_extract_child` with a hard deadline and
kills the child on timeout (the child spawns nothing itself), so a wedged
native parse cannot pin ``_PDFIUM_LOCK`` and stall every later PDF
(Problem 1 acceptance: after the deadline the executing process is
reclaimed and normal files parse again). The cache is written by the caller
only after text returns, so a terminated child leaves no half-finished
cache.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_S = 300


def extract_timeout_s() -> int:
    """Configured hard deadline; overridable for tests and slow environments."""
    raw = os.environ.get("LLM_WIKI_PDF_EXTRACT_TIMEOUT_S")
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if value > 0 else DEFAULT_TIMEOUT_S


def _subprocess_creation_flags() -> int:
    # Keep the helper console window hidden on Windows.
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _extract_inprocess(path: str) -> str:
    from llm_wiki_server.commands.fs import _extract_pdf_text_inprocess

    return _extract_pdf_text_inprocess(path, False)


def run_pdf_text_extract(path: str, timeout_s: int | None = None) -> str:
    """Extract PDF text in a child process bounded by a hard deadline."""
    deadline = timeout_s if timeout_s is not None else extract_timeout_s()
    # Frozen executables cannot spawn "python -m"; fall back to the
    # in-process extractor rather than losing extraction entirely.
    if getattr(sys, "frozen", False) or not sys.executable:
        return _extract_inprocess(path)
    workdir = Path(tempfile.mkdtemp(prefix="llmwiki-pdf-"))
    request_path = workdir / "request.json"
    response_path = workdir / "response.json"
    request: dict[str, Any] = {"path": path, "include_images": False}
    request_path.write_text(json.dumps(request), encoding="utf-8")
    command = [
        sys.executable, "-m", "llm_wiki_server.commands.pdf_extract_child",
        str(request_path), str(response_path),
    ]
    try:
        completed = subprocess.run(
            command,
            timeout=deadline,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_subprocess_creation_flags(),
            check=False,
        )
        if not response_path.is_file():
            raise RuntimeError(
                f"PDF text extraction process exited without a response "
                f"(exit code {completed.returncode}): '{path}'"
            )
        payload = json.loads(response_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError(f"Malformed PDF extraction response: '{path}'")
        if "error" in payload:
            raise RuntimeError(f"PDF text extraction failed: {payload['error']}")
        text = payload.get("text")
        if not isinstance(text, str):
            raise RuntimeError(f"Malformed PDF extraction response: '{path}'")
        return text
    except subprocess.TimeoutExpired as exc:
        # run() already terminated the child; the engine lock and native
        # state die with it, so the next request starts clean.
        raise TimeoutError(
            f"PDF text extraction exceeded its {deadline}s deadline and the "
            f"extraction process was terminated: '{path}'"
        ) from exc
    except OSError:
        # Interpreter missing or spawn refused: keep extraction working.
        return _extract_inprocess(path)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
