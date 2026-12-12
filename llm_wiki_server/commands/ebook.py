"""Safe, cross-platform ebook text extraction — Python port of
``src-tauri/src/commands/ebook.rs`` (383 lines including Rust unit tests).

The extractor returns one Markdown-shaped document so the ingest, chunking,
embedding, and preview pipelines need no ebook-specific branch. EPUB spine
order is authoritative. MOBI support is limited to DRM-free files, mirroring
the Rust module's stance.

Aligned with Rust
-----------------
* Public entry point ``extract_ebook_text(path, extension)`` (same name and
  signature as ``fs.rs``'s delegated call), plus thin ``extract_epub_markdown``
  / ``extract_mobi_markdown`` wrappers and ``extract_ebook_markdown`` (dispatch
  by suffix). Return type is a single ``str`` like Rust's ``String``.
* Limits: 100 MB source file, 10,000 EPUB entries, 512 MB expanded EPUB bytes,
  200x EPUB compression-ratio ceiling (entries > 1 MB), 16 MB per chapter,
  32 MB extracted text, 10,000 spine chapters.
* EPUB archive validation order and messages: non-file path, oversized file,
  ``Invalid EPUB ZIP container``, entry count, unsafe archive path (absolute,
  drive-prefixed, or ``..`` component), text-entry size, expanded size,
  compression ratio. ``is_epub_text_entry`` accepts html/htm/xhtml/xml
  case-insensitively.
* EPUB metadata lookup order: ``title`` trimmed with empty fallback to the file
  stem, then ``creator`` / ``language`` / ``publisher`` trimmed when present.
* EPUB iteration follows ``book.spine`` order, skips entries whose media type
  contains neither ``html`` nor ``xml``, skips empty chapters, and appends
  exactly ``"\\n\\n## Chapter {n} · {path}\\n\\n{text}"``. The heading is the
  manifest path sanitized by ``safe_heading_text`` (240 chars, control
  characters → space, whitespace collapsed). "EPUB contains no extractable
  chapter text" is raised when every spine entry is skipped.
* Header bytes are identical: ``"# {title}\\n\\n## Book metadata\\n\\n"``,
  ``- Format: EPUB|MOBI``, optional ``- Author:`` / ``- Language:`` /
  ``- Publisher:`` lines, then ``"\\n## Contents"``.
* ``safe_inline_text`` truncation lengths (title 500, author 1,000, language
  100, publisher 1,000, chapter heading 240) and its control-character /
  whitespace normalization, including the 1-byte ``is_control`` == Unicode
  category ``Cc`` semantics.
* Byte-accurate output accounting: ``push_bounded`` compares UTF-8 byte lengths
  against the 32 MB cap before appending, like Rust's ``String::len()``.
* MOBI safety checks in Rust order: parse failure text
  ``Failed to parse MOBI '<path>': ...``, encryption rejection
  (``Encrypted/DRM-protected MOBI files are not supported``), declared
  ``text_length`` cap (``MOBI declares more than 32 MB of text``), title
  trimmed with file-stem fallback, HTML detection via a literal ``'<'``,
  empty-text rejection (``MOBI contains no extractable text``).
* MOBI metadata semantics: title prefers EXTH 503 then the 32-byte PalmDB
  database name (the ``mobi`` crate never reads the MOBI full-name record),
  author is EXTH 100, publisher is EXTH 101, all three decoded UTF-8-lossily
  regardless of the text encoding, and the language line reproduces Rust's
  ``format!("{:?}", document.language())`` — the debug name of the
  ``headers::Language`` enum wrapped in ``Some(...)``, e.g.
  ``- Language: Some(English)`` and ``Some(Neutral)`` when the locale byte is 0.
* MOBI content assembly mirrors the ``mobi`` crate: decompress every readable
  record from ``first_content_record`` up to ``first_non_book_index`` (record
  count when the index is 0/``0xFFFFFFFF``), concatenate, decode strict first
  and fall back to lossy (``U+FFFD`` replacements), no per-record trailing-entry
  stripping and no ``text_length`` truncation — the Rust crate does neither.
* PalmDOC LZ77 decompression (literal, ``0x01..0x08`` back-reference copy,
  ``0x09..0x7F`` literal, ``0x80..0xBF`` distance/length pair, ``0xC0..0xFF``
  space + byte) and the uncompressed path.

Known gaps / deliberate divergences
-----------------------------------
* HTML→Markdown fidelity is lower: Rust uses the ``html2text`` crate 0.17.1
  (width 120, ``xml`` feature); Python has no installed ``html2text``/
  ``markdownify``/``beautifulsoup4``, so a local ``html.parser``-based
  converter emits headings (``#``), ``**bold**``, ``*italic*``, ``` `code` ```,
  ``[text](url)``, ``![alt](src)``, ``-``/``1.`` lists, 4-space-indented
  ``<pre>`` blocks and wraps paragraphs at 120 columns. Entity decoding,
  ``<script>``/``<style>``/``<head>`` suppression, tag-stripping (no markup
  execution) match the Rust intent, but table cell layout, definition lists,
  and html2text's exact blank-line/emphasis corner cases differ.
* Invalid UTF-8 in EPUB XHTML raises
  ``Failed to convert ebook HTML to text: ...`` after a strict UTF-8 decode
  instead of html2text's own decode error; the message suffix differs.
* EPUB chapter paths come from ``ebooklib``'s ``EpubHtml.file_name`` (manifest
  href, e.g. ``chapter.xhtml`` / ``OEBPS/chapter.xhtml`` depending on how the
  package resolves hrefs) rather than the ``epub`` crate's zip entry path.
  ``ebooklib`` also never returns a mime type for entries whose manifest lacks
  ``media-type``; those are skipped exactly like Rust's empty-mime branch.
* Zip validation uses ``zipfile``: ``enclosed_name`` is approximated by
  rejecting empty names, leading ``/``, drive prefixes, and ``..`` path
  components (both ``/`` and ``\\`` separators). Rust's ``saturating_add``
  expanded-size accumulation is a plain ``int`` sum (no overflow possible).
* MOBI parsing is a minimal local PalmDB/PalmDOC reader, not the ``mobi``
  crate. Supported: PalmDB ``BOOKMOBI`` containers, PalmDOC header, MOBI
  header (length, text encoding, locale byte, ``first_content_record``,
  ``first_non_book_index``, EXTH flags, EXTH records), uncompressed and
  PalmDOC-compressed text records, UTF-8 and CP1252 text encodings. AZW/AZW3
  files that follow this layout are read via their MOBI6 text section.
* Unsupported MOBI variants raise ``RuntimeError`` instead of producing text:
  HUFF/CDIC compression (``0x4448``) — Rust instead reports
  ``MOBI contains no extractable text`` because ``content_as_string_lossy``
  swallows the Huffman failure and yields an empty string; and any
  ``compression`` value outside ``{1, 2, 17480}``. DRM (encryption type != 0)
  is rejected with the Rust message before compression is inspected.
* MOBI trailing-entry bytes are not stripped (the Rust crate does not strip
  them either), so a trailing-entry-enabled book may end records with a few
  stray bytes; ``text_length`` is only used for the size check. KF8-only
  (AZW3) books whose MOBI6 section is an empty stub raise
  ``MOBI contains no extractable text``.
* MOBI language names are computed from the locale byte via the ``mobi``
  crate's own 77-variant table (``headers::Language``); an unknown code maps
  to ``Unknown``. The rendered ``Some(...)`` wrapper reproduces Rust's debug
  formatting, including its odd ``Some(Unknown)`` default.
* Filesystem error text: Python's ``OSError``/``ZipFile`` messages replace
  Rust's ``(os error N)`` suffixes; the surrounding message text is kept.
* ``ebooklib`` is imported lazily so importing this module never fails when the
  dependency is absent; the first EPUB call raises a ``RuntimeError`` naming
  the missing package instead.
"""

