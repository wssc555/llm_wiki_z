"""Image extraction from PDF / PPTX / DOCX / XLSX.

Port of ``src-tauri/src/commands/extract_images.rs`` (1,175 lines at time of port).
No LLM calls happen here: output is either raw image bytes (base64 for JSON
transport) or files written to disk plus the markdown that references them.

Public interface (Rust name -> Python name):

    ``ExtractOptions``                    -> :class:`ExtractOptions`
    ``ExtractedImage``                    -> :class:`ExtractedImage`
    ``SavedImage``                        -> :class:`SavedImage`
    ``extract_pdf_markdown``              -> :func:`extract_pdf_markdown`
    ``extract_pdf_images``                -> :func:`extract_pdf_images`
    ``extract_office_images``             -> :func:`extract_office_images`
    ``extract_and_save_pdf_images``       -> :func:`extract_and_save_pdf_images`
    ``extract_and_save_office_images``    -> :func:`extract_and_save_office_images`
    ``extract_pdf_images_cmd`` et al.     -> :func:`extract_images_from_file`
                                             (single Python-only adapter, async)

``llm_wiki_server.commands.fs`` calls ``extract_pdf_markdown(path, media_dir,
url_prefix)`` positionally; the ``options`` argument is optional here so that
call keeps working unchanged.

Aligned with Rust
-----------------
* ``ExtractOptions`` defaults: 100x100 minimum, ``max_images`` 500,
  ``skip_full_page_images`` on, coverage ratio 0.90 clamped to ``0.5..=1.0``,
  ``full_page_min_text_chars`` 80.
* Full-page skip needs all three conditions (feature on, page has meaningful
  text, image covers the page); bounds are measured in page points and a
  bounds failure counts as "not full page".
* Per-page "has meaningful text" is computed lazily at most once per page and
  caches a failure as ``False`` (a broken text layer never aborts extraction).
* Only page objects of type image are considered, non-recursively
  (``page.objects().iter()`` in Rust does not descend into Form XObjects;
  pypdfium2 is asked for ``max_depth=1``, i.e. top level only).
* Iteration order is page order then page-object order; ``index`` is 1-based
  and only increments for images that survive all filters.
* PDF images are always re-encoded to PNG. Office media is passed through
  byte-for-byte with the MIME type guessed from the entry extension.
* Minimum size is checked *after* decode; per-image read/decode/encode
  failures are logged and skipped, never fatal.
* ``max_images`` is a global cap: PDF breaks out of both loops, office breaks
  out of the entry loop.
* Office entries are zip entries under ``ppt/media/``, ``word/media/`` or
  ``xl/media/`` (case-insensitive prefix), visited in central-directory order.
* PPTX slide numbers come from scanning ``ppt/slides/_rels/slide<N>.xml.rels``
  for ``Target="`` strings and canonicalising ``../`` targets to ``ppt/...``.
* Files are written as ``img-<index>.<ext>``; the destination directory is
  created recursively; ``rel_path`` is anchored at ``rel_to`` and uses forward
  slashes, falling back to the bare file name when stripping fails.
* Error strings for open/password failures and all messages stay English.
* Serialisation uses the same camelCase field names serde emits.
* ``sha256`` is lowercase hex of the *stored* bytes (PNG bytes for PDF, raw
  entry bytes for office).

Not aligned / known gaps
------------------------
* **Dedup cache, ``.llm-wiki/`` cache directory, ``raw/assets/`` output paths
  and an ``extracted``/``skipped``/``errors`` aggregate result do not exist in
  the Rust module at HEAD.** They were expected by the port briefing but are
  absent from the source, so they are not implemented here. The Rust ingest
  path receives ``dest_dir`` from its caller; ``fs.py`` passes
  ``<project>/wiki/media/<stem>``. Adding a cache would be a new feature, not
  a port.
* PNG bytes are not identical to the Rust output: the ``image`` crate and
  Pillow use different encoders/compression settings, so ``sha256`` of the
  same source image differs between implementations. Behaviour is
  self-consistent within this module (same input -> same output).
* Pixel handling can differ for images with a separate soft mask or exotic
  colour spaces: Rust uses ``image``'s ``DynamicImage`` conversion, this port
  uses ``PdfBitmap.to_pil()``. Both read the same
  ``FPDFImageObj_GetBitmap`` bitmap, but channel count / alpha composition is
  decided by pdfium and then by each imaging library.
* Coverage arithmetic uses double precision here vs ``f32`` in Rust; values
  exactly on a ratio boundary can flip.
* ``extract_images_from_file`` / ``supports_extraction`` have no Rust
  counterpart (Rust exposes four Tauri commands); they are a Python-side
  adapter. ``project_root`` is accepted for signature compatibility and
  currently unused.
* Rust's ``spawn_blocking`` + ``panic_guard::run_guarded`` become
  ``asyncio.to_thread`` with plain exception propagation.
* Zip entry name decoding may differ for non-UTF-8 names (Rust ``zip`` crate
  vs ``zipfile`` CP437 fallback); ordinary Office files are unaffected.
* The pdfium mutex is reused from ``fs.lock_pdfium()``; like Rust it is held
  for the whole document lifetime, not just per call.
* Rust's unconditional ``eprintln!`` diagnostics become ``logger.info`` /
  ``logger.warning`` with the same content, so they respect the logging config.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MIN_FULL_PAGE_SKIP_RATIO: float = 0.5
MAX_FULL_PAGE_SKIP_RATIO: float = 1.0

#: Extensions accepted by :func:`supports_extraction` / :func:`extract_images_from_file`.
#: The Rust office path does not sniff the extension (any OOXML zip works); this
#: set only gates the Python-side adapter.
EXTRACTABLE_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".docx", ".xlsx", ".pptx"})

_MIME_BY_EXTENSION: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
}

_EXT_BY_MIME: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
}

_FALLBACK_EXT: str = "bin"


@dataclass(slots=True)
class ExtractOptions:
    """Filter knobs; mirrors ``ExtractOptions`` in Rust and its ``Default`` impl."""

    #: Skip images smaller than this on either axis (icons / logos / decorations).
    min_width: int = 100
    min_height: int = 100
    #: Hard cap on images returned per document (guards memory and VLM cost).
    max_images: int = 500
    #: Drop page-sized raster objects when the page already has extractable text.
    skip_full_page_images: bool = True
    #: Fraction of page width/height an image must cover to be page-sized.
    #: Clamped to ``0.5..=1.0`` before use.
    full_page_coverage_ratio: float = 0.90
    #: Non-whitespace characters required before a page counts as a text page.
    full_page_min_text_chars: int = 80


@dataclass(slots=True)
class ExtractedImage:
    """Port of the Rust ``ExtractedImage`` struct (``#[serde(rename_all = "camelCase")]``)."""

    #: 1-based index in document order; stable for identical options.
    index: int
    #: ``"image/png"`` for PDFs (always re-encoded), pass-through MIME for office.
    mime_type: str
    #: 1-based page (PDF) or slide (PPTX) number; ``None`` for DOCX/XLSX.
    page: int | None
    width: int
    height: int
    #: Base64 of the encoded bytes; JSON IPC cannot carry raw binary.
    data_base64: str
    #: SHA-256 hex of the encoded bytes.
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        """serde-compatible payload: camelCase keys, ``page`` may be ``None``."""
        return {
            "index": self.index,
            "mimeType": self.mime_type,
            "page": self.page,
            "width": self.width,
            "height": self.height,
            "dataBase64": self.data_base64,
            "sha256": self.sha256,
        }


@dataclass(slots=True)
class SavedImage:
    """Port of the Rust ``SavedImage`` struct; ``data_base64`` replaced by paths."""

    index: int
    mime_type: str
    page: int | None
    width: int
    height: int
    #: Written file path relative to ``dest_dir_relative_to``, forward slashes.
    rel_path: str
    #: Absolute path on disk (used by the preview UI).
    abs_path: str
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        """serde-compatible payload: camelCase keys (``relPath``/``absPath`` required!)."""
        return {
            "index": self.index,
            "mimeType": self.mime_type,
            "page": self.page,
            "width": self.width,
            "height": self.height,
            "relPath": self.rel_path,
            "absPath": self.abs_path,
            "sha256": self.sha256,
        }


# ---------------------------------------------------------------------------
# Filters (pure helpers, 1:1 with the Rust functions of the same name)
# ---------------------------------------------------------------------------


def is_full_page_image_bounds(
    object_width: float,
    object_height: float,
    page_width: float,
    page_height: float,
    coverage_ratio: float,
) -> bool:
    """Port of ``is_full_page_image_bounds``.

    Degenerate geometry is never "full page"; the ratio is clamped the same way.
    """
    if object_width <= 0.0 or object_height <= 0.0 or page_width <= 0.0 or page_height <= 0.0:
        return False
    ratio = min(max(coverage_ratio, MIN_FULL_PAGE_SKIP_RATIO), MAX_FULL_PAGE_SKIP_RATIO)
    return object_width / page_width >= ratio and object_height / page_height >= ratio


def has_meaningful_page_text(text: str, min_chars: int) -> bool:
    """Port of ``has_meaningful_page_text``: counts non-whitespace characters."""
    return sum(1 for char in text if not char.isspace()) >= min_chars


def should_skip_full_page_image_decision(
    skip_enabled: bool,
    page_has_meaningful_text: bool,
    image_is_full_page: bool,
) -> bool:
    """Port of ``should_skip_full_page_image_decision`` (all three conditions)."""
    return skip_enabled and page_has_meaningful_text and image_is_full_page


def _is_full_page_pdf_image_object(
    obj: Any,
    page_width: float,
    page_height: float,
    coverage_ratio: float,
) -> bool:
    """Port of ``is_full_page_pdf_image_object``; bounds failure -> ``False``."""
    try:
        left, bottom, right, top = obj.get_bounds()
    except Exception:  # noqa: BLE001 - pdfium surfaces opaque errors, mirror unwrap_or(false)
        return False
    return is_full_page_image_bounds(
        float(right - left),
        float(top - bottom),
        page_width,
        page_height,
        coverage_ratio,
    )


def _pdf_page_has_meaningful_text(page: Any, min_chars: int) -> bool:
    """Port of ``pdf_page_has_meaningful_text``; text failure -> ``False`` (keep image)."""
    try:
        text_page = page.get_textpage()
        try:
            text = text_page.get_text_range()
        finally:
            text_page.close()
    except Exception:  # noqa: BLE001 - text extraction failure must not fail image extraction
        return False
    return has_meaningful_page_text(text, min_chars)


def _should_skip_full_page_pdf_image(
    obj: Any,
    page_width: float,
    page_height: float,
    page_has_meaningful_text: bool,
    options: ExtractOptions,
) -> bool:
    """Port of ``should_skip_full_page_pdf_image``."""
    return should_skip_full_page_image_decision(
        options.skip_full_page_images,
        page_has_meaningful_text,
        _is_full_page_pdf_image_object(
            obj, page_width, page_height, options.full_page_coverage_ratio
        ),
    )


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def is_media_path(name: str) -> bool:
    """Port of ``is_media_path``: PPTX/DOCX/XLSX embedded-media prefixes."""
    lower = name.lower()
    return (
        lower.startswith("ppt/media/")
        or lower.startswith("word/media/")
        or lower.startswith("xl/media/")
    )


def guess_mime_from_name(name: str) -> str | None:
    """Port of ``guess_mime_from_name``.

    Unknown extensions (``svg``/``emf``/``wmf`` ...) return ``None``: vector
    formats have no rasteriser in this phase.
    """
    base = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." not in base:
        return None
    stem, _, ext = base.rpartition(".")
    if not stem:
        # Rust ``Path::extension`` is ``None`` for dotfiles such as ".png".
        return None
    return _MIME_BY_EXTENSION.get(ext.lower())


def sha256_hex(data: bytes) -> str:
    """Port of ``sha256_hex`` (lowercase, 64 chars)."""
    return hashlib.sha256(data).hexdigest()


def ext_for_mime(mime: str) -> str:
    """Port of ``ext_for_mime``; unknown MIME types become ``.bin``."""
    return _EXT_BY_MIME.get(mime, _FALLBACK_EXT)


def _pdfium_lock() -> threading.Lock:
    """Reuse the global pdfium mutex owned by ``fs`` (Rust: ``lock_pdfium``)."""
    from . import fs

    return fs.lock_pdfium()


def _open_pdf(path: str) -> Any:
    """Port of ``load_pdf_from_file`` including the password-error message."""
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(path)
    except Exception as exc:  # noqa: BLE001 - library error types vary by version
        if "password" in str(exc).lower():
            raise RuntimeError(
                f"PDF is password-protected and cannot be read: '{path}'"
            ) from exc
        raise RuntimeError(f"Failed to open PDF '{path}': {exc}") from exc


def _image_objects(page: Any) -> Any:
    """Yield only image page objects, top level only.

    ``max_depth=1`` prevents descending into Form XObjects, matching Rust's
    non-recursive ``page.objects().iter()`` + ``as_image_object()`` filter.
    """
    from pypdfium2 import raw as pdfium_raw

    return page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_IMAGE], max_depth=1)


