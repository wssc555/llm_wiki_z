"""Killable execution boundary for PDF text extraction.

The server runs extraction in worker threads, so a native call that never
returns (a wedged PDFium parse) cannot be cancelled: it keeps ``_PDFIUM_LOCK``
held and every later PDF stalls behind it. This child process runs the same
extractor in an isolated interpreter while the parent enforces a hard deadline
(see :mod:`llm_wiki_server.commands.pdf_extract_runner`). On timeout the whole
child dies — engine lock, native state and any half-finished work included —
so subsequent files can parse again.

Protocol: ``python -m llm_wiki_server.commands.pdf_extract_child REQUEST RESPONSE``
where REQUEST is a JSON file ``{"path": str, "include_images": bool}`` and
RESPONSE receives ``{"text": str}`` or ``{"error": str}``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def run(request: dict[str, Any]) -> str:
    from llm_wiki_server.commands.fs import _extract_pdf_text_inprocess

    return _extract_pdf_text_inprocess(
        str(request["path"]), bool(request.get("include_images", False)),
    )


def _write_response(response_path: Path, payload: dict[str, Any]) -> None:
    response_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        print("usage: pdf_extract_child REQUEST_JSON RESPONSE_JSON", file=sys.stderr)
        return 2
    request_path = Path(argv[0])
    response_path = Path(argv[1])
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
    except Exception as exc:  # noqa: BLE001 - nothing else can report here
        _write_response(response_path, {"error": f"invalid request: {exc}"})
        return 2
    try:
        _write_response(response_path, {"text": run(request)})
    except Exception as exc:  # noqa: BLE001 - report the failure, then exit
        _write_response(response_path, {"error": f"{type(exc).__name__}: {exc}"})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