from __future__ import annotations

import logging
import re
import struct
import textwrap
import unicodedata
import zipfile
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_EBOOK_BYTES = 100 * 1024 * 1024
MAX_EPUB_ENTRIES = 10_000
MAX_EPUB_EXPANDED_BYTES = 512 * 1024 * 1024
MAX_EPUB_COMPRESSION_RATIO = 200
MAX_EPUB_CHAPTER_BYTES = 16 * 1024 * 1024
MAX_EXTRACTED_TEXT_BYTES = 32 * 1024 * 1024
MAX_CHAPTERS = 10_000

_HTML_WIDTH = 120

_EPUB_TEXT_SUFFIXES = frozenset({"html", "htm", "xhtml", "xml"})

# ``mobi::headers::Language`` codes (``impl From<u8> for Language``).
_MOBI_LANGUAGES: dict[int, str] = {
    0: "Neutral",
    54: "Afrikaans",
    28: "Albanian",
    1: "Arabic",
    43: "Armenian",
    77: "Assamese",
    44: "Azeri",
    45: "Basque",
    35: "Belarusian",
    69: "Bengali",
    2: "Bulgarian",
    3: "Catalan",
    4: "Chinese",
    5: "Czech",
    6: "Danish",
    19: "Dutch",
    9: "English",
    37: "Estonian",
    56: "Faeroese",
    41: "Farsi",
    11: "Finnish",
    12: "French",
    55: "Georgian",
    7: "German",
    8: "Greek",
    71: "Gujarati",
    13: "Hebrew",
    57: "Hindi",
    14: "Hungarian",
    15: "Icelandic",
    33: "Indonesian",
    16: "Italian",
    17: "Japanese",
    75: "Kannada",
    63: "Kazak",
    87: "Konkani",
    18: "Korean",
    38: "Latvian",
    39: "Lithuanian",
    47: "Macedonian",
    62: "Malay",
    76: "Malayalam",
    58: "Maltese",
    78: "Marathi",
    97: "Nepali",
    20: "Norwegian",
    72: "Oriya",
    21: "Polish",
    22: "Portuguese",
    70: "Punjabi",
    23: "Rhaetoromanic",
    24: "Romanian",
    25: "Russian",
    59: "Sami",
    79: "Sanskrit",
    26: "Serbian",
    27: "Slovak",
    36: "Slovenian",
    46: "Sorbian",
    10: "Spanish",
    48: "Sutu",
    65: "Swahili",
    29: "Swedish",
    73: "Tamil",
    68: "Tatar",
    74: "Telugu",
    30: "Thai",
    49: "Tsonga",
    50: "Tswana",
    31: "Turkish",
    34: "Ukrainian",
    32: "Urdu",
    67: "Uzbek",
    42: "Vietnamese",
    52: "Xhosa",
    53: "Zulu",
}