def _read_image_png(obj: Any) -> tuple[bytes, int, int] | None:
    """Bitmap -> PNG bytes + pixel size.

    Equivalent of ``image.get_raw_image()`` + ``write_to(.., ImageFormat::Png)``.
    Returns ``None`` when pdfium cannot hand over the bitmap or PNG encoding
    fails, so callers can log and skip.
    """
    try:
        bitmap = obj.get_bitmap(render=False)
    except Exception as exc:  # noqa: BLE001 - per-image pdfium failure is non-fatal
        logger.warning("image read failed: %s", exc)
        return None
    try:
        pil_image = bitmap.to_pil()
        width, height = int(pil_image.width), int(pil_image.height)
        buffer = io.BytesIO()
        pil_image.save(buffer, format="PNG")
    except Exception as exc:  # noqa: BLE001 - encoder failure is non-fatal
        logger.warning("PNG encode failed: %s", exc)
        return None
    finally:
        # ``to_pil`` shares the bitmap buffer, so the PNG is encoded above before
        # the buffer is released; that makes the explicit close safe (pypdfium2
        # warns about closing foreign bitmaps by default).
        bitmap.warn_on_close = False
        bitmap.close()
    return buffer.getvalue(), width, height


def save_one_image(
    data: bytes,
    dest_dir: Path,
    dest_dir_relative_to: Path,
    file_name: str,
) -> tuple[str, str]:
    """Port of ``save_one_image``: create dir, write, return ``(rel_path, abs_path)``.

    ``rel_path`` is relative to ``dest_dir_relative_to`` with forward slashes; if
    stripping fails the bare file name is used, exactly like the Rust fallback.
    """
    if not dest_dir.exists():
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"create_dir_all '{dest_dir}': {exc}") from exc

    absolute = dest_dir / file_name
    try:
        absolute.write_bytes(data)
    except OSError as exc:
        raise RuntimeError(f"write '{absolute}': {exc}") from exc

    try:
        rel = absolute.relative_to(dest_dir_relative_to).as_posix()
    except ValueError:
        rel = file_name
    return rel, str(absolute)


