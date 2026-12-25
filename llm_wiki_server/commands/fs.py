"""Filesystem capability layer — Python port of ``src-tauri/src/commands/fs.rs``.

Source: ``src-tauri/src/commands/fs.rs`` (3,121 lines including Rust unit tests).

Aligned with Rust
-----------------
* Command names, parameters, return shapes, and error text for every
  ``#[tauri::command]`` the HTTP API consumes — ``read_file``,
  ``preprocess_file``, ``write_file``, ``write_file_atomic``,
  ``write_file_base64``, ``read_file_as_base64``, ``file_exists``,
  ``get_file_modified_time``, ``get_file_size``, ``get_file_md5``,
  ``list_directory``, ``copy_file``, ``copy_directory``, ``delete_file``,
  ``create_directory``, ``find_related_wiki_pages``,
  ``apply_text_selection_edit``, ``create_missing_wiki_page`` — plus the
  ``pub(crate)`` helper ``read_preprocessed_cache``.
* ``FileNode`` fields exactly as serde emits them: ``name``, ``path``,
  ``is_dir`` (the struct in ``types/wiki.rs`` carries no ``rename_all``),
  ``children`` omitted when ``None``. ``FileBase64`` keeps its
  ``#[serde(rename_all = "camelCase")]`` shape → ``{"base64", "mimeType"}``.
* Preprocessing cache layout ``<parent>/.cache/<file name>.txt`` plus the
  ``<file name>.txt.parser`` marker pinned to ``anydoc-0.1.6-v1`` for Office
  extensions, and the mtime freshness rule (cache mtime >= original mtime).
* Atomic write uses ``.<file name>.<epoch nanos>.tmp`` in the target directory
  and ``os.replace``; the temp file is removed when the rename fails.
* MD5 streaming in 64 KiB chunks; page/slide/table markdown formatting; Org →
  Markdown conversion; DOCX ZIP/XML scanner; PPTX ``<a:p>``/``<a:t>`` split
  parser; XML entity decoding; delete retry (4 attempts, 250 ms × 2^n, only
  Windows winerror 32/33 or ``PermissionDenied``).
* ``list_directory`` depth clamp 1..30, dot-entry visibility, directories-first
  then name sort, forward-slash path strings.
* Absolute-path guard on the write commands and ``create_directory``, with the
  Rust message text.

Known gaps / deliberate divergences
-----------------------------------
* ``read_cache``/``write_cache`` and the write commands call Rust's
  ``file_sync::mark_app_write_path`` (delegated to the ``file_sync`` port when
  importable, otherwise a no-op) and ``file_history::record_file_version``,
  which has no Python counterpart and stays a documented no-op
  (``_record_file_version``).
* PDFium binding discovery (``pdfium``, ``set_resource_dir_hint``) has no
  counterpart: ``pypdfium2`` ships its own binary. ``lock_pdfium`` is provided
  (threading lock) and read-locks every PDF call.
* PDF text and images are delegated to
  ``llm_wiki_server.commands.extract_images.extract_pdf_markdown`` (the port of
  the Rust function ``fs.rs`` itself calls), so ``## Page N`` output and the
  ``wiki/media/<stem>/img-N.png`` writes stay in one place. When that module is
  unavailable, a local ``pypdfium2`` text-only reader keeps plain reads working
  and an image-enabled read raises ``RuntimeError`` instead of silently dropping
  images.
* AnyDoc (``anydoc::to_markdown``) has no Python counterpart, so the Office
  pipeline runs the compatibility parsers directly. The Rust messages
  "AnyDoc failed to extract ...", "Document exceeds the AnyDoc safety limit ..."
  and "Encrypted or password-protected documents are not supported" cannot
  occur here.
* ``.doc`` (binary Word), ``.xls`` (BIFF) and ``.xlsb`` have no parser: they
  raise ``RuntimeError`` instead of extracting.
* ``.docm``/``.pptm``/``.ppsx``/``.ppsm``/``.pot``/``.pps`` are routed to the
  DOCX/PPTX ZIP parsers (Rust reaches them through AnyDoc).
* ``.rtf`` uses a small local converter instead of AnyDoc; formatting fidelity
  is lower (bold/italic/paragraphs only).
* EPUB/MOBI are delegated to ``llm_wiki_server.commands.ebook``; without that
  module ``RuntimeError`` is raised.
* HTML has no dedicated pipeline in Rust (it falls through to a plain UTF-8
  read); the same happens here — no trafilatura step.
* The plain-text branch is strict UTF-8 like ``fs::read_to_string``: no BOM
  stripping and no GBK/UTF-16 probing. Only the decode error text differs from
  ``std::io``'s "stream did not contain valid UTF-8".
* ``spawn_blocking`` join failures ("... blocking task join error") have no
  Python analogue; the original exception propagates.
* Excel error cells render as ``ERR:<raw value>`` instead of calamine's
  ``ERR:<variant>``.
* A directory that becomes unreadable mid-walk surfaces as
  ``Failed to read dir '...'``; Rust reports a per-entry ``Dir entry error``.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
import zipfile
from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .. import ingest_leases

__all__ = [
    "apply_text_selection_edit",
    "copy_directory",
    "copy_file",
    "create_directory",
    "create_missing_wiki_page",
    "delete_file",
    "file_exists",
    "find_related_wiki_pages",
    "get_file_md5",
    "get_file_modified_time",
    "get_file_size",
    "list_directory",
    "lock_pdfium",
    "preprocess_file",
    "read_file",
    "read_file_as_base64",
    "read_preprocessed_cache",
    "write_file",
    "write_file_atomic",
    "write_file_base64",
]

_log = logging.getLogger(__name__)

#: Known binary formats that need special extraction (mirrors ``OFFICE_EXTS``).
OFFICE_EXTS: tuple[str, ...] = (
    "doc",
    "docx",
    "docm",
    "ppt",
    "pps",
    "pot",
    "pptx",
    "pptm",
    "ppsx",
    "ppsm",
    "xls",
    "xlsx",
    "xlsm",
    "xlsb",
    "odt",
    "ods",
    "odp",
    "rtf",
)
IMAGE_EXTS: tuple[str, ...] = (
    "png",
    "jpg",
    "jpeg",
    "gif",
    "webp",
    "bmp",
    "ico",
    "tiff",
    "tif",
    "avif",
    "heic",
    "heif",
    "svg",
)
MEDIA_EXTS: tuple[str, ...] = (
    "mp4",
    "webm",
    "mov",
    "avi",
    "mkv",
    "flv",
    "wmv",
    "m4v",
    "mp3",
    "wav",
    "ogg",
    "flac",
    "aac",
    "m4a",
    "wma",
)
EBOOK_EXTS: tuple[str, ...] = ("epub", "mobi")
LEGACY_DOC_EXTS: tuple[str, ...] = ("pages", "numbers", "key")
OFFICE_CACHE_FORMAT = "anydoc-0.1.6-v1"

MIME_BY_EXT: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "tif": "image/tiff",
    "svg": "image/svg+xml",
    "pdf": "application/pdf",
}

_MAX_MISSING_PAGE_TITLE = 200
_MAX_MISSING_PAGE_CONTENT = 2 * 1024 * 1024
_MD5_CHUNK = 64 * 1024
_DEFAULT_MAX_DEPTH = 30
_DELETE_ATTEMPTS = 4
_WINDOWS_TRANSIENT_WINERRORS = (32, 33)

_ODF_TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"


# ---------------------------------------------------------------------------
# Side-effect hooks that have no Python counterpart
# ---------------------------------------------------------------------------


def _mark_app_write_path(path: Path | str) -> None:
    """Rust: ``file_sync::mark_app_write_path``.

    Delegates to the ``file_sync`` port when it is available; a missing module
    (early bootstrap) simply means nothing needs suppressing.
    """
    try:
        from . import file_sync
    except ImportError:
        return
    try:
        file_sync.mark_app_write_path(path)
    except OSError as exc:  # pragma: no cover - suppression is best-effort
        _log.debug("mark_app_write_path failed for %s: %s", path, exc)


def _record_file_version(path: Path | str, kind: str, source: str) -> None:
    """Rust: ``file_history::record_file_version`` — best-effort, never raises.

    Rust treats history recording as advisory: a failure must not fail the write
    that triggered it. The same holds here, and the import stays lazy so the
    file-history module is optional at runtime.
    """
    try:
        from . import file_history

        file_history.record_file_version(path, kind, source)
    except Exception as exc:  # noqa: BLE001 - history is advisory
        _log.debug("record_file_version failed for %s: %s", path, exc)


# ---------------------------------------------------------------------------
# Path + text helpers
# ---------------------------------------------------------------------------


def _is_absolute_path_cross_platform(path: str) -> bool:
    if not path:
        return False
    if Path(path).is_absolute():
        return True
    if (
        len(path) >= 3
        and path[1] == ":"
        and path[0].isascii()
        and path[0].isalpha()
        and path[2] in ("/", "\\")
    ):
        return True
    return path.startswith("\\\\") or path.startswith("//")


def _require_absolute_path(operation: str, path: str) -> None:
    if not _is_absolute_path_cross_platform(path):
        raise ValueError(f"{operation} requires an absolute path; got relative path '{path}'")


def _forward_slashes(path: Path | str) -> str:
    """Rust ``to_string_lossy().replace('\\\\', "/")``."""
    return str(path).replace("\\", "/")


def _file_extension(path: str | Path) -> str:
    """Rust ``Path::extension()`` lowercased (empty when absent)."""
    suffix = Path(path).suffix
    return suffix[1:].lower() if suffix else ""


_ASCII_LOWER_TABLE = str.maketrans({chr(c): chr(c + 32) for c in range(0x41, 0x5B)})
_ASCII_UPPER_TABLE = str.maketrans({chr(c): chr(c - 32) for c in range(0x61, 0x7B)})


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER_TABLE)


def _ascii_upper(value: str) -> str:
    return value.translate(_ASCII_UPPER_TABLE)


# ---------------------------------------------------------------------------
# Preprocessing cache (``.cache/<file name>.txt`` + parser marker)
# ---------------------------------------------------------------------------


def _cache_path_for(original: Path, variant: str | None = None) -> Path:
    """Path of the preprocessing cache for ``original``.

    ``variant`` scopes the cache to one PDF engine: the file becomes
    ``.cache/<name>.<engine>.txt`` so switching engines never reuses another
    engine's parse. Without a variant the legacy ``.cache/<name>.txt`` path
    is used.
    """
    parent = original.parent if str(original.parent) else Path(".")
    if variant:
        return parent / ".cache" / f"{original.name}.{variant}.txt"
    return parent / ".cache" / f"{original.name}.txt"


def _cache_format_path_for(original: Path, variant: str | None = None) -> Path:
    return _cache_path_for(original, variant).with_suffix(".txt.parser")


def _uses_anydoc_cache(original: Path) -> bool:
    return _file_extension(original) in OFFICE_EXTS


def _read_cache_file(original: Path, cache_path: Path) -> str | None:
    """Read one cache file, honouring the freshness check."""
    try:
        original_modified = original.stat().st_mtime_ns
        cache_modified = cache_path.stat().st_mtime_ns
    except OSError:
        return None
    if cache_modified < original_modified:
        return None
    try:
        return cache_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _read_cache(original: Path, variant: str | None = None) -> str | None:
    """Read the preprocessing cache for ``original``.

    With a ``variant`` the engine-scoped cache file is preferred. The legacy
    unscoped file may only be reused by MinerU — it is the only engine that
    wrote it before the engine-scoped cache existed, so honouring it for any
    other engine would hand it a parse it never produced.
    """
    if variant:
        cached = _read_cache_file(original, _cache_path_for(original, variant))
        if cached is not None:
            return cached
        if variant == "mineru":
            return _read_cache_file(original, _cache_path_for(original))
        return None

    cache_path = _cache_path_for(original)
    if _uses_anydoc_cache(original):
        try:
            marker = _cache_format_path_for(original).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if marker != OFFICE_CACHE_FORMAT:
            return None
    return _read_cache_file(original, cache_path)


def read_preprocessed_cache(original: Path | str) -> str | None:
    """Fresh preprocessing cache text for Agent source retrieval (never parses)."""
    return _read_cache(Path(original))


def _write_cache(original: Path, text: str) -> None:
    cache_path = _cache_path_for(original)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create preprocessing cache directory: {exc}") from exc
    _mark_app_write_path(cache_path)
    format_path = _cache_format_path_for(original)
    if _uses_anydoc_cache(original):
        # Drop the validity marker before replacing content: a crash can force an
        # extra rebuild, never acceptance of stale text.
        with contextlib.suppress(OSError):
            format_path.unlink()
    try:
        cache_path.write_bytes(text.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(f"Failed to write cache: {exc}") from exc
    if _uses_anydoc_cache(original):
        _mark_app_write_path(format_path)
        try:
            format_path.write_text(OFFICE_CACHE_FORMAT, encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(
                f"Failed to write preprocessing cache format marker: {exc}"
            ) from exc


# ---------------------------------------------------------------------------
# Org → Markdown
# ---------------------------------------------------------------------------


def _extract_org_text(path: str) -> str:
    try:
        content = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Failed to read Org file '{path}': {exc}") from exc
    return org_to_markdown(content)


def org_to_markdown(content: str) -> str:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    output: list[str] = []
    block_end: str | None = None

    for line in normalized.split("\n"):
        trimmed = line.strip()
        upper = _ascii_upper(trimmed)
        if block_end is not None:
            if upper == block_end:
                output.append("```")
                block_end = None
            else:
                output.append(line)
            continue

        if upper.startswith("#+BEGIN_SRC"):
            language = trimmed[11:].strip().split()[:1]
            output.append("```" + (language[0] if language else ""))
            block_end = "#+END_SRC"
            continue
        if upper == "#+BEGIN_EXAMPLE":
            output.append("```text")
            block_end = "#+END_EXAMPLE"
            continue
        if upper == "#+BEGIN_QUOTE":
            output.append("```text")
            block_end = "#+END_QUOTE"
            continue

        keyword = _parse_org_keyword(trimmed)
        if keyword is not None:
            key, value = keyword
            if key == "TITLE":
                output.append(f"# {value}")
            elif key not in ("OPTIONS", "PROPERTY", "SETUPFILE"):
                output.append(f"**{_title_case_ascii(key)}:** {value}")
            continue

        heading = _parse_org_heading(line)
        if heading is not None:
            level, text = heading
            output.append(f"{'#' * min(level, 6)} {_convert_org_links(text)}")
            continue

        if (
            trimmed.startswith("|")
            and trimmed.endswith("|")
            and "+" in trimmed
            and all(ch in "|+-: " for ch in trimmed)
        ):
            output.append(trimmed.replace("+", "|"))
            continue

        output.append(_convert_org_links(line))

    if block_end is not None:
        output.append("```")
    return "\n".join(output)


def _parse_org_keyword(line: str) -> tuple[str, str] | None:
    if not line.startswith("#+"):
        return None
    key, separator, value = line[2:].partition(":")
    if not separator or not key:
        return None
    if not all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in key):
        return None
    return _ascii_upper(key), value.strip()


def _parse_org_heading(line: str) -> tuple[int, str] | None:
    stars = 0
    for ch in line:
        if ch != "*":
            break
        stars += 1
    if stars == 0 or stars >= len(line) or line[stars] != " ":
        return None
    return stars, line[stars + 1 :].strip()


def _title_case_ascii(value: str) -> str:
    lower = _ascii_lower(value.replace("_", " "))
    if not lower:
        return ""
    return _ascii_upper(lower[0]) + lower[1:]


def _convert_org_links(line: str) -> str:
    out: list[str] = []
    rest = line
    while True:
        start = rest.find("[[")
        if start < 0:
            break
        out.append(rest[:start])
        after = rest[start + 2 :]
        end = after.find("]]")
        if end < 0:
            out.append(rest[start:])
            return "".join(out)
        inner = after[:end]
        target, separator, description = inner.partition("][")
        if separator:
            out.append(f"[{description}]({target})")
        else:
            out.append(f"<{inner}>")
        rest = after[end + 2 :]
    out.append(rest)
    return "".join(out)


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

_PDFIUM_LOCK = threading.Lock()


def lock_pdfium() -> threading.Lock:
    """Serialise PDFium calls (Rust: ``PDFIUM_LOCK`` guard).

    ``pypdfium2`` wraps the same C library and is documented as unsafe when two
    threads touch it concurrently, so the ported callers take this lock:

        with lock_pdfium():
            ...
    """
    return _PDFIUM_LOCK


def _open_pdf(path: str) -> Any:
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(path)
    except Exception as exc:  # noqa: BLE001 - library error types vary by version
        if "password" in str(exc).lower():
            raise RuntimeError(
                f"PDF is password-protected and cannot be read: '{path}'"
            ) from exc
        raise RuntimeError(f"Failed to open PDF '{path}': {exc}") from exc


def _extract_pdf_text_only(path: str) -> str:
    """Port of ``extract_pdf_markdown(path, None, "", ..)`` (no image writes)."""
    with lock_pdfium():
        document = _open_pdf(path)
        try:
            chunks: list[str] = []
            for index in range(len(document)):
                page = document[index]
                try:
                    text_page = page.get_textpage()
                    try:
                        page_text = text_page.get_text_range()
                    finally:
                        text_page.close()
                except Exception as exc:  # noqa: BLE001 - pdfium surfaces opaque errors
                    raise RuntimeError(
                        f"Page {index + 1} text extraction failed in '{path}': {exc}"
                    ) from exc
                finally:
                    page.close()
                chunks.append(f"## Page {index + 1}\n\n{page_text}\n")
            return "\n\n".join(chunks)
        finally:
            document.close()


def _extract_pdf_markdown_with_images(
    path: str,
    media_dir: Path | None,
    url_prefix: str,
) -> str:
    """Delegate to the ``extract_images`` port (Rust: ``extract_pdf_markdown``)."""
    try:
        from . import extract_images

        extract_pdf_markdown = extract_images.extract_pdf_markdown
    except (ImportError, AttributeError) as exc:
        if media_dir is None:
            # Text-only reads keep working without the image module.
            return _extract_pdf_text_only(path)
        raise RuntimeError(
            "PDF image extraction requires llm_wiki_server.commands.extract_images "
            f"(not available yet): {exc}"
        ) from exc
    return extract_pdf_markdown(path, media_dir, url_prefix)


def _extract_pdf_text(path: str, include_images: bool) -> str:
    """Extract PDF text; text-only runs inside a killable child process.

    A wedged native parse cannot be cancelled inside a thread and would pin
    ``_PDFIUM_LOCK`` forever, so text-only extraction runs through the hard
    deadline boundary in :mod:`.pdf_extract_runner`. Image extraction stays
    in-process: the OCR model load is per-process and far too costly to
    repeat per file.
    """
    if not include_images:
        from .pdf_extract_runner import run_pdf_text_extract

        return run_pdf_text_extract(path)
    return _extract_pdf_text_inprocess(path, include_images)


def _extract_pdf_text_inprocess(path: str, include_images: bool) -> str:
    media_dir: Path | None = None
    url_prefix = ""
    if include_images:
        p = Path(path)
        parent = p.parent
        raw_dir = parent.parent
        if parent.name == "sources" and raw_dir.name == "raw" and p.stem:
            media_dir = raw_dir.parent / "wiki" / "media" / p.stem
            url_prefix = _forward_slashes(media_dir)
    return _extract_pdf_markdown_with_images(path, media_dir, url_prefix)


# ---------------------------------------------------------------------------
# Office documents
# ---------------------------------------------------------------------------


def _extract_office_text(path: str, ext: str) -> str:
    # Rust tries AnyDoc first, then the compatibility parser; without AnyDoc the
    # compatibility path is the only implementation (see "Known gaps").
    return _extract_office_text_compat(path, ext)


def _extract_office_text_compat(path: str, ext: str) -> str:
    if ext in ("xlsx", "xlsm", "xls", "ods"):
        return _extract_spreadsheet(path)
    if ext in ("docx", "docm"):
        return _extract_docx_with_library(path)
    if ext == "doc":
        raise RuntimeError(
            f"Failed to parse DOC '{path}': legacy binary .doc extraction is not supported"
        )
    if ext == "rtf":
        return _extract_rtf_markdown(path)
    if ext not in ("pptx", "pptm", "ppsx", "ppsm", "pot", "pps", "odt", "odp"):
        raise RuntimeError(f"no compatibility parser is available for .{ext}")

    try:
        with zipfile.ZipFile(path) as archive:
            if ext in ("pptx", "pptm", "ppsx", "ppsm", "pot", "pps"):
                return _extract_pptx_markdown(archive)
            return _extract_odf_text(archive)
    except OSError as exc:
        raise RuntimeError(f"Failed to open '{path}': {exc}") from exc
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"Failed to read ZIP archive '{path}': {exc}") from exc


def _read_zip_file(archive: zipfile.ZipFile, name: str) -> str | None:
    try:
        return archive.read(name).decode("utf-8")
    except (KeyError, OSError, UnicodeDecodeError):
        return None


def _decode_xml_entities(text: str) -> str:
    return (
        text.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&#10;", "\n")
        .replace("&#13;", "")
    )


def _extract_docx_with_library(path: str) -> str:
    """Structured DOCX → Markdown via python-docx (Rust: docx-rs)."""
    try:
        import docx
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise RuntimeError(f"Failed to parse DOCX '{path}': python-docx missing: {exc}") from exc

    try:
        document = docx.Document(path)
    except Exception as exc:  # noqa: BLE001 - python-docx raises several types
        raise RuntimeError(f"Failed to parse DOCX '{path}': {exc}") from exc

    result: list[str] = []
    for child in document.element.body.iterchildren():
        tag = str(child.tag).rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            result.append(_docx_paragraph_markdown(paragraph))
        elif tag == "tbl":
            result.append(_docx_table_markdown(Table(child, document)))

    markdown = "".join(result)
    if markdown.strip():
        return markdown

    try:
        with zipfile.ZipFile(path) as archive:
            return _extract_docx_markdown(archive)
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"Failed to parse DOCX '{path}': {exc}") from exc


def _docx_paragraph_markdown(paragraph: Any) -> str:
    is_heading = False
    heading_level = 1
    try:
        style_name = paragraph.style.name or ""
    except (AttributeError, KeyError):
        style_name = ""
    if "Heading" in style_name or "heading" in style_name:
        is_heading = True
        for character in style_name:
            if character.isascii() and character.isdigit():
                heading_level = int(character)
                break

    numbering = getattr(paragraph._p, "pPr", None)
    is_list = numbering is not None and numbering.numPr is not None

    parts: list[str] = []
    for run in paragraph.runs:
        text = run.text
        bold = bool(run.bold)
        italic = bool(run.italic)
        if bold and italic:
            parts.append(f"***{text}***")
        elif bold:
            parts.append(f"**{text}**")
        elif italic:
            parts.append(f"*{text}*")
        else:
            parts.append(text)

    text = "".join(parts).strip()
    if not text:
        return ""
    if is_heading:
        return f"{'#' * heading_level} {text}\n\n"
    if is_list:
        return f"- {text}\n"
    return f"{text}\n\n"


def _docx_table_markdown(table: Any) -> str:
    rows: list[list[str]] = []
    for row in table.rows:
        cells: list[str] = []
        for cell in row.cells:
            cell_text = "".join(paragraph.text for paragraph in cell.paragraphs)
            cells.append(cell_text.strip().replace("|", "\\|"))
        rows.append(cells)

    if not rows:
        return ""
    max_cols = max(len(row) for row in rows)
    result: list[str] = []
    for index, row in enumerate(rows):
        padded = row + [""] * (max_cols - len(row))
        result.append("| " + " | ".join(padded) + " |\n")
        if index == 0:
            result.append("|" + " --- |" * max_cols + "\n")
    result.append("\n")
    return "".join(result)


def _extract_docx_markdown(archive: zipfile.ZipFile) -> str:
    """ZIP/XML fallback — line-for-line port of the Rust character scanner."""
    xml = _read_zip_file(archive, "word/document.xml")
    if xml is None:
        raise RuntimeError("No document.xml found")

    result: list[str] = []
    chars = list(xml)
    length = len(chars)
    index = 0

    paragraph_text = ""
    is_heading = False
    heading_level = 1
    is_bold = False
    is_italic = False
    in_table = False
    table_row: list[str] = []
    table_cell_text = ""
    in_cell = False
    is_first_table_row = True
    in_list_item = False

    while index < length:
        if chars[index] != "<":
            index += 1
            continue

        index += 1
        is_closing = index < length and chars[index] == "/"
        if is_closing:
            index += 1

        tag_chars: list[str] = []
        while index < length and chars[index] not in (">", " ", "/"):
            tag_chars.append(chars[index])
            index += 1
        tag_name = "".join(tag_chars)

        content_chars: list[str] = []
        while index < length and chars[index] != ">":
            content_chars.append(chars[index])
            index += 1
        if index < length:
            index += 1
        tag_content = "".join(content_chars)

        if tag_name == "w:p" and not is_closing:
            paragraph_text = ""
            is_heading = False
            in_list_item = False
        elif tag_name == "w:p" and is_closing:
            text = paragraph_text.strip()
            if text:
                if in_table and in_cell:
                    table_cell_text = text
                elif is_heading:
                    result.append(f"{'#' * heading_level} {text}\n\n")
                elif in_list_item:
                    result.append(f"- {text}\n")
                else:
                    result.append(f"{text}\n\n")
            paragraph_text = ""
        elif tag_name == "w:pStyle" and not is_closing:
            if "Heading" in tag_content or "heading" in tag_content:
                is_heading = True
                position = tag_content.find("Heading")
                if position >= 0:
                    following = tag_content[position + 7 : position + 8]
                    if following and following.isascii() and following.isdigit():
                        heading_level = int(following)
            if "ListParagraph" in tag_content or "listParagraph" in tag_content:
                in_list_item = True
        elif (
            tag_name == "w:b"
            and not is_closing
            and 'w:val="0"' not in tag_content
            and 'w:val="false"' not in tag_content
        ):
            is_bold = True
        elif (
            tag_name == "w:i"
            and not is_closing
            and 'w:val="0"' not in tag_content
            and 'w:val="false"' not in tag_content
        ):
            is_italic = True
        elif tag_name == "w:r" and is_closing:
            is_bold = False
            is_italic = False
        elif tag_name == "w:t" and not is_closing:
            text_chars: list[str] = []
            while index < length and chars[index] != "<":
                text_chars.append(chars[index])
                index += 1
            decoded = _decode_xml_entities("".join(text_chars))
            if is_bold and is_italic:
                paragraph_text += f"***{decoded}***"
            elif is_bold:
                paragraph_text += f"**{decoded}**"
            elif is_italic:
                paragraph_text += f"*{decoded}*"
            else:
                paragraph_text += decoded
        elif tag_name == "w:tbl" and not is_closing:
            in_table = True
            is_first_table_row = True
        elif tag_name == "w:tbl" and is_closing:
            in_table = False
            result.append("\n")
        elif tag_name == "w:tr" and not is_closing:
            table_row = []
        elif tag_name == "w:tr" and is_closing:
            if table_row:
                result.append("| " + " | ".join(table_row) + " |\n")
                if is_first_table_row:
                    result.append("|" + " --- |" * len(table_row) + "\n")
                    is_first_table_row = False
        elif tag_name == "w:tc" and not is_closing:
            in_cell = True
            table_cell_text = ""
        elif tag_name == "w:tc" and is_closing:
            table_row.append(table_cell_text.strip())
            in_cell = False
            table_cell_text = ""

    markdown = "".join(result)
    if not markdown.strip():
        return "[Could not extract structured text from DOCX]"
    return markdown


def _slide_number(name: str) -> int:
    trimmed = name.removeprefix("ppt/slides/slide").removesuffix(".xml")
    try:
        return int(trimmed)
    except ValueError:
        return 0


def _extract_pptx_markdown(archive: zipfile.ZipFile) -> str:
    slide_names = [
        name
        for name in archive.namelist()
        if name.startswith("ppt/slides/slide") and name.endswith(".xml")
    ]
    slide_names.sort(key=_slide_number)

    result: list[str] = []
    for index, slide_name in enumerate(slide_names):
        xml = _read_zip_file(archive, slide_name)
        if xml is None:
            continue

        result.append(f"## Slide {index + 1}\n\n")
        paragraphs: list[str] = []
        for paragraph_part in xml.split("<a:p"):
            paragraph_text: list[str] = []
            for text_part in paragraph_part.split("<a:t"):
                close_position = text_part.find("</a:t>")
                if close_position < 0:
                    continue
                gt_position = text_part.find(">")
                if 0 <= gt_position < close_position:
                    paragraph_text.append(
                        _decode_xml_entities(text_part[gt_position + 1 : close_position])
                    )
            trimmed = "".join(paragraph_text).strip()
            if trimmed:
                paragraphs.append(trimmed)

        if paragraphs:
            result.append(f"**{paragraphs[0]}**\n\n")
            for paragraph in paragraphs[1:]:
                result.append(f"- {paragraph}\n")
        result.append("\n")

    markdown = "".join(result)
    if not markdown.strip():
        return "[Could not extract text from PPTX]"
    return markdown


def _extract_spreadsheet(path: str) -> str:
    extension = _file_extension(path)
    if extension == "xls":
        raise RuntimeError(
            f"Failed to open spreadsheet '{path}': legacy .xls workbooks are not supported "
            "by the Python pipeline"
        )
    if extension in ("xlsx", "xlsm"):
        sheets = _xlsx_sheets(path)
    elif extension == "ods":
        sheets = _ods_sheets(path)
    else:
        raise RuntimeError(f"Failed to open spreadsheet '{path}': unsupported workbook format")
    return _spreadsheet_markdown(sheets)


def _xlsx_sheets(path: str) -> list[tuple[str, list[list[str]]]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise RuntimeError(f"Failed to open spreadsheet '{path}': openpyxl missing: {exc}") from exc

    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl raises several types
        raise RuntimeError(f"Failed to open spreadsheet '{path}': {exc}") from exc

    try:
        sheets: list[tuple[str, list[list[str]]]] = []
        for name in list(workbook.sheetnames):
            worksheet = workbook[name]
            rows: list[list[str]] = []
            for row in worksheet.iter_rows(values_only=True):
                rows.append(_trim_trailing_empty([_format_cell(value) for value in row]))
            sheets.append((str(name), rows))
        return sheets
    finally:
        workbook.close()


def _format_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.2f}"
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time, datetime.timedelta)):
        return _format_excel_datetime(value)
    return str(value)


def _format_excel_datetime(
    value: datetime.datetime | datetime.date | datetime.time | datetime.timedelta,
) -> str:
    """Port of ``format_excel_datetime`` (durations, times, dates, millis)."""
    if isinstance(value, datetime.timedelta):
        total_millis = round(value.total_seconds() * 86_400_000)
        sign = "-" if total_millis < 0 else ""
        total_millis = abs(total_millis)
        hours, remainder = divmod(total_millis, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds, millis = divmod(remainder, 1_000)
        base = f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}"
        return base if millis == 0 else f"{base}.{millis:03d}"

    if isinstance(value, datetime.datetime):
        millis = value.microsecond // 1_000
        if value.hour == 0 and value.minute == 0 and value.second == 0 and millis == 0:
            return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"
        base = (
            f"{value.year:04d}-{value.month:02d}-{value.day:02d} "
            f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}"
        )
        return base if millis == 0 else f"{base}.{millis:03d}"

    if isinstance(value, datetime.date):
        return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"

    millis = value.microsecond // 1_000
    base = f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}"
    return base if millis == 0 else f"{base}.{millis:03d}"


def _trim_trailing_empty(values: list[str]) -> list[str]:
    end = len(values)
    while end and values[end - 1] == "":
        end -= 1
    return list(values[:end])


def _first_non_empty(values: list[str]) -> int:
    for index, value in enumerate(values):
        if value != "":
            return index
    return len(values)


def _trim_used_range(rows: list[list[str]]) -> list[list[str]]:
    """Reproduce calamine's used range: drop empty border rows and left margin."""
    trimmed = [_trim_trailing_empty(row) for row in rows]
    while trimmed and not any(trimmed[0]):
        trimmed.pop(0)
    while trimmed and not any(trimmed[-1]):
        trimmed.pop()
    if not trimmed:
        return []
    margin = min(_first_non_empty(row) for row in trimmed if any(row))
    if margin:
        trimmed = [row[margin:] for row in trimmed]
    return trimmed