_MOBI_EXTH_AUTHOR = 100
_MOBI_EXTH_PUBLISHER = 101
_MOBI_EXTH_TITLE = 503
_MOBI_EXTH_FLAG = 0x40
_MOBI_NULL_INDEX = 0xFFFF_FFFF
_MOBI_COMPRESSION_NONE = 1
_MOBI_COMPRESSION_PALMDOC = 2
_MOBI_COMPRESSION_HUFF = 0x4448


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_ebook_text(path: str, extension: str) -> str:
    """Validate ``path`` and extract Markdown according to ``extension``.

    Mirrors ``ebook::extract_ebook_text`` — the file is validated first, then
    dispatched on the lowercase extension supplied by the caller (``fs.py``
    passes the already-lowercased suffix). Unknown extensions fail with the
    Rust message ``Unsupported ebook format: .{extension}``.
    """
    _validate_source_file(path)
    if extension == "epub":
        return extract_epub_markdown(path)
    if extension == "mobi":
        return extract_mobi_markdown(path)
    raise RuntimeError(f"Unsupported ebook format: .{extension}")


def extract_ebook_markdown(path: str) -> str:
    """Dispatch on the file suffix (``.epub`` / ``.mobi`` after validation)."""
    extension = Path(path).suffix.lstrip(".").lower()
    return extract_ebook_text(path, extension)


def extract_epub_markdown(path: str) -> str:
    """Extract an EPUB (spine order) into the Rust Markdown layout."""
    _validate_source_file(path)
    _validate_epub_archive(path)
    return _extract_epub(path)


def extract_mobi_markdown(path: str) -> str:
    """Extract a DRM-free MOBI using the minimal local PalmDOC reader."""
    _validate_source_file(path)
    return _extract_mobi(path)


# ---------------------------------------------------------------------------
# Source validation
# ---------------------------------------------------------------------------