# ---------------------------------------------------------------------------
# PDF (pdfium)
# ---------------------------------------------------------------------------


def extract_pdf_markdown(
    path: str | Path,
    media_dest_dir: Path | str | None,
    media_url_prefix: str = "",
    options: ExtractOptions | None = None,
) -> str:
    """Port of ``extract_pdf_markdown``: text + per-page image references.

    Emits ``## Page N`` headers interleaved with the page text and
    ``![](prefix/img-N.png)`` references for images written into
    ``media_dest_dir``. With ``media_dest_dir=None`` no images are touched and
    the result is text plus headers only.

    Raises ``RuntimeError`` with the Rust messages when the PDF cannot be opened
    or a page's text layer fails (text failures *are* fatal here, unlike the
    image-only paths).
    """
    import pypdfium2 as pdfium  # noqa: F401 - ensures the binding is importable early

    opts = options if options is not None else ExtractOptions()
    path_str = str(path)
    dest = Path(media_dest_dir) if media_dest_dir is not None else None
    prefix = media_url_prefix.rstrip("/")

    with _pdfium_lock():
        document = _open_pdf(path_str)
        try:
            parts: list[str] = []
            index = 0
            total_saved = 0
            page_count = len(document)

            if dest is not None:
                logger.info(
                    "[extract_pdf_markdown] '%s': %d page(s), images->%s",
                    path_str,
                    page_count,
                    dest,
                )

            for page_index in range(page_count):
                page = document[page_index]
                try:
                    page_number = page_index + 1
                    try:
                        text_page = page.get_textpage()
                        try:
                            page_text = text_page.get_text_range()
                        finally:
                            text_page.close()
                    except Exception as exc:  # noqa: BLE001 - pdfium errors are opaque
                        raise RuntimeError(
                            f"Page {page_number} text extraction failed in '{path_str}': {exc}"
                        ) from exc

                    page_has_meaningful_text = has_meaningful_page_text(
                        page_text, opts.full_page_min_text_chars
                    )

                    if parts:
                        parts.append("\n\n")
                    parts.append(f"## Page {page_number}\n\n")
                    parts.append(page_text)
                    # Single trailing newline; the "\n\n" separator above handles spacing.
                    parts.append("\n")

                    # No destination -> skip image work entirely (no pdfium cycles wasted).
                    if dest is None:
                        continue

                    page_image_md: list[str] = []
                    for obj in _image_objects(page):
                        if _should_skip_full_page_pdf_image(
                            obj,
                            float(page.get_width()),
                            float(page.get_height()),
                            page_has_meaningful_text,
                            opts,
                        ):
                            continue

                        extracted = _read_image_png(obj)
                        if extracted is None:
                            continue
                        png_bytes, width, height = extracted
                        if width < opts.min_width or height < opts.min_height:
                            continue

                        index += 1
                        file_name = f"img-{index}.png"
                        try:
                            save_one_image(png_bytes, dest, dest, file_name)
                        except RuntimeError as exc:
                            logger.warning(
                                "[extract_pdf_markdown] page %d save failed: %s",
                                page_number,
                                exc,
                            )
                            continue

                        total_saved += 1
                        # Empty alt text on purpose: no caption helper yet, and a
                        # placeholder would only add noise for the LLM/readers.
                        page_image_md.append(f"![]({prefix}/{file_name})")
                        if total_saved >= opts.max_images:
                            logger.info(
                                "[extract_pdf_markdown] reached max_images=%d cap; skipped rest",
                                opts.max_images,
                            )
                            break

                    if page_image_md:
                        parts.append("\n")
                        for image_md in page_image_md:
                            parts.append(f"{image_md}\n")

                    if total_saved >= opts.max_images:
                        break
                finally:
                    page.close()

            if dest is not None:
                logger.info(
                    "[extract_pdf_markdown] '%s' DONE - pages=%d, saved=%d",
                    path_str,
                    page_count,
                    total_saved,
                )

            return "".join(parts)
        finally:
            document.close()