def _spreadsheet_markdown(sheets: list[tuple[str, list[list[str]]]]) -> str:
    result: list[str] = []
    for name, raw_rows in sheets:
        rows = _trim_used_range(raw_rows)
        if not rows:
            continue
        if len(sheets) > 1:
            result.append(f"## {name}\n\n")
        max_cols = max((len(row) for row in rows), default=0)
        if max_cols == 0:
            continue
        for index, row in enumerate(rows):
            padded = row + [""] * (max_cols - len(row))
            escaped = [cell.replace("|", "\\|") for cell in padded]
            result.append("| " + " | ".join(escaped) + " |\n")
            if index == 0:
                result.append("|" + " --- |" * max_cols + "\n")
        result.append("\n")

    markdown = "".join(result)
    if not markdown.strip():
        return "[Could not extract data from spreadsheet]"
    return markdown


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _table_attr(name: str) -> str:
    return f"{{{_ODF_TABLE_NS}}}{name}"


def _ods_row_elements(container: ElementTree.Element) -> Iterator[ElementTree.Element]:
    for child in container:
        local = _local_name(child.tag)
        if local in ("table-header-rows", "table-rows"):
            yield from _ods_row_elements(child)
        elif local == "table-row":
            yield child


def _ods_cell_text(cell: ElementTree.Element) -> str:
    paragraphs = [
        "".join(element.itertext())
        for element in cell.iter()
        if _local_name(element.tag) == "p"
    ]
    if paragraphs:
        return "\n".join(paragraphs)
    return "".join(cell.itertext())