def _validate_source_file(path: str) -> None:
    candidate = Path(path)
    try:
        metadata = candidate.stat()
    except OSError as error:
        raise RuntimeError(f"Failed to inspect ebook '{path}': {error}") from error
    if not candidate.is_file():
        raise RuntimeError(f"Ebook path is not a file: '{path}'")
    if metadata.st_size > MAX_EBOOK_BYTES:
        raise RuntimeError(
            f"Ebook exceeds the {MAX_EBOOK_BYTES // 1024 // 1024} MB extraction limit"
        )


def _validate_epub_archive(path: str) -> None:
    try:
        archive = zipfile.ZipFile(path)
    except OSError as error:
        raise RuntimeError(f"Failed to open EPUB '{path}': {error}") from error
    except zipfile.BadZipFile as error:
        raise RuntimeError(f"Invalid EPUB ZIP container: {error}") from error

    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_EPUB_ENTRIES:
            raise RuntimeError(
                f"EPUB contains too many archive entries ({len(entries)} > {MAX_EPUB_ENTRIES})"
            )
        expanded = 0
        for entry in entries:
            if not _is_safe_archive_name(entry.filename):
                raise RuntimeError(
                    f"EPUB contains an unsafe archive path: {entry.filename}"
                )
            if _is_epub_text_entry(entry.filename) and entry.file_size > MAX_EPUB_CHAPTER_BYTES:
                raise RuntimeError(
                    f"EPUB text entry '{entry.filename}' exceeds the "
                    f"{MAX_EPUB_CHAPTER_BYTES // 1024 // 1024} MB safety limit"
                )
            expanded += entry.file_size
            if expanded > MAX_EPUB_EXPANDED_BYTES:
                raise RuntimeError(
                    f"EPUB expanded content exceeds the "
                    f"{MAX_EPUB_EXPANDED_BYTES // 1024 // 1024} MB safety limit"
                )
            compressed = entry.compress_size
            if (
                entry.file_size > 1024 * 1024
                and compressed > 0
                and entry.file_size // compressed > MAX_EPUB_COMPRESSION_RATIO
            ):
                raise RuntimeError(
                    f"EPUB entry has an unsafe compression ratio: {entry.filename}"
                )


def _is_safe_archive_name(name: str) -> bool:
    """Approximate ``zip::read::ZipFile::enclosed_name`` (rejects traversal)."""
    if not name:
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return False
    if re.match(r"^[A-Za-z]:", normalized):
        return False
    return all(part != ".." for part in normalized.split("/"))


def _is_epub_text_entry(name: str) -> bool:
    suffix = Path(name.replace("\\", "/")).suffix.lstrip(".").lower()
    return suffix in _EPUB_TEXT_SUFFIXES


# ---------------------------------------------------------------------------
# EPUB
# ---------------------------------------------------------------------------


def _extract_epub(path: str) -> str:
    epub = _import_ebooklib()
    try:
        book = epub.read_epub(path)
    except Exception as error:  # noqa: BLE001 - mirrored as a single Rust message
        raise RuntimeError(f"Failed to parse EPUB '{path}': {error}") from error

    title = _book_meta(book, "title") or ""
    title = title.strip() or _file_stem(path)
    author = _book_meta(book, "creator")
    language = _book_meta(book, "language")
    publisher = _book_meta(book, "publisher")

    output = _ebook_header(title, author, language, publisher, "epub")
    spine = list(getattr(book, "spine", []) or [])
    chapter_count = min(len(spine), MAX_CHAPTERS)
    extracted_chapters = 0
    for index in range(chapter_count):
        item_ref = spine[index]
        item_id = item_ref[0] if isinstance(item_ref, (tuple, list)) else item_ref
        item = book.get_item_with_id(item_id)
        if item is None:
            continue
        chapter_path = str(getattr(item, "file_name", "") or f"chapter-{index + 1}")
        mime = str(getattr(item, "media_type", "") or "")
        if "html" not in mime and "xml" not in mime:
            continue
        try:
            payload = item.get_content()
        except Exception as error:  # noqa: BLE001 - Rust skips unreadable entries
            logger.debug("Skipping unreadable EPUB entry %s: %s", chapter_path, error)
            continue
        raw = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
        if len(raw) > MAX_EPUB_CHAPTER_BYTES:
            raise RuntimeError(
                f"EPUB chapter {index + 1} exceeds the "
                f"{MAX_EPUB_CHAPTER_BYTES // 1024 // 1024} MB safety limit"
            )
        text = _html_to_text(raw)
        if not text.strip():
            continue
        heading = _safe_heading_text(chapter_path)
        output = _push_bounded(
            output, f"\n\n## Chapter {index + 1} · {heading}\n\n{text.strip()}"
        )
        extracted_chapters += 1

    if extracted_chapters == 0:
        raise RuntimeError("EPUB contains no extractable chapter text")
    return output