def extract_pdf_images(
    path: str | Path,
    options: ExtractOptions | None = None,
) -> list[ExtractedImage]:
    """Port of ``extract_pdf_images``: every embedded raster image as PNG base64.

    Vector content (paths, glyph outlines) is not extracted; that would require
    rendering whole pages, which this phase deliberately does not do.
    """
    opts = options if options is not None else ExtractOptions()
    path_str = str(path)
    out: list[ExtractedImage] = []
    index = 0

    with _pdfium_lock():
        document = _open_pdf(path_str)
        try:
            for page_index in range(len(document)):
                page = document[page_index]
                try:
                    page_has_meaningful_text: bool | None = None
                    for obj in _image_objects(page):
                        if opts.skip_full_page_images:
                            # Computed at most once per page; failures cached as False.
                            if page_has_meaningful_text is None:
                                page_has_meaningful_text = _pdf_page_has_meaningful_text(
                                    page, opts.full_page_min_text_chars
                                )
                            if _should_skip_full_page_pdf_image(
                                obj,
                                float(page.get_width()),
                                float(page.get_height()),
                                page_has_meaningful_text,
                                opts,
                            ):
                                continue

                        extracted = _read_image_png(obj)
                        if extracted is None:
                            continue
                        png_bytes, width, height = extracted
                        if width < opts.min_width or height < opts.min_height:
                            continue

                        index += 1
                        out.append(
                            ExtractedImage(
                                index=index,
                                mime_type="image/png",
                                page=page_index + 1,
                                width=width,
                                height=height,
                                data_base64=base64.b64encode(png_bytes).decode("ascii"),
                                sha256=sha256_hex(png_bytes),
                            )
                        )
                        if len(out) >= opts.max_images:
                            logger.info(
                                "[extract_pdf_images] reached max_images=%d cap;"
                                " remaining images skipped",
                                opts.max_images,
                            )
                            return out
                finally:
                    page.close()
        finally:
            document.close()

    return out