def _ods_sheets(path: str) -> list[tuple[str, list[list[str]]]]:
    try:
        with zipfile.ZipFile(path) as archive:
            raw = archive.read("content.xml")
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise RuntimeError(f"Failed to open spreadsheet '{path}': {exc}") from exc

    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise RuntimeError(f"Failed to open spreadsheet '{path}': {exc}") from exc

    sheets: list[tuple[str, list[list[str]]]] = []
    for table in root.iter():
        if _local_name(table.tag) != "table":
            continue
        name = table.get(_table_attr("name")) or ""
        rows: list[list[str]] = []
        for row in _ods_row_elements(table):
            cells: list[str] = []
            for cell in row:
                local = _local_name(cell.tag)
                if local not in ("table-cell", "covered-table-cell"):
                    continue
                repeat = _safe_int(cell.get(_table_attr("number-columns-repeated")), 1)
                repeat = max(1, min(repeat, 2048))
                text = "" if local == "covered-table-cell" else _ods_cell_text(cell)
                cells.extend([text] * repeat)
            rows.append(_trim_trailing_empty(cells))
        sheets.append((name, rows))
    return sheets


def _safe_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _extract_odf_text(archive: zipfile.ZipFile) -> str:
    xml = _read_zip_file(archive, "content.xml")
    if xml is None:
        raise RuntimeError("No content.xml found")

    pieces: list[str] = []
    in_tag = False
    for character in xml:
        if character == "<":
            in_tag = True
        elif character == ">":
            in_tag = False
            pieces.append(" ")
        elif not in_tag:
            pieces.append(character)

    cleaned = _decode_xml_entities("".join(pieces))
    lines = [line.strip() for line in cleaned.split("\n") if line.strip()]
    if not lines:
        return "[Could not extract text from this file]"
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# RTF (local stand-in for AnyDoc's RTF support)
# ---------------------------------------------------------------------------