def _book_meta(book: Any, name: str) -> str | None:
    try:
        values = book.get_metadata("DC", name)
    except Exception:  # noqa: BLE001 - missing namespace/field behaves like mdata None
        return None
    if not values:
        return None
    value = values[0]
    if isinstance(value, (tuple, list)):
        value = value[0] if value else ""
    if not isinstance(value, str):
        return None
    return value.strip()


def _import_ebooklib() -> Any:
    try:
        from ebooklib import epub
    except ImportError as error:
        raise RuntimeError(
            "EPUB extraction requires the 'ebooklib' package "
            f"(not installed or not importable): {error}"
        ) from error
    return epub


# ---------------------------------------------------------------------------
# MOBI
# ---------------------------------------------------------------------------


def _extract_mobi(path: str) -> str:
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise RuntimeError(f"Failed to inspect ebook '{path}': {error}") from error
    document = _parse_mobi(data, path)
    if document.text_length > MAX_EXTRACTED_TEXT_BYTES:
        raise RuntimeError(
            f"MOBI declares more than {MAX_EXTRACTED_TEXT_BYTES // 1024 // 1024} MB of text"
        )

    title = document.title.strip() or _file_stem(path)
    language = f"Some({document.language})"
    raw_text = document.text
    text = _html_to_text(raw_text.encode("utf-8")) if "<" in raw_text else raw_text
    if not text.strip():
        raise RuntimeError("MOBI contains no extractable text")

    output = _ebook_header(title, document.author, language, document.publisher, "mobi")
    output = _push_bounded(output, f"\n\n{text.strip()}")
    return output


class _MobiDocument:
    """Minimal MOBI view: metadata plus decoded text records."""

    __slots__ = ("title", "author", "publisher", "language", "text_length", "text")

    def __init__(
        self,
        *,
        title: str,
        author: str | None,
        publisher: str | None,
        language: str,
        text_length: int,
        text: str,
    ) -> None:
        self.title = title
        self.author = author
        self.publisher = publisher
        self.language = language
        self.text_length = text_length
        self.text = text