# ---------------------------------------------------------------------------
# Office (OOXML zip)
# ---------------------------------------------------------------------------


def build_pptx_media_slide_map(archive: zipfile.ZipFile) -> dict[str, int | None]:
    """Port of ``build_pptx_media_slide_map``: ``media path -> slide number``.

    Walks ``ppt/slides/_rels/slide<N>.xml.rels`` and substring-scans for
    ``Target="`` attributes (no XML parser, same as Rust). Unreferenced media is
    absent from the map and gets ``None`` at the call site.
    """
    out: dict[str, int | None] = {}
    rels_paths = [
        name
        for name in archive.namelist()
        if name.startswith("ppt/slides/_rels/slide") and name.endswith(".xml.rels")
    ]

    for rels_path in rels_paths:
        middle = rels_path[len("ppt/slides/_rels/slide") : -len(".xml.rels")]
        slide_number: int | None = int(middle) if middle.isdigit() else None

        try:
            raw = archive.read(rels_path)
        except (KeyError, OSError, zipfile.BadZipFile):
            continue
        try:
            xml = raw.decode("utf-8")
        except UnicodeDecodeError:
            # Rust's ``read_to_string`` also fails on invalid UTF-8 -> skip the rels file.
            continue

        search_from = 0
        marker = 'Target="'
        while True:
            pos = xml.find(marker, search_from)
            if pos < 0:
                break
            start = pos + len(marker)
            end = xml.find('"', start)
            if end < 0:
                break
            target = xml[start:end]
            search_from = end + 1

            # Targets are relative to the slide's _rels folder:
            # "../media/image3.png" -> "ppt/media/image3.png".
            if target.startswith("../"):
                canonical = f"ppt/{target[3:]}"
                if is_media_path(canonical):
                    out[canonical] = slide_number

    return out