_RTF_SKIP_DESTINATIONS = frozenset(
    {
        "fonttbl",
        "colortbl",
        "stylesheet",
        "info",
        "pict",
        "object",
        "header",
        "footer",
        "headerl",
        "headerr",
        "footerl",
        "footerr",
        "footnote",
        "annotation",
        "field",
        "fldinst",
        "listtable",
        "listoverridetable",
        "rsidtbl",
        "generator",
        "themedata",
        "colorschememapping",
        "latentstyles",
        "datastore",
        "xmlnstbl",
        "pn",
        "pntext",
    }
)


def _extract_rtf_markdown(path: str) -> str:
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise RuntimeError(f"Failed to read RTF '{path}': {exc}") from exc

    source = raw.decode("latin-1")
    output: list[str] = []
    bold = False
    italic = False
    skipping = False
    stack: list[tuple[bool, bool, bool]] = []

    def set_format(new_bold: bool, new_italic: bool) -> None:
        nonlocal bold, italic
        if (new_bold, new_italic) == (bold, italic):
            return
        if bold and italic:
            output.append("***")
        elif bold:
            output.append("**")
        elif italic:
            output.append("*")
        bold, italic = new_bold, new_italic
        if bold and italic:
            output.append("***")
        elif bold:
            output.append("**")
        elif italic:
            output.append("*")

    index = 0
    length = len(source)
    while index < length:
        character = source[index]
        if character == "{":
            stack.append((bold, italic, skipping))
            index += 1
            continue
        if character == "}":
            if stack:
                saved_bold, saved_italic, saved_skip = stack.pop()
                if not skipping:
                    set_format(saved_bold, saved_italic)
                bold, italic, skipping = saved_bold, saved_italic, saved_skip
            index += 1
            continue
        if character != "\\":
            if not skipping and character not in "\r\n":
                output.append(character)
            index += 1
            continue

        index += 1
        if index >= length:
            break
        control = source[index]
        if not control.isascii() or not control.isalpha():
            # Escaped literals and hex escapes.
            if control == "'" and index + 2 < length:
                try:
                    byte = int(source[index + 1 : index + 3], 16)
                except ValueError:
                    index += 3
                    continue
                if not skipping:
                    output.append(bytes([byte]).decode("cp1252", "replace"))
                index += 3
                continue
            if not skipping and control in "\\{}":
                output.append(control)
            elif not skipping and control == "~":
                output.append("\u00a0")
            elif not skipping and control in "-_":
                output.append("-" if control == "_" else "")
            index += 1
            continue

        word_end = index
        while word_end < length and source[word_end].isascii() and source[word_end].isalpha():
            word_end += 1
        word = source[index:word_end]
        index = word_end

        param: int | None = None
        param_end = index
        if param_end < length and source[param_end] == "-":
            param_end += 1
        digits_start = param_end
        while param_end < length and source[param_end].isdigit():
            param_end += 1
        if param_end > digits_start:
            param = int(source[index:param_end])
            index = param_end

        if index < length and source[index] == " ":
            index += 1

        if word in _RTF_SKIP_DESTINATIONS:
            skipping = True
        elif word in ("par", "sect", "row"):
            if not skipping:
                output.append("\n\n")
        elif word == "line":
            if not skipping:
                output.append("\n")
        elif word == "tab":
            if not skipping:
                output.append("\t")
        elif word == "b":
            if not skipping:
                set_format(param != 0, italic)
        elif word == "i":
            if not skipping:
                set_format(bold, param != 0)
        elif word == "plain":
            if not skipping:
                set_format(False, False)
        elif word == "u" and param is not None:
            if not skipping:
                codepoint = param + 65536 if param < 0 else param
                output.append(chr(codepoint))
        elif word == "emdash" and not skipping:
            output.append("\u2014")
        elif word == "endash" and not skipping:
            output.append("\u2013")
        elif word == "bullet" and not skipping:
            output.append("\u2022")

    text = "".join(output)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Ebooks (delegated to the dedicated ebook port)