def _parse_mobi(data: bytes, path: str) -> _MobiDocument:
    def fail(detail: str) -> RuntimeError:
        return RuntimeError(f"Failed to parse MOBI '{path}': {detail}")

    if len(data) < 78:
        raise fail("file is shorter than the PalmDB header")
    if data[60:68] != b"BOOKMOBI":
        raise fail("missing PalmDB 'BOOKMOBI' type/creator signature")

    record_count = struct.unpack_from(">H", data, 76)[0]
    if record_count == 0:
        raise fail("PalmDB declares no records")
    offsets: list[int] = []
    for index in range(record_count):
        start = 78 + index * 8
        if start + 4 > len(data):
            raise fail("truncated PalmDB record table")
        offsets.append(struct.unpack_from(">I", data, start)[0])
    records = _pdb_records(data, offsets, fail)
    record0 = records[0]
    if len(record0) < 16:
        raise fail("PalmDOC header is truncated")

    compression, _, text_length, _text_records, _, encryption = struct.unpack_from(
        ">HHIHHH", record0, 0
    )
    if encryption != 0:
        raise RuntimeError("Encrypted/DRM-protected MOBI files are not supported")
    if compression == _MOBI_COMPRESSION_HUFF:
        raise RuntimeError(
            "Unsupported MOBI variant: HUFF/CDIC compression (0x4448); "
            "Rust reports 'MOBI contains no extractable text' for this file"
        )
    if compression not in (_MOBI_COMPRESSION_NONE, _MOBI_COMPRESSION_PALMDOC):
        raise RuntimeError(f"Unsupported MOBI variant: compression type {compression}")
    if record0[16:20] != b"MOBI":
        raise fail("missing MOBI header magic at record 0 offset 16")

    header_length = struct.unpack_from(">I", record0, 20)[0]
    if header_length < 24 or 16 + header_length > len(record0):
        raise fail(f"invalid MOBI header length {header_length}")

    def u32(offset: int) -> int | None:
        if offset + 4 > 16 + header_length:
            return None
        return struct.unpack_from(">I", record0, offset)[0]

    def u16(offset: int) -> int | None:
        if offset + 2 > 16 + header_length:
            return None
        return struct.unpack_from(">H", record0, offset)[0]

    text_encoding = u32(28) or 0
    first_non_book_index = u32(80)
    first_content_record = u16(192)
    exth_flags = u32(128) or 0
    language_code = record0[95] if header_length >= 80 else 0

    # ``mobi::ExtHeader::get_record_string_lossy`` is UTF-8-lossy only, and
    # ``Mobi::title`` falls back to the 32-byte PalmDB name for the same reason.
    pdb_name = data[0:32].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    exth: dict[int, bytes] = {}
    if exth_flags & _MOBI_EXTH_FLAG:
        exth = _parse_mobi_exth(record0, 16 + header_length, exth_flags)

    title = _utf8_lossy(exth.get(_MOBI_EXTH_TITLE, b"")).strip() or pdb_name
    author = _optional_mobi(exth.get(_MOBI_EXTH_AUTHOR))
    publisher = _optional_mobi(exth.get(_MOBI_EXTH_PUBLISHER))
    language = _MOBI_LANGUAGES.get(language_code, "Unknown")

    if first_non_book_index in (None, 0, _MOBI_NULL_INDEX):
        read_end = record_count
    else:
        read_end = first_non_book_index
    read_start = first_content_record if first_content_record else 1
    read_end = min(read_end, len(records))
    read_start = min(max(read_start, 1), read_end)

    chunks: list[bytes] = []
    for index in range(read_start, read_end):
        record = records[index]
        if compression == _MOBI_COMPRESSION_PALMDOC:
            chunks.append(_palmdoc_decompress(record))
        else:
            chunks.append(record)
    body = b"".join(chunks)
    text = _decode_mobi(body, text_encoding)
    return _MobiDocument(
        title=title,
        author=author,
        publisher=publisher,
        language=language,
        text_length=int(text_length),
        text=text,
    )


def _pdb_records(
    data: bytes, offsets: list[int], fail: Callable[[str], RuntimeError]
) -> list[bytes]:
    records: list[bytes] = []
    for index, start in enumerate(offsets):
        end = offsets[index + 1] if index + 1 < len(offsets) else len(data)
        if start > end or end > len(data):
            raise fail(f"invalid PalmDB record {index} bounds")
        records.append(data[start:end])
    return records


def _parse_mobi_exth(record0: bytes, start: int, flags: int) -> dict[int, bytes]:
    if (flags & _MOBI_EXTH_FLAG) == 0 or record0[start : start + 4] != b"EXTH":
        return {}
    header = record0[start : start + 12]
    if len(header) < 12:
        return {}
    _, length, count = struct.unpack(">4sII", header)
    end = min(start + length, len(record0))
    cursor = start + 12
    values: dict[int, bytes] = {}
    for _ in range(count):
        if cursor + 8 > end:
            break
        kind, size = struct.unpack_from(">II", record0, cursor)
        if size < 8 or cursor + size > end:
            break
        values.setdefault(kind, record0[cursor + 8 : cursor + size])
        cursor += size
    return values


def _optional_mobi(value: bytes | None) -> str | None:
    if value is None:
        return None
    text = _utf8_lossy(value)
    return text if text.strip() else None


def _utf8_lossy(payload: bytes) -> str:
    return payload.decode("utf-8", errors="replace") if payload else ""


def _decode_mobi(payload: bytes, encoding: int) -> str:
    if not payload:
        return ""
    if encoding == 65001:
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError:
            return payload.decode("utf-8", errors="replace")
    try:
        return payload.decode("cp1252")
    except UnicodeDecodeError:
        return payload.decode("latin-1", errors="replace")