def _is_pptx_archive(archive: zipfile.ZipFile) -> bool:
    """Port of the ``is_pptx`` sniff (``presentation.xml`` or ``ppt/slides/slide*``)."""
    return any(
        name == "ppt/presentation.xml" or name.startswith("ppt/slides/slide")
        for name in archive.namelist()
    )


def _media_entry_names(archive: zipfile.ZipFile) -> list[str]:
    """Media entry names in central-directory order (Rust: ``by_index_raw`` scan)."""
    return [info.filename for info in archive.infolist() if is_media_path(info.filename)]


def _open_archive(path: str) -> zipfile.ZipFile:
    """Open the OOXML container with the Rust error messages."""
    try:
        return zipfile.ZipFile(path)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Failed to open '{path}': {exc}") from exc
    except IsADirectoryError as exc:
        raise RuntimeError(f"Failed to open '{path}': {exc}") from exc
    except (zipfile.BadZipFile, OSError) as exc:
        raise RuntimeError(f"Failed to read zip '{path}': {exc}") from exc


def _decode_pixel_size(data: bytes) -> tuple[int, int] | None:
    """Width/height via Pillow (Rust: ``image::load_from_memory``); ``None`` on failure."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            return int(image.width), int(image.height)
    except Exception as exc:  # noqa: BLE001 - Pillow raises a wide range of errors
        logger.warning("decode failed: %s", exc)
        return None


def extract_office_images(
    path: str | Path,
    options: ExtractOptions | None = None,
) -> list[ExtractedImage]:
    """Port of ``extract_office_images``: verbatim media bytes as base64.

    Images are not matched to slides/paragraphs beyond the PPTX rels heuristic;
    DOCX/XLSX images therefore carry ``page=None``.
    """
    opts = options if options is not None else ExtractOptions()
    path_str = str(path)
    archive = _open_archive(path_str)
    try:
        is_pptx = _is_pptx_archive(archive)
        media_to_slide = build_pptx_media_slide_map(archive) if is_pptx else {}

        out: list[ExtractedImage] = []
        index = 0
        for entry_name in _media_entry_names(archive):
            mime_type = guess_mime_from_name(entry_name)
            if mime_type is None:
                # Unknown extension (svg / emf / wmf ...) - no rasteriser this phase.
                continue

            try:
                data = archive.read(entry_name)
            except (KeyError, OSError, zipfile.BadZipFile) as exc:
                logger.warning("[extract_office_images] read '%s' failed: %s", entry_name, exc)
                continue

            size = _decode_pixel_size(data)
            if size is None:
                continue
            width, height = size
            if width < opts.min_width or height < opts.min_height:
                continue

            index += 1
            out.append(
                ExtractedImage(
                    index=index,
                    mime_type=mime_type,
                    page=media_to_slide.get(entry_name),
                    width=width,
                    height=height,
                    data_base64=base64.b64encode(data).decode("ascii"),
                    sha256=sha256_hex(data),
                )
            )
            if len(out) >= opts.max_images:
                logger.info(
                    "[extract_office_images] reached max_images=%d cap; remaining skipped",
                    opts.max_images,
                )
                break

        return out
    finally:
        archive.close()


# ---------------------------------------------------------------------------
# Extract-and-save (write to disk, skip the base64 round-trip)
# ---------------------------------------------------------------------------


def extract_and_save_pdf_images(
    path: str | Path,
    dest_dir: Path | str,
    rel_to: Path | str,
    options: ExtractOptions | None = None,
) -> list[SavedImage]:
    """Port of ``extract_and_save_pdf_images``: PNG per image at ``dest_dir/img-N.png``.

    Unlike :func:`extract_pdf_images`, a write failure aborts the whole call
    (Rust uses ``?`` here). ``rel_to`` anchors the returned ``rel_path``.
    """
    from pypdfium2 import raw as pdfium_raw

    opts = options if options is not None else ExtractOptions()
    path_str = str(path)
    destination = Path(dest_dir)
    rel_root = Path(rel_to)
    out: list[SavedImage] = []
    index = 0
    # Diagnostic counters: when the result is empty the first question is whether
    # the PDF had raster images at all. Mirrors the Rust counters.
    total_objects = 0
    total_image_objects = 0
    filtered_too_small = 0
    filtered_full_page = 0
    filtered_decode_err = 0
    filtered_encode_err = 0

    with _pdfium_lock():
        document = _open_pdf(path_str)
        try:
            page_count = len(document)
            logger.info(
                "[extract_and_save_pdf_images] '%s': %d page(s), filter=(%dx%d) min, max=%d",
                path_str,
                page_count,
                opts.min_width,
                opts.min_height,
                opts.max_images,
            )

            for page_index in range(page_count):
                page = document[page_index]
                try:
                    page_has_meaningful_text: bool | None = None
                    page_width = float(page.get_width())
                    page_height = float(page.get_height())
                    # Unfiltered on purpose: Rust counts every page object, not just
                    # images, for the diagnostic line printed at the end.
                    for obj in page.get_objects(max_depth=1):
                        total_objects += 1
                        if obj.type != pdfium_raw.FPDF_PAGEOBJ_IMAGE:
                            continue
                        total_image_objects += 1
                        if opts.skip_full_page_images:
                            if page_has_meaningful_text is None:
                                page_has_meaningful_text = _pdf_page_has_meaningful_text(
                                    page, opts.full_page_min_text_chars
                                )
                            if _should_skip_full_page_pdf_image(
                                obj,
                                page_width,
                                page_height,
                                page_has_meaningful_text,
                                opts,
                            ):
                                filtered_full_page += 1
                                logger.info(
                                    "[extract_and_save_pdf_images] page %d image covers most"
                                    " of page - skipped",
                                    page_index + 1,
                                )
                                continue

                        try:
                            bitmap = obj.get_bitmap(render=False)
                        except Exception as exc:  # noqa: BLE001 - per-image failure
                            filtered_decode_err += 1
                            logger.warning(
                                "[extract_and_save_pdf_images] page %d image read failed: %s",
                                page_index + 1,
                                exc,
                            )
                            continue
                        png_bytes = b""
                        try:
                            pil_image = bitmap.to_pil()
                            width, height = int(pil_image.width), int(pil_image.height)
                            if width < opts.min_width or height < opts.min_height:
                                filtered_too_small += 1
                                logger.info(
                                    "[extract_and_save_pdf_images] page %d image %dx%d < min"
                                    " (%dx%d) - skipped",
                                    page_index + 1,
                                    width,
                                    height,
                                    opts.min_width,
                                    opts.min_height,
                                )
                                continue
                            try:
                                buffer = io.BytesIO()
                                pil_image.save(buffer, format="PNG")
                                png_bytes = buffer.getvalue()
                            except Exception as exc:  # noqa: BLE001 - encoder failure
                                filtered_encode_err += 1
                                logger.warning(
                                    "[extract_and_save_pdf_images] page %d PNG encode failed: %s",
                                    page_index + 1,
                                    exc,
                                )
                                continue
                        finally:
                            # PNG is encoded before the shared bitmap buffer is
                            # released, so the explicit close is safe.
                            bitmap.warn_on_close = False
                            bitmap.close()

                        index += 1
                        file_name = f"img-{index}.png"
                        rel_path, abs_path = save_one_image(
                            png_bytes, destination, rel_root, file_name
                        )
                        out.append(
                            SavedImage(
                                index=index,
                                mime_type="image/png",
                                page=page_index + 1,
                                width=width,
                                height=height,
                                rel_path=rel_path,
                                abs_path=abs_path,
                                sha256=sha256_hex(png_bytes),
                            )
                        )
                        if len(out) >= opts.max_images:
                            logger.info(
                                "[extract_and_save_pdf_images] reached max_images=%d cap;"
                                " skipped rest",
                                opts.max_images,
                            )
                            return out
                finally:
                    page.close()

            logger.info(
                "[extract_and_save_pdf_images] '%s' DONE - saved=%d, total_objects=%d,"
                " image_objects=%d, too_small=%d, full_page=%d, decode_err=%d, encode_err=%d",
                path_str,
                len(out),
                total_objects,
                total_image_objects,
                filtered_too_small,
                filtered_full_page,
                filtered_decode_err,
                filtered_encode_err,
            )
            return out
        finally:
            document.close()


def extract_and_save_office_images(
    path: str | Path,
    dest_dir: Path | str,
    rel_to: Path | str,
    options: ExtractOptions | None = None,
) -> list[SavedImage]:
    """Port of ``extract_and_save_office_images``: verbatim media written to disk.

    Source format is preserved (PNG stays PNG, JPEG stays JPEG) since the raw
    bytes are already web-friendly and nothing is composited.
    """
    opts = options if options is not None else ExtractOptions()
    path_str = str(path)
    destination = Path(dest_dir)
    rel_root = Path(rel_to)
    archive = _open_archive(path_str)
    try:
        is_pptx = _is_pptx_archive(archive)
        media_to_slide = build_pptx_media_slide_map(archive) if is_pptx else {}

        out: list[SavedImage] = []
        index = 0
        for entry_name in _media_entry_names(archive):
            mime_type = guess_mime_from_name(entry_name)
            if mime_type is None:
                continue

            try:
                data = archive.read(entry_name)
            except (KeyError, OSError, zipfile.BadZipFile) as exc:
                logger.warning(
                    "[extract_and_save_office_images] read '%s' failed: %s", entry_name, exc
                )
                continue

            size = _decode_pixel_size(data)
            if size is None:
                continue
            width, height = size
            if width < opts.min_width or height < opts.min_height:
                continue

            index += 1
            file_name = f"img-{index}.{ext_for_mime(mime_type)}"
            rel_path, abs_path = save_one_image(data, destination, rel_root, file_name)
            out.append(
                SavedImage(
                    index=index,
                    mime_type=mime_type,
                    page=media_to_slide.get(entry_name),
                    width=width,
                    height=height,
                    rel_path=rel_path,
                    abs_path=abs_path,
                    sha256=sha256_hex(data),
                )
            )
            if len(out) >= opts.max_images:
                logger.info(
                    "[extract_and_save_office_images] reached max_images=%d cap;"
                    " remaining skipped",
                    opts.max_images,
                )
                break

        return out
    finally:
        archive.close()


# ---------------------------------------------------------------------------
# Python-only adapters (no Rust counterpart)
# ---------------------------------------------------------------------------


def supports_extraction(path: str | Path) -> bool:
    """Return whether :func:`extract_images_from_file` handles this extension.

    Python-only helper: the Rust ``extract_office_images`` opens any OOXML-like
    zip without sniffing the extension, and PDFs are routed by the caller.
    """
    return Path(path).suffix.lower() in EXTRACTABLE_EXTENSIONS


def _extract_sync(path: str, options: ExtractOptions) -> dict[str, Any]:
    """Blocking body of :func:`extract_images_from_file`."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        images = extract_pdf_images(path, options)
        kind = "pdf"
    elif suffix in EXTRACTABLE_EXTENSIONS:
        images = extract_office_images(path, options)
        kind = "office"
    else:
        raise ValueError(f"Unsupported file type for image extraction: '{path}'")
    return {
        "kind": kind,
        "count": len(images),
        "images": [image.to_dict() for image in images],
    }