# ---------------------------------------------------------------------------


def _extract_ebook_text(path: str, ext: str) -> str:
    try:
        from . import ebook
    except ImportError as exc:
        raise RuntimeError(
            "Ebook extraction requires llm_wiki_server.commands.ebook "
            f"(not available yet): {exc}"
        ) from exc
    return ebook.extract_ebook_text(path, ext)


# ---------------------------------------------------------------------------
# read_file / preprocess_file
# ---------------------------------------------------------------------------


def _file_size_or_zero(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _read_file_sync(path: str, extract_images: bool | None, cache_variant: str | None = None) -> str:
    p = Path(path)
    extension = _file_extension(p)

    cached = _read_cache(p, cache_variant)
    if cached is not None:
        return cached

    include_images = True if extract_images is None else extract_images

    if extension == "pdf":
        return _extract_pdf_text(path, include_images)
    if extension == "org":
        return _extract_org_text(path)
    if extension in OFFICE_EXTS:
        return _extract_office_text(path, extension)
    if extension in EBOOK_EXTS:
        return _extract_ebook_text(path, extension)
    if extension in IMAGE_EXTS:
        size = _file_size_or_zero(p)
        return f"[Image: {p.name} ({size / 1024.0:.1f} KB)]"
    if extension in MEDIA_EXTS:
        size = _file_size_or_zero(p)
        return f"[Media: {p.name} ({size / 1048576.0:.1f} MB)]"
    if extension in LEGACY_DOC_EXTS:
        return (
            f"[Document: {p.name} — text extraction not supported for .{extension} format]"
        )

    try:
        raw = p.read_bytes()
    except OSError as exc:
        if not p.exists():
            raise RuntimeError(f"File does not exist: '{path}'") from exc
        raise RuntimeError(
            f"Failed to read file '{path}' as text: {exc} (likely binary, locked, or non-UTF-8)"
        ) from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"Failed to read file '{path}' as text: {exc} (likely binary, locked, or non-UTF-8)"
        ) from exc