def _palmdoc_decompress(payload: bytes) -> bytes:
    """PalmDOC LZ77 decoder (``Compression::PalmDoc``)."""
    output = bytearray()
    index = 0
    total = len(payload)
    while index < total:
        byte = payload[index]
        index += 1
        if 1 <= byte <= 8:
            output.extend(payload[index : index + byte])
            index += byte
        elif byte <= 0x7F:
            output.append(byte)
        elif byte >= 0xC0:
            output.append(0x20)
            output.append(byte ^ 0x80)
        else:
            if index >= total:
                break
            pair = (byte << 8) | payload[index]
            index += 1
            distance = (pair >> 3) & 0x7FF
            length = (pair & 0x7) + 3
            if distance == 0 or distance > len(output):
                continue
            for _ in range(length):
                output.append(output[-distance])
    return bytes(output)


# ---------------------------------------------------------------------------
# Shared formatting helpers
# ---------------------------------------------------------------------------


def _ebook_header(
    title: str,
    author: str | None,
    language: str | None,
    publisher: str | None,
    fmt: str,
) -> str:
    output = f"# {_safe_inline_text(title, 500)}\n\n"
    output += "## Book metadata\n\n"
    output += f"- Format: {fmt.upper()}\n"
    author = _non_empty(author)
    if author is not None:
        output += f"- Author: {_safe_inline_text(author, 1_000)}\n"
    language = _non_empty(language)
    if language is not None:
        output += f"- Language: {_safe_inline_text(language, 100)}\n"
    publisher = _non_empty(publisher)
    if publisher is not None:
        output += f"- Publisher: {_safe_inline_text(publisher, 1_000)}\n"
    output += "\n## Contents"
    return output


def _push_bounded(output: str, value: str) -> str:
    """Append like Rust's ``push_bounded``; returns the extended document."""
    if len(output.encode("utf-8")) + len(value.encode("utf-8")) > MAX_EXTRACTED_TEXT_BYTES:
        raise RuntimeError(
            f"Extracted ebook text exceeds the "
            f"{MAX_EXTRACTED_TEXT_BYTES // 1024 // 1024} MB safety limit"
        )
    return output + value