async def extract_images_from_file(
    path: str | Path,
    *,
    project_root: str | Path | None = None,
    options: ExtractOptions | None = None,
) -> dict[str, Any]:
    """Async adapter over :func:`extract_pdf_images` / :func:`extract_office_images`.

    Rust equivalent: the four ``*_cmd`` Tauri commands (``spawn_blocking`` +
    ``panic_guard``). This is a Python-only convenience: it wraps the blocking
    extraction in a worker thread and returns a JSON-ready dict rather than a
    bare list:

        ``{"kind": "pdf" | "office", "count": n, "images": [ExtractedImage.to_dict()]}``

    ``project_root`` is accepted for signature compatibility and is currently
    unused: like Rust, the caller decides where bytes end up (use
    :func:`extract_and_save_pdf_images` / :func:`extract_and_save_office_images`
    for disk output). Raises ``ValueError`` for unsupported extensions and
    ``RuntimeError`` for open/decode failures, mirroring Rust's ``Result`` errors.
    """
    del project_root  # reserved; Rust has no project-root-aware variant
    opts = options if options is not None else ExtractOptions()
    return await asyncio.to_thread(_extract_sync, str(path), opts)


# What fs.py and friends may rely on.
__all__ = [
    "EXTRACTABLE_EXTENSIONS",
    "ExtractOptions",
    "ExtractedImage",
    "SavedImage",
    "build_pptx_media_slide_map",
    "ext_for_mime",
    "extract_and_save_office_images",
    "extract_and_save_pdf_images",
    "extract_images_from_file",
    "extract_office_images",
    "extract_pdf_images",
    "extract_pdf_markdown",
    "guess_mime_from_name",
    "has_meaningful_page_text",
    "is_full_page_image_bounds",
    "is_media_path",
    "save_one_image",
    "sha256_hex",
    "should_skip_full_page_image_decision",
    "supports_extraction",
]