async def read_file(
    path: str,
    extract_images: bool | None = None,
    cache_variant: str | None = None,
) -> str:
    """Read a file, extracting text for PDF/Office/Ebook and caching the result.

    ``cache_variant`` scopes the preprocessing cache to one PDF engine, so
    switching engines never reuses another engine's parse.
    """
    return await asyncio.to_thread(_read_file_sync, path, extract_images, cache_variant)


def _preprocess_file_sync(path: str) -> str:
    extension = _file_extension(path)
    if extension == "pdf":
        text = _extract_pdf_text(path, False)
    elif extension == "org":
        text = _extract_org_text(path)
    elif extension in OFFICE_EXTS:
        text = _extract_office_text(path, extension)
    elif extension in EBOOK_EXTS:
        text = _extract_ebook_text(path, extension)
    else:
        return "no preprocessing needed"
    _write_cache(Path(path), text)
    return text


async def preprocess_file(path: str) -> str:
    """Extract text and persist the ``.cache`` siblings; ``"no preprocessing needed"`` otherwise."""
    return await asyncio.to_thread(_preprocess_file_sync, path)


# ---------------------------------------------------------------------------
# Write commands
# ---------------------------------------------------------------------------


@ingest_leases.filesystem_mutation
def _write_file_sync(path: str, contents: str) -> None:
    _require_absolute_path("write_file", path)
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create parent dirs for '{path}': {exc}") from exc
    _mark_app_write_path(p)
    _record_file_version(p, "baseline", "before.ui.write_file")
    try:
        p.write_bytes(contents.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(f"Failed to write file '{path}': {exc}") from exc
    _record_file_version(p, "human", "ui.write_file")
    _mark_app_write_path(p)


async def write_file(path: str, contents: str) -> None:
    """Create parent directories and write ``contents`` as UTF-8."""
    await asyncio.to_thread(_write_file_sync, path, contents)


@ingest_leases.filesystem_mutation
def _write_file_atomic_sync(path: str, contents: str) -> None:
    _require_absolute_path("write_file_atomic", path)
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create parent dirs for '{path}': {exc}") from exc

    file_name = p.name or "llm-wiki-file"
    tmp_path = p.with_name(f".{file_name}.{time.time_ns()}.tmp")

    _mark_app_write_path(tmp_path)
    _mark_app_write_path(p)
    _record_file_version(p, "baseline", "before.ui.write_file_atomic")
    try:
        tmp_path.write_bytes(contents.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(f"Failed to write temp file '{tmp_path}': {exc}") from exc

    try:
        os.replace(tmp_path, p)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise RuntimeError(
            f"Failed to move temp file '{tmp_path}' to '{path}': {exc}"
        ) from exc
    _record_file_version(p, "human", "ui.write_file_atomic")
    _mark_app_write_path(p)


async def write_file_atomic(path: str, contents: str) -> None:
    """Write via a sibling ``.tmp`` file plus ``os.replace``."""
    await asyncio.to_thread(_write_file_atomic_sync, path, contents)


@ingest_leases.filesystem_mutation
def _write_file_base64_sync(path: str, base64: str) -> None:
    _require_absolute_path("write_file_base64", path)
    try:
        data = b64decode(base64, validate=True)
    except (BinasciiError, ValueError) as exc:
        raise ValueError(f"Invalid base64 for '{path}': {exc}") from exc
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create parent dirs for '{path}': {exc}") from exc
    _mark_app_write_path(p)
    try:
        p.write_bytes(data)
    except OSError as exc:
        raise RuntimeError(f"Failed to write binary file '{path}': {exc}") from exc
    _mark_app_write_path(p)


async def write_file_base64(path: str, base64: str) -> None:
    """Decode standard base64 and write the raw bytes."""
    await asyncio.to_thread(_write_file_base64_sync, path, base64)


# ---------------------------------------------------------------------------
# Stat / read-as-base64
# ---------------------------------------------------------------------------


def _get_file_modified_time_sync(path: str) -> int:
    try:
        metadata = Path(path).stat()
    except OSError as exc:
        raise RuntimeError(f"Failed to get metadata for '{path}': {exc}") from exc
    modified_ns = metadata.st_mtime_ns
    if modified_ns < 0:
        raise RuntimeError(f"Time error for '{path}': timestamp precedes the UNIX epoch")
    return modified_ns // 1_000_000


async def get_file_modified_time(path: str) -> int:
    """Last modification time in milliseconds since the Unix epoch."""
    return await asyncio.to_thread(_get_file_modified_time_sync, path)


def _get_file_size_sync(path: str) -> int:
    try:
        return Path(path).stat().st_size
    except OSError as exc:
        raise RuntimeError(f"Failed to get metadata for '{path}': {exc}") from exc


async def get_file_size(path: str) -> int:
    """Size in bytes."""
    return await asyncio.to_thread(_get_file_size_sync, path)


def _get_file_md5_sync(path: str) -> str:
    try:
        handle = open(path, "rb")  # noqa: SIM115 - mirrors Rust's explicit File::open
    except OSError as exc:
        raise RuntimeError(f"Failed to open file '{path}': {exc}") from exc
    hasher = hashlib.md5()
    with handle:
        while True:
            try:
                chunk = handle.read(_MD5_CHUNK)
            except OSError as exc:
                raise RuntimeError(f"Failed to read file '{path}': {exc}") from exc
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


async def get_file_md5(path: str) -> str:
    """Hex MD5 of the file, streamed in 64 KiB chunks."""
    return await asyncio.to_thread(_get_file_md5_sync, path)


def _read_file_as_base64_sync(path: str) -> dict[str, str]:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise RuntimeError(f"Failed to read '{path}': {exc}") from exc
    mime_type = MIME_BY_EXT.get(_file_extension(path), "application/octet-stream")
    return {"base64": b64encode(data).decode("ascii"), "mimeType": mime_type}


async def read_file_as_base64(path: str) -> dict[str, str]:
    """``{"base64": ..., "mimeType": ...}`` (Rust ``FileBase64``, camelCase)."""
    return await asyncio.to_thread(_read_file_as_base64_sync, path)


def _file_exists_sync(path: str) -> bool:
    return Path(path).exists()


async def file_exists(path: str) -> bool:
    """Cheap existence check (no classification, no read)."""
    return await asyncio.to_thread(_file_exists_sync, path)


# ---------------------------------------------------------------------------
# Directory listing
# ---------------------------------------------------------------------------


def _entry_is_visible(name: str, include_hidden: bool) -> bool:
    return include_hidden or not name.startswith(".")


def _build_tree(
    directory: Path,
    depth: int,
    max_depth: int,
    include_hidden: bool,
) -> list[dict[str, Any]]:
    if depth >= max_depth:
        return []

    try:
        with os.scandir(directory) as scanner:
            candidates = [
                entry for entry in scanner if _entry_is_visible(entry.name, include_hidden)
            ]
    except OSError as exc:
        raise RuntimeError(f"Failed to read directory '{directory}': {exc}") from exc

    described: list[tuple[str, str, bool]] = []
    for entry in candidates:
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        described.append((entry.name, entry.path, is_dir))
    described.sort(key=lambda item: (0 if item[2] else 1, item[0]))

    nodes: list[dict[str, Any]] = []
    for name, entry_path, is_dir in described:
        children: list[dict[str, Any]] | None = None
        if is_dir:
            kids = _build_tree(Path(entry_path), depth + 1, max_depth, include_hidden)
            children = kids or None
        node: dict[str, Any] = {
            "name": name,
            "path": _forward_slashes(entry_path),
            "is_dir": is_dir,
        }
        if children is not None:
            node["children"] = children
        nodes.append(node)
    return nodes


def _list_directory_sync(
    path: str,
    include_hidden: bool | None,
    max_depth: int | None,
) -> list[dict[str, Any]]:
    include = False if include_hidden is None else include_hidden
    depth_limit = _DEFAULT_MAX_DEPTH if max_depth is None else max(1, min(max_depth, 30))

    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"Path does not exist: '{path}'")
    if not p.is_dir():
        raise RuntimeError(f"Path is not a directory: '{path}'")
    return _build_tree(p, 0, depth_limit, include)


async def list_directory(
    path: str,
    include_hidden: bool | None = None,
    max_depth: int | None = None,
) -> list[dict[str, Any]]:
    """``FileNode`` tree: ``name``/``path``/``is_dir`` plus optional ``children``."""
    return await asyncio.to_thread(_list_directory_sync, path, include_hidden, max_depth)


# ---------------------------------------------------------------------------
# Copy / delete / mkdir
# ---------------------------------------------------------------------------


@ingest_leases.filesystem_mutation
def _copy_file_sync(source: str, destination: str) -> None:
    dest = Path(destination)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create parent dirs: {exc}") from exc
    _mark_app_write_path(dest)
    try:
        shutil.copy(source, destination)
    except (OSError, shutil.SameFileError) as exc:
        raise RuntimeError(f"Failed to copy '{source}' to '{destination}': {exc}") from exc
    _mark_app_write_path(dest)


async def copy_file(source: str, destination: str) -> None:
    """Copy one file, creating the destination's parent directories."""
    await asyncio.to_thread(_copy_file_sync, source, destination)


def _copy_recursive(source: Path, destination: Path, copied: list[str]) -> None:
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create dir '{destination}': {exc}") from exc

    try:
        with os.scandir(source) as scanner:
            entries = list(scanner)
    except OSError as exc:
        raise RuntimeError(f"Failed to read dir '{source}': {exc}") from exc

    for entry in entries:
        if entry.name.startswith("."):
            continue
        dest_path = destination / entry.name
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        if is_dir:
            _copy_recursive(Path(entry.path), dest_path, copied)
            continue
        try:
            shutil.copy(entry.path, dest_path)
        except (OSError, shutil.SameFileError) as exc:
            raise RuntimeError(f"Failed to copy '{entry.path}': {exc}") from exc
        _mark_app_write_path(dest_path)
        copied.append(_forward_slashes(dest_path))


@ingest_leases.filesystem_mutation
def _copy_directory_sync(source: str, destination: str) -> list[str]:
    src = Path(source)
    dest = Path(destination)
    _mark_app_write_path(dest)
    if not src.is_dir():
        raise RuntimeError(f"'{source}' is not a directory")
    copied: list[str] = []
    _copy_recursive(src, dest, copied)
    return copied


async def copy_directory(source: str, destination: str) -> list[str]:
    """Recursively copy, skipping dot entries at every level.

    Returns the copied destination paths with forward slashes (Rust returns
    ``Vec<String>``).
    """
    return await asyncio.to_thread(_copy_directory_sync, source, destination)


def _is_windows_transient_delete_error(exc: OSError) -> bool:
    if os.name != "nt":
        return False
    if getattr(exc, "winerror", None) in _WINDOWS_TRANSIENT_WINERRORS:
        return True
    return isinstance(exc, PermissionError)


def _remove_path_with_retry(path: str, is_dir: bool) -> None:
    last_error: OSError | None = None
    for attempt in range(_DELETE_ATTEMPTS):
        try:
            if is_dir:
                shutil.rmtree(path)
            else:
                os.remove(path)
            return
        except OSError as exc:
            if attempt < _DELETE_ATTEMPTS - 1 and _is_windows_transient_delete_error(exc):
                last_error = exc
                time.sleep(0.25 * (2**attempt))
                continue
            raise
    raise last_error if last_error is not None else OSError("delete failed")


@ingest_leases.filesystem_mutation
def _delete_file_sync(path: str) -> None:
    p = Path(path)
    _mark_app_write_path(p)
    # ``is_dir`` follows symlinks like Rust's ``Path::is_dir``, but
    # ``remove_dir_all`` deletes the link itself — hence the symlink guard.
    is_dir = p.is_dir() and not p.is_symlink()
    try:
        _remove_path_with_retry(path, is_dir)
    except OSError as exc:
        label = "directory" if is_dir else "file"
        raise RuntimeError(f"Failed to delete {label} '{path}': {exc}") from exc
    _mark_app_write_path(p)


async def delete_file(path: str) -> None:
    """Delete a file or a directory tree, with the Windows retry schedule."""
    await asyncio.to_thread(_delete_file_sync, path)


@ingest_leases.filesystem_mutation
def _create_directory_sync(path: str) -> None:
    _require_absolute_path("create_directory", path)
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create directory '{path}': {exc}") from exc


async def create_directory(path: str) -> None:
    """``mkdir -p`` with the Rust absolute-path guard."""
    await asyncio.to_thread(_create_directory_sync, path)


# ---------------------------------------------------------------------------
# find_related_wiki_pages
# ---------------------------------------------------------------------------


def _collect_related_pages(directory: Path, source_name: str, results: list[str]) -> None:
    try:
        with os.scandir(directory) as scanner:
            entries = list(scanner)
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc

    file_name = Path(source_name).name or source_name
    file_name_lower = file_name.lower()
    parts = file_name.split(".")
    file_stem = ".".join(parts[:-1]) if len(parts) > 1 else ""
    file_stem_lower = file_stem.lower() if file_stem else file_name_lower

    for entry in entries:
        entry_path = Path(entry.path)
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        if is_dir:
            _collect_related_pages(entry_path, source_name, results)
            continue
        if entry_path.suffix != ".md":
            continue
        fname = entry.name
        if fname in ("index.md", "log.md", "overview.md"):
            continue

        try:
            content = entry_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        content_lower = content.lower()

        sources_match = (
            f'"{file_name_lower}"' in content_lower or f"'{file_name_lower}'" in content_lower
        )

        is_in_sources_dir = "sources" in entry_path.parts
        is_source_summary = is_in_sources_dir and fname.lower().startswith(file_stem_lower)

        frontmatter_match = False
        if content.startswith("---\n"):
            frontmatter_end = content.find("\n---", 4)
            if frontmatter_end >= 0:
                frontmatter = content[4:frontmatter_end].lower()
                in_sources_block = False
                for line in frontmatter.split("\n"):
                    if line.startswith("sources:"):
                        if file_name_lower in line:
                            frontmatter_match = True
                            break
                        in_sources_block = True
                        continue
                    if not in_sources_block:
                        continue
                    # Continuation lines of a YAML list are indented; an
                    # un-indented line leaves the sources block.
                    if line == "" or line.startswith(" ") or line.startswith("\t"):
                        if file_name_lower in line:
                            frontmatter_match = True
                            break
                    else:
                        in_sources_block = False

        if sources_match or is_source_summary or frontmatter_match:
            results.append(_forward_slashes(entry_path))


def _find_related_wiki_pages_sync(project_path: str, source_name: str) -> list[str]:
    wiki_dir = Path(project_path) / "wiki"
    if not wiki_dir.is_dir():
        return []
    related: list[str] = []
    _collect_related_pages(wiki_dir, source_name, related)
    return related


async def find_related_wiki_pages(project_path: str, source_name: str) -> list[str]:
    """Wiki pages whose sources metadata references ``source_name``."""
    return await asyncio.to_thread(_find_related_wiki_pages_sync, project_path, source_name)


# ---------------------------------------------------------------------------
# apply_text_selection_edit
# ---------------------------------------------------------------------------


def _apply_text_selection_edit_sync(
    project_path: str,
    file_path: str,
    prefix: str,
    selected_text: str,
    suffix: str,
    replacement: str,
) -> str:
    try:
        project = Path(project_path).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve project path: {exc}") from exc
    try:
        target = Path(file_path).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve selected file: {exc}") from exc
    if not target.is_relative_to(project) or not target.is_file():
        raise ValueError("Selection edit target must be an existing file inside the project")

    try:
        current = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Failed to read selection edit target: {exc}") from exc

    if current != f"{prefix}{selected_text}{suffix}":
        raise ValueError(
            "The file changed after the selection was captured. Re-select the text before "
            "applying the Agent suggestion."
        )

    updated = f"{prefix}{replacement}{suffix}"
    _mark_app_write_path(target)
    _record_file_version(target, "baseline", "before.agent.selection_edit")
    try:
        target.write_bytes(updated.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(f"Failed to apply Agent selection edit: {exc}") from exc
    _record_file_version(target, "agent", "agent.selection_edit")
    _mark_app_write_path(target)
    return updated


async def apply_text_selection_edit(
    project_path: str,
    file_path: str,
    prefix: str,
    selected_text: str,
    suffix: str,
    replacement: str,
) -> str:
    """Replace one Agent-proposed selection, rejecting stale snapshots."""
    return await asyncio.to_thread(
        _apply_text_selection_edit_sync,
        project_path,
        file_path,
        prefix,
        selected_text,
        suffix,
        replacement,
    )


# ---------------------------------------------------------------------------
# create_missing_wiki_page
# ---------------------------------------------------------------------------


def _is_control_char(character: str) -> bool:
    return unicodedata.category(character) == "Cc"


def _safe_missing_page_stem(title: str) -> str:
    replaced: list[str] = []
    for character in title:
        if _is_control_char(character) or character in '<>:"/\\|?*':
            replaced.append("-")
        elif character.isspace():
            replaced.append(" ")
        else:
            replaced.append(character)
    stem = "".join(replaced)
    while "--" in stem:
        stem = stem.replace("--", "-")
    stem = stem.strip(" .-")
    if not stem:
        stem = "untitled"
    device = _ascii_upper(stem.split(".")[0])
    is_reserved = device in ("CON", "PRN", "AUX", "NUL") or (
        len(device) == 4
        and (device.startswith("COM") or device.startswith("LPT"))
        and device[3].isdigit()
        and device[3] != "0"
    )
    if is_reserved:
        stem = f"page-{stem}"
    return stem[:120]


def _create_missing_wiki_page_sync(
    project_path: str,
    title: str,
    content: str | None,
) -> str:
    try:
        project = Path(project_path).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve project path: {exc}") from exc

    trimmed_title = title.strip()
    if not trimmed_title or len(trimmed_title) > _MAX_MISSING_PAGE_TITLE:
        raise ValueError("Missing-link page title must contain 1 to 200 characters")

    normalized = "".join(" " if _is_control_char(ch) else ch for ch in trimmed_title)
    page_title = normalized.strip()

    if content is not None and len(content.encode("utf-8")) > _MAX_MISSING_PAGE_CONTENT:
        raise ValueError("Missing-link page content exceeds the 2 MB limit")

    try:
        canonical_wiki = (project / "wiki").resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve wiki directory: {exc}") from exc
    if not canonical_wiki.is_relative_to(project):
        raise ValueError("Wiki directory escapes the project boundary")

    directory = canonical_wiki / "concepts"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create wiki concepts directory: {exc}") from exc
    try:
        canonical_directory = directory.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve wiki concepts directory: {exc}") from exc
    if not canonical_directory.is_relative_to(project):
        raise ValueError("Wiki concepts directory escapes the project boundary")

    base = _safe_missing_page_stem(page_title)
    target = canonical_directory / f"{base}.md"
    for suffix_number in range(2, 10_000):
        if not target.exists():
            break
        target = canonical_directory / f"{base}-{suffix_number}.md"
    if target.exists():
        raise RuntimeError("Could not allocate a unique wiki page filename")

    today = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
    escaped_title = page_title.replace('"', '\\"')
    default_content = (
        f"---\ntype: concept\ntitle: \"{escaped_title}\"\ncreated: {today}\n"
        f"updated: {today}\ntags: []\nrelated: []\n---\n\n# {page_title}\n"
    )
    body = content if content is not None and content.strip() else default_content

    _mark_app_write_path(target)
    try:
        handle = open(target, "xb")  # noqa: SIM115 - mirrors OpenOptions::create_new
    except OSError as exc:
        raise RuntimeError(f"Failed to reserve missing-link page: {exc}") from exc
    try:
        with handle:
            handle.write(body.encode("utf-8"))
    except OSError as exc:
        with contextlib.suppress(OSError):
            target.unlink()
        raise RuntimeError(f"Failed to create missing-link page: {exc}") from exc

    _record_file_version(target, "agent", "wiki.missing_link.create")
    _mark_app_write_path(target)
    try:
        relative = target.relative_to(project)
    except ValueError as exc:
        raise RuntimeError("Created page escaped the project boundary") from exc
    return _forward_slashes(relative)


async def create_missing_wiki_page(
    project_path: str,
    title: str,
    content: str | None = None,
) -> str:
    """Create ``wiki/concepts/<safe title>.md`` and return the project-relative path."""
    return await asyncio.to_thread(
        _create_missing_wiki_page_sync, project_path, title, content
    )