def _non_empty(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed or None


def _file_stem(path: str) -> str:
    name = Path(path).name
    if name.startswith(".") and name.count(".") == 1:
        return "Untitled ebook"
    return Path(path).stem or "Untitled ebook"


def _safe_heading_text(value: str) -> str:
    return _safe_inline_text(value, 240)


def _safe_inline_text(value: str, max_chars: int) -> str:
    chars: list[str] = []
    for character in value:
        if len(chars) >= max_chars:
            break
        chars.append(" " if unicodedata.category(character) == "Cc" else character)
    return " ".join("".join(chars).split())


# ---------------------------------------------------------------------------
# HTML → Markdown
# ---------------------------------------------------------------------------

_SKIP_TAGS = frozenset({"script", "style", "head", "noscript", "template"})
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "dl",
        "dd",
        "dt",
        "fieldset",
        "figure",
        "figcaption",
        "footer",
        "form",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_INLINE_MARKERS = {
    "b": "**",
    "strong": "**",
    "i": "*",
    "em": "*",
    "code": "`",
    "samp": "`",
    "tt": "`",
    "kbd": "`",
}


class _HtmlToMarkdown(HTMLParser):
    """Small HTML→Markdown renderer standing in for the ``html2text`` crate."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._blocks: list[str] = []
        self._buffer: list[str] = []
        self._skip_depth = 0
        self._heading: int | None = None
        self._list_stack: list[str] = []
        self._prefix: str | None = None
        self._ordered_index: list[int] = []
        self._pre_depth = 0
        self._pre_buffer: list[str] = []
        self._link_href: list[str | None] = []
        self._last_was_item = False

    # -- parser callbacks ---------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value for name, value in attrs}
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if self._pre_depth:
            return
        if tag == "br":
            self._buffer.append("\n")
            return
        if tag in _HEADINGS:
            self._flush()
            self._heading = _HEADINGS[tag]
            return
        if tag == "a":
            href = attributes.get("href")
            self._link_href.append(href)
            self._buffer.append("[")
            return
        if tag == "img":
            alt = attributes.get("alt") or ""
            src = attributes.get("src") or ""
            if src:
                self._buffer.append(f"![{alt}]({src})")
            return
        if tag in ("ul", "ol"):
            self._flush()
            self._list_stack.append(tag)
            self._ordered_index.append(0)
            return
        if tag == "li":
            self._flush()
            depth = max(len(self._list_stack) - 1, 0)
            indent = "  " * depth
            if self._list_stack and self._list_stack[-1] == "ol":
                self._ordered_index[-1] += 1
                self._prefix = f"{indent}{self._ordered_index[-1]}. "
            else:
                self._prefix = f"{indent}- "
            return
        if tag == "pre":
            self._flush()
            self._pre_depth += 1
            self._pre_buffer = []
            return
        if tag in _BLOCK_TAGS:
            self._flush()
            return
        marker = _INLINE_MARKERS.get(tag)
        if marker:
            self._buffer.append(marker)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth = max(self._skip_depth - 1, 0)
            return
        if self._skip_depth:
            return
        if self._pre_depth and tag != "pre":
            return
        if tag in _HEADINGS:
            text = self._render_inline(self._take_buffer())
            if text:
                level = self._heading or 1
                self._blocks.append(_wrap(f"{'#' * level} {text}", ""))
                self._last_was_item = False
            self._heading = None
            return
        if tag == "a":
            href = self._link_href.pop() if self._link_href else None
            self._buffer.append(f"]({href})" if href else "]")
            return
        if tag in ("ul", "ol"):
            self._flush()
            if self._list_stack:
                self._list_stack.pop()
            if self._ordered_index:
                self._ordered_index.pop()
            return
        if tag == "pre":
            raw = "".join(self._pre_buffer)
            self._pre_buffer = []
            self._pre_depth = max(self._pre_depth - 1, 0)
            body = "\n".join(f"    {line}" if line else "" for line in raw.splitlines())
            if body.strip():
                self._blocks.append(body.rstrip())
                self._last_was_item = False
            return
        if tag in _BLOCK_TAGS:
            self._flush()
            return
        marker = _INLINE_MARKERS.get(tag)
        if marker and marker in self._buffer:
            self._buffer.append(marker)

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._pre_depth:
            self._pre_buffer.append(data)
            return
        self._buffer.append(data)

    # -- rendering ----------------------------------------------------------
    def result(self) -> str:
        self.close()
        self._flush()
        parts = [body for body in self._blocks if body.strip()]
        text = "\n\n".join(parts)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _take_buffer(self) -> str:
        text = "".join(self._buffer)
        self._buffer = []
        return text

    def _flush(self) -> None:
        if self._pre_depth:
            return
        text = self._render_inline(self._take_buffer())
        prefix = self._prefix
        self._prefix = None
        if not text:
            return
        if prefix is not None:
            body = _wrap(text, prefix)
            if self._last_was_item and self._blocks:
                self._blocks[-1] = f"{self._blocks[-1]}\n{body}"
            else:
                self._blocks.append(body)
            self._last_was_item = True
            return
        self._last_was_item = False
        self._blocks.append(_wrap(text, ""))

    def _render_inline(self, text: str) -> str:
        text = text.replace("\r\n", "\n")
        text = re.sub(r"[ \t\f\v]+", " ", text)
        lines = [line.strip() for line in text.split("\n")]
        return "\n".join(line for line in lines if line).strip()


def _wrap(text: str, prefix: str) -> str:
    if not text.strip():
        return ""
    if not prefix:
        return "\n".join(
            textwrap.fill(part, width=_HTML_WIDTH, break_long_words=False, break_on_hyphens=False)
            for part in text.split("\n")
            if part.strip()
        )
    indent = " " * len(prefix)
    wrapped: list[str] = []
    for index, part in enumerate(line for line in text.split("\n") if line.strip()):
        width = max(_HTML_WIDTH - len(prefix), 20)
        chunks = textwrap.wrap(
            part, width=width, break_long_words=False, break_on_hyphens=False
        ) or [""]
        for chunk_index, chunk in enumerate(chunks):
            lead = prefix if index == 0 and chunk_index == 0 else indent
            wrapped.append(f"{lead}{chunk}")
    return "\n".join(wrapped)


def _html_to_text(payload: bytes) -> str:
    try:
        decoded = payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError(f"Failed to convert ebook HTML to text: {error}") from error
    parser = _HtmlToMarkdown()
    parser.feed(decoded)
    return parser.result().replace("\r\n", "\n")


__all__ = [
    "extract_ebook_markdown",
    "extract_ebook_text",
    "extract_epub_markdown",
    "extract_mobi_markdown",
]
