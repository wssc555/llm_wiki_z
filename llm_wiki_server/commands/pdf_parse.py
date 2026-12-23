"""Multi-engine PDF parsing for the headless service.

The default engine stays ``pdfium`` (the built-in ``pypdfium2`` path used by
``commands.fs.read_file``). Every other engine is a thin adapter around a
third-party library so the rest of the app only ever sees one contract:

    :class:`PdfParseResult` -> Markdown + extracted images + optional confidence

Design rules baked into this module
------------------------------------
* **Lazy imports.** Every engine library is imported inside the method that
  needs it. A missing optional dependency must never stop the service from
  booting — it surfaces as a :class:`PdfEngineError` whose message carries the
  exact install command.
* **Single-flight model loading.** Docling / Marker / PaddleOCR load hundreds
  of megabytes of weights. Each heavy engine keeps one pipeline instance
  behind a module level lock so concurrent ingests cannot load several copies
  of the same weights into the same process.
* **Serialised heavy parsing.** Parses that need a model pipeline run under
  :data:`_HEAVY_ENGINE_LOCK`; the lightweight engines (pdfium, PyMuPDF, pdfmux)
  run unserialised.
* **Idle release.** A pipeline that has not been used for
  :data:`PIPELINE_IDLE_RELEASE_SECONDS` is dropped before the next heavy parse
  so a long-lived service does not hold on to gigabytes of weights forever.

Engine ids
----------
``pdfium`` (default), ``pymupdf``, ``pdfmux``, ``docling``, ``marker``,
``paddleocr``. ``mineru`` is handled by the front end (cloud / self-hosted HTTP
service) and therefore has no adapter here.
"""

from __future__ import annotations

import base64
import binascii
import functools
import importlib
import importlib.util
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import model_sources

logger = logging.getLogger(__name__)

#: Progress callback — receives human readable status lines.
ProgressCb = Callable[[str], None]

#: Engines that need model weights on disk.
MODEL_ENGINE_IDS = ("docling", "marker", "paddleocr", "pdfmux")

#: How long a heavy pipeline may sit unused before it is released.
PIPELINE_IDLE_RELEASE_SECONDS = 600.0

#: Serialises heavy (model-backed) parses so two pipelines never fight over
#: the same weights — and so RAM stays bounded.
_HEAVY_ENGINE_LOCK = threading.Lock()

#: Live pipeline instances, keyed by a caller-provided cache key.
_PIPELINES: dict[str, Any] = {}
_PIPELINE_LAST_USED: dict[str, float] = {}
_PIPELINE_LOCK = threading.Lock()


# ── errors ───────────────────────────────────────────────────────────────


class PdfEngineError(RuntimeError):
    """Engine-level failure. The message is shown to the user verbatim."""


class MissingDependencyError(PdfEngineError):
    """The engine's Python package is not installed in this environment."""

    def __init__(self, engine: str, message: str, install: str) -> None:
        super().__init__(f"{message}. Install it with: {install}")
        self.engine = engine
        self.install = install


class MissingModelError(PdfEngineError):
    """The engine is installed but its model weights have not been downloaded."""


# ── contracts ────────────────────────────────────────────────────────────


@dataclass(slots=True)
class PdfImage:
    """One extracted image.

    ``name`` is the reference the engine used inside its Markdown — it is what
    the front end uses to rewrite ``![](...)`` targets onto the files it wrote
    under ``wiki/media/<slug>/<engine>/``.
    """

    name: str
    data: bytes
    mime: str = "application/octet-stream"
    #: The original reference as it appeared in the engine's Markdown, when it
    #: differs from ``name`` (an absolute temp path, for instance).
    source: str = ""


@dataclass(slots=True)
class PdfParseResult:
    """Uniform result of every engine."""

    markdown: str
    images: list[PdfImage] = field(default_factory=list)
    confidence: float | None = None
    engine: str = ""


@runtime_checkable
class PdfEngineAdapter(Protocol):
    """The contract every PDF engine implements."""

    id: str
    requires_models: bool

    def is_available(self) -> bool:
        """Can this engine run at all (dependency importable)?"""
        raise NotImplementedError

    def models_ready(self) -> bool:
        """Are the model weights present in the engine's cache directory?"""
        raise NotImplementedError

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Download the model weights. Blocking; runs off the event loop.

        ``source`` is ``"official"`` or ``"cn-mirror"`` and selects the
        mirror used for the download (see the design doc §5.2).
        ``cancel_event`` ends the download as soon as it is observed —
        subprocess-based engines are terminated, in-process engines check
        at the boundaries they can.
        """
        raise NotImplementedError

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        """Parse ``pdf_path`` into Markdown + images."""
        raise NotImplementedError


# ── shared helpers ───────────────────────────────────────────────────────


def _module_available(module: str) -> bool:
    """Is ``module`` importable without importing it?"""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _cache_dir_has_content(path: Path) -> bool:
    """Is there anything at all inside ``path``?

    Used as a fallback when the models were downloaded outside our one-click
    button (for example on the engine's very first run).
    """
    try:
        if not path.is_dir():
            return False
        for _entry in path.iterdir():
            return True
    except OSError:
        return False
    return False


def _hf_cache_dir() -> Path:
    """The Hugging Face hub cache directory."""
    override = os.environ.get("HF_HOME")
    if override:
        return Path(override) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _paddlex_cache_dir() -> Path:
    """The PaddleX model cache directory."""
    override = os.environ.get("PADDLE_PDX_CACHE_HOME")
    if override:
        return Path(override)
    return Path.home() / ".paddlex"


def _install_hint(engine: str) -> str:
    return {
        "pymupdf": 'uv sync  # or: pip install "pymupdf>=1.24"',
        "pdfmux": 'uv sync  # or: pip install "pdfmux~=1.9"',
        "docling": 'uv sync  # or: pip install "docling>=2"',
        "marker": 'uv sync  # or: pip install "marker-pdf>=1"',
        "paddleocr": 'uv sync  # or: pip install "paddleocr>=3"',
    }.get(engine, "uv sync")


def _pil_to_bytes(image: Any) -> tuple[bytes, str]:
    """Encode a PIL image as PNG bytes."""
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue(), "image/png"


def _guess_mime(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    return {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
        "bmp": "image/bmp",
        "tif": "image/tiff",
        "tiff": "image/tiff",
        "svg": "image/svg+xml",
    }.get(ext, "application/octet-stream")


_DATA_URI_RE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\((?P<prefix>data:image/[a-zA-Z0-9.+-]+;base64,)"
    r"(?P<data>[A-Za-z0-9+/=\s]+)\)"
)


def _extract_data_uri_images(markdown: str) -> tuple[str, list[PdfImage]]:
    """Pull ``data:`` image URIs out of Markdown.

    Returns the Markdown with the URIs replaced by plain file references plus
    the decoded images. Used by engines that inline their pictures (docling
    with ``image_export_mode=embedded``, for instance).
    """
    images: list[PdfImage] = []

    def _replace(match: re.Match[str]) -> str:
        alt = match.group("alt")
        mime = match.group("prefix")[len("data:") : -len(";base64,")]
        try:
            payload = base64.b64decode(re.sub(r"\s+", "", match.group("data")))
        except (binascii.Error, ValueError):
            return match.group(0)
        name = f"embedded-{len(images) + 1}.{mime.split('/')[-1]}"
        images.append(PdfImage(name=name, data=payload, mime=mime))
        return f"![{alt}]({name})"

    return _DATA_URI_RE.sub(_replace, markdown), images


def _normalise_confidence(value: Any) -> float | None:
    """Coerce a confidence value into a 0..1 float (``None`` when unknown)."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    if number > 1.0:
        number = number / 100.0
    return max(0.0, min(1.0, number))


def _release_idle_pipelines(now: float | None = None) -> None:
    """Drop heavy pipelines that have not been used recently."""
    now = time.monotonic() if now is None else now
    with _PIPELINE_LOCK:
        stale = [
            key
            for key, used in _PIPELINE_LAST_USED.items()
            if now - used > PIPELINE_IDLE_RELEASE_SECONDS
        ]
        for key in stale:
            _PIPELINES.pop(key, None)
            _PIPELINE_LAST_USED.pop(key, None)
            logger.info("[pdf-engine] released idle pipeline %r", key)


def _get_pipeline(cache_key: str, factory: Callable[[], Any]) -> Any:
    """Return the cached pipeline for ``cache_key``, building it once."""
    _release_idle_pipelines()
    with _PIPELINE_LOCK:
        pipeline = _PIPELINES.get(cache_key)
        if pipeline is not None:
            _PIPELINE_LAST_USED[cache_key] = time.monotonic()
            return pipeline
    # Build outside the lock: loading weights takes minutes and other threads
    # must stay responsive (the settings page polls model status meanwhile).
    pipeline = factory()
    with _PIPELINE_LOCK:
        existing = _PIPELINES.get(cache_key)
        if existing is not None:
            # Another thread won the race — drop ours and use theirs.
            _PIPELINES[cache_key] = existing
            _PIPELINE_LAST_USED[cache_key] = time.monotonic()
            return existing
        _PIPELINES[cache_key] = pipeline
        _PIPELINE_LAST_USED[cache_key] = time.monotonic()
        return pipeline


def _download_env(source: str) -> dict[str, str]:
    """Environment overrides for a model download (shared with embedding models)."""
    return model_sources.download_env(source)


@contextmanager
def _apply_download_env(source: str) -> Iterator[None]:
    """Temporarily apply the download-mirror environment to this process."""
    with model_sources.apply_download_env(source):
        yield


def _run_download_command(
    command: list[str],
    source: str,
    progress_cb: ProgressCb,
    env_extra: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Run a model-download command in a subprocess and stream its output.

    ``cancel_event`` is watched by a watchdog thread: as soon as it is set
    the subprocess is terminated, so a cancelled download stops writing to
    disk instead of silently running to completion in the background.
    """
    env = dict(os.environ)
    env.update(_download_env(source))
    if env_extra:
        env.update(env_extra)
    progress_cb(f"Downloading models: {' '.join(command)}")
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as err:
        raise PdfEngineError(f"Failed to start the model download: {err}") from err
    assert process.stdout is not None
    if cancel_event is not None:

        def _watchdog() -> None:
            while not cancel_event.is_set():
                if process.poll() is not None:
                    return
                time.sleep(0.25)
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

        threading.Thread(
            target=_watchdog,
            name="pdf-model-download-cancel",
            daemon=True,
        ).start()
    for line in process.stdout:
        stripped = line.strip()
        if stripped:
            progress_cb(stripped)
    code = process.wait()
    if cancel_event is not None and cancel_event.is_set():
        raise PdfEngineError("The model download was cancelled")
    if code != 0:
        raise PdfEngineError(f"Model download failed with exit code {code}")


# ── pdfium (default, built-in) ───────────────────────────────────────────


class PdfiumAdapter:
    """Wrapper around the existing built-in pdfium text extraction.

    The default engine keeps the original behaviour byte for byte: the front
    end still extracts images through the dedicated image pipeline, so this
    adapter only produces the text.
    """

    id = "pdfium"
    requires_models = False

    def is_available(self) -> bool:
        return _module_available("pypdfium2")

    def models_ready(self) -> bool:
        return True

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        raise PdfEngineError("The built-in pdfium engine does not need any models")

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        from . import fs as fs_cmd

        progress_cb("Extracting text with the built-in pdfium engine...")
        text = fs_cmd._extract_pdf_text_only(str(pdf_path))  # noqa: SLF001
        return PdfParseResult(markdown=text, images=[], confidence=None, engine=self.id)


# ── PyMuPDF ──────────────────────────────────────────────────────────────


class PyMuPDFAdapter:
    """PyMuPDF4LLM — fast, dependency-light Markdown extraction."""

    id = "pymupdf"
    requires_models = False

    def is_available(self) -> bool:
        return _module_available("pymupdf4llm") or _module_available("pymupdf")

    def models_ready(self) -> bool:
        return True

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        raise PdfEngineError("PyMuPDF does not need any models")

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        try:
            import pymupdf4llm
        except ImportError as err:
            raise MissingDependencyError(
                self.id,
                "PyMuPDF4LLM is not installed in this environment",
                _install_hint(self.id),
            ) from err

        progress_cb("Extracting text with PyMuPDF...")
        with tempfile.TemporaryDirectory(prefix="llm-wiki-pymupdf-") as tmp:
            image_dir = Path(tmp)
            try:
                markdown = pymupdf4llm.to_markdown(
                    str(pdf_path),
                    write_images=True,
                    image_path=str(image_dir),
                    image_format="png",
                )
            except TypeError:
                # Older releases do not know ``image_format``.
                markdown = pymupdf4llm.to_markdown(
                    str(pdf_path),
                    write_images=True,
                    image_path=str(image_dir),
                )
            images = _collect_images_from_dir(image_dir)
        markdown = _normalise_pymupdf_markdown(markdown)
        # PyMuPDF4LLM references the images by their absolute temp path. Point
        # the Markdown at the plain file name so the front end can resolve it
        # without knowing anything about the temp directory.
        for image in images:
            if image.source:
                markdown = markdown.replace(image.source, image.name)
        return PdfParseResult(markdown=markdown, images=images, confidence=None, engine=self.id)


def _normalise_pymupdf_markdown(value: Any) -> str:
    """Flatten PyMuPDF4LLM's return value into a single Markdown string.

    ``to_markdown`` returns a string normally, but a list of page chunks when
    ``page_chunks`` is enabled. Only the plain string form is used here, so a
    list is joined defensively rather than assumed away.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        chunks: list[str] = []
        for item in value:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n\n".join(chunks)
    return str(value or "")


def _collect_images_from_dir(root: Path) -> list[PdfImage]:
    """Read every image file below ``root`` into :class:`PdfImage` entries."""
    images: list[PdfImage] = []
    if not root.exists():
        return images
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if _guess_mime(path.name) == "application/octet-stream":
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        images.append(
            PdfImage(
                name=path.name,
                data=data,
                mime=_guess_mime(path.name),
                source=str(path).replace("\\", "/"),
            )
        )
    return images


# ── pdfmux ───────────────────────────────────────────────────────────────


class PdfmuxAdapter:
    """pdfmux — self-healing multi-channel extraction with a confidence score."""

    id = "pdfmux"
    requires_models = True

    def is_available(self) -> bool:
        return _module_available("pdfmux")

    def models_ready(self) -> bool:
        """pdfmux only needs models for its ``[tables]`` extra."""
        try:
            importlib.import_module("pdfmux.tables")
        except ImportError:
            # No tables extra — nothing to download, the base engine is ready.
            return True
        except Exception:  # noqa: BLE001 - a broken install must not crash the status page
            return False
        from .pdf_models import models_marker_path, read_models_marker

        return read_models_marker(models_marker_path()).get("pdfmux", False) is True

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        try:
            importlib.import_module("pdfmux.tables")
        except ImportError as err:
            raise PdfEngineError(
                "pdfmux was installed without the [tables] extra — reinstall with "
                '`pip install "pdfmux[tables]"` to enable table extraction'
            ) from err
        _run_download_command(
            [sys.executable, "-c", "from pdfmux.tables import warm; warm()"],
            source,
            progress_cb,
            cancel_event=cancel_event,
        )

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        try:
            import pdfmux
        except ImportError as err:
            raise MissingDependencyError(
                self.id,
                "pdfmux is not installed in this environment",
                _install_hint(self.id),
            ) from err

        quality = str(options.get("quality") or "standard").strip().lower()
        if quality not in ("fast", "standard", "high"):
            quality = "standard"
        progress_cb(f"Extracting text with pdfmux ({quality} quality)...")

        # pdfmux exposes two shapes: a ``process()`` entry point that returns a
        # result object, and the older ``extract_text`` / ``extract_json``
        # helpers. Support both so the adapter survives minor releases.
        process = getattr(pdfmux, "process", None)
        if callable(process):
            try:
                result = process(str(pdf_path), quality=quality)
            except TypeError:
                result = process(str(pdf_path))
            return PdfParseResult(
                markdown=str(_first_attr(result, "text", "markdown", "md") or ""),
                images=_collect_images_from_result(result),
                confidence=_normalise_confidence(_first_attr(result, "confidence")),
                engine=self.id,
            )

        extract_text = getattr(pdfmux, "extract_text", None)
        if not callable(extract_text):
            raise PdfEngineError(
                "The installed pdfmux version exposes neither process() nor extract_text()"
            )
        markdown = extract_text(str(pdf_path), quality=quality)

        confidence: float | None = None
        extract_json = getattr(pdfmux, "extract_json", None)
        if callable(extract_json):
            try:
                payload = extract_json(str(pdf_path), quality=quality)
            except Exception:  # noqa: BLE001 - the JSON pass is optional
                payload = None
            if payload is not None:
                confidence = _normalise_confidence(_first_attr(payload, "confidence"))
                images = _collect_images_from_result(payload)
            else:
                images = []
        else:
            images = []

        return PdfParseResult(
            markdown=str(markdown or ""),
            images=images,
            confidence=confidence,
            engine=self.id,
        )


def _first_attr(obj: Any, *names: str) -> Any:
    """Return the first non-``None`` attribute (or mapping key) of ``obj``."""
    for name in names:
        value = getattr(obj, name, None)
        if value is None and isinstance(obj, dict):
            value = obj.get(name)
        if value is not None:
            return value
    return None


def _collect_images_from_result(result: Any) -> list[PdfImage]:
    """Best-effort image collection from an arbitrary engine result object."""
    images: list[PdfImage] = []
    raw = _first_attr(result, "images", "page_images", "image_paths")
    if not raw:
        return images
    if isinstance(raw, dict):
        entries = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        entries = [(f"image-{index + 1}", item) for index, item in enumerate(raw)]
    else:
        return images

    for name, payload in entries:
        data: bytes | None = None
        mime = _guess_mime(str(name))
        if isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        elif isinstance(payload, str):
            candidate = Path(payload)
            if candidate.is_file():
                try:
                    data = candidate.read_bytes()
                    mime = _guess_mime(candidate.name)
                except OSError:
                    data = None
            else:
                try:
                    data = base64.b64decode(re.sub(r"\s+", "", payload))
                except (binascii.Error, ValueError):
                    data = None
        else:
            # PIL image
            save = getattr(payload, "save", None)
            if callable(save):
                buffer = io.BytesIO()
                try:
                    save(buffer, format="PNG")
                    data = buffer.getvalue()
                    mime = "image/png"
                except Exception:  # noqa: BLE001 - a broken image must not fail the parse
                    data = None
        if data:
            images.append(PdfImage(name=str(name), data=data, mime=mime))
    return images


# ── Docling ──────────────────────────────────────────────────────────────


class DoclingAdapter:
    """IBM Docling — layout + table structure models, in-process or remote."""

    id = "docling"
    requires_models = True

    def is_available(self) -> bool:
        return _module_available("docling")

    def models_ready(self) -> bool:
        from .pdf_models import docling_artifacts_dir, models_marker_path, read_models_marker

        if read_models_marker(models_marker_path()).get("docling", False) is True:
            return True
        # The models may have been fetched on the engine's first run instead
        # of through our download button.
        if _cache_dir_has_content(docling_artifacts_dir()):
            return True
        default_dir = Path.home() / ".cache" / "docling" / "models"
        return _cache_dir_has_content(default_dir)

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        from .pdf_models import docling_artifacts_dir

        target = docling_artifacts_dir()
        target.mkdir(parents=True, exist_ok=True)
        if shutil.which("docling-tools"):
            _run_download_command(
                ["docling-tools", "models", "download", "--output-dir", str(target)],
                source,
                progress_cb,
                env_extra={"DOCLING_ARTIFACTS_PATH": str(target)},
                cancel_event=cancel_event,
            )
            return
        progress_cb("docling-tools CLI not found, falling back to the Python API...")
        try:
            from docling.utils.model_downloader import download_models as api_download
        except ImportError as err:
            raise PdfEngineError(
                "Docling is installed but its model downloader could not be imported"
            ) from err
        progress_cb(f"Downloading Docling models into {target}...")
        if cancel_event is not None and cancel_event.is_set():
            raise PdfEngineError("The model download was cancelled")
        api_download(output_dir=target)
        if cancel_event is not None and cancel_event.is_set():
            raise PdfEngineError("The model download was cancelled")

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        endpoint = str(options.get("endpoint") or "").strip()
        if endpoint:
            return self._parse_remote(endpoint, pdf_path, options, progress_cb)
        return self._parse_local(pdf_path, options, progress_cb)

    # -- in-process ------------------------------------------------------

    def _parse_local(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        try:
            from docling.document_converter import DocumentConverter
        except ImportError as err:
            raise MissingDependencyError(
                self.id,
                "Docling is not installed in this environment",
                _install_hint(self.id),
            ) from err

        from .pdf_models import docling_artifacts_dir

        artifacts = docling_artifacts_dir()
        progress_cb("Loading the Docling pipeline...")
        converter = _get_pipeline(
            f"docling:{artifacts}",
            lambda: _build_docling_converter(DocumentConverter, artifacts),
        )
        progress_cb("Converting with Docling...")
        with _HEAVY_ENGINE_LOCK:
            try:
                result = converter.convert(str(pdf_path))
            except Exception as err:  # noqa: BLE001 - docling raises many shapes
                raise PdfEngineError(f"Docling failed to convert the document: {err}") from err
        document = getattr(result, "document", None)
        if document is None:
            raise PdfEngineError("Docling returned no document")
        markdown = document.export_to_markdown()
        images = _collect_docling_pictures(document)
        return PdfParseResult(
            markdown=markdown, images=images, confidence=None, engine=self.id
        )

    # -- remote ----------------------------------------------------------

    def _parse_remote(
        self,
        endpoint: str,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        import httpx

        url = f"{endpoint.rstrip('/')}/v1/convert/file"
        progress_cb(f"Sending the document to the remote Docling service ({url})...")
        try:
            with pdf_path.open("rb") as handle:
                response = httpx.post(
                    url,
                    files={"files": (pdf_path.name, handle, "application/pdf")},
                    data={"to_formats": "md", "image_export_mode": "embedded"},
                    timeout=float(options.get("timeout") or 600.0),
                )
        except httpx.HTTPError as err:
            raise PdfEngineError(
                f"Could not reach the remote Docling service at {url}: {err}"
            ) from err
        if response.status_code >= 400:
            raise PdfEngineError(
                f"The remote Docling service returned HTTP {response.status_code}: "
                f"{response.text[:400]}"
            )
        try:
            payload = response.json()
        except ValueError as err:
            raise PdfEngineError("The remote Docling service returned invalid JSON") from err
        document = payload.get("document") or {}
        markdown = document.get("md_content") or document.get("markdown") or ""
        if not markdown:
            raise PdfEngineError("The remote Docling service returned no Markdown")
        markdown, images = _extract_data_uri_images(markdown)
        return PdfParseResult(
            markdown=markdown, images=images, confidence=None, engine=self.id
        )


def _docling_pdf_format() -> Any:
    """The PDF format enum member used as the ``format_options`` key.

    Docling renamed ``DocumentFormat`` to ``InputFormat`` and moved it between
    modules, so the lookup walks the known locations.
    """
    for module_name, attr in (
        ("docling.datamodel.document", "DocumentFormat"),
        ("docling.datamodel.base_models", "InputFormat"),
        ("docling.datamodel.base_models", "DocumentFormat"),
    ):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        enum_cls = getattr(module, attr, None)
        if enum_cls is None:
            continue
        pdf = getattr(enum_cls, "PDF", None)
        if pdf is not None:
            return pdf
    return None


def _build_docling_converter(document_converter_cls: Any, artifacts: Path) -> Any:
    """Instantiate a Docling converter pinned to our artifacts directory."""
    os.environ.setdefault("DOCLING_ARTIFACTS_PATH", str(artifacts))
    try:
        from docling.datamodel.pipeline_options import PdfPipelineOptions

        pipeline_options = PdfPipelineOptions()
        pipeline_options.artifacts_path = str(artifacts)
        pdf_format = _docling_pdf_format()
        if pdf_format is not None:
            return document_converter_cls(format_options={pdf_format: pipeline_options})
    except Exception:  # noqa: BLE001 - fall back to the default constructor
        logger.debug("[pdf-engine] falling back to the default Docling converter")
    return document_converter_cls()


def _collect_docling_pictures(document: Any) -> list[PdfImage]:
    """Collect the pictures Docling detected in the document."""
    images: list[PdfImage] = []
    pictures = getattr(document, "pictures", None) or []
    for index, picture in enumerate(pictures):
        image = getattr(picture, "image", None)
        if image is None:
            getter = getattr(picture, "get_image", None)
            if callable(getter):
                try:
                    image = getter(doc=document)
                except Exception:  # noqa: BLE001
                    image = None
        if image is None:
            continue
        try:
            data, mime = _pil_to_bytes(image)
        except Exception:  # noqa: BLE001 - a broken picture must not fail the parse
            continue
        name = str(getattr(picture, "name", "") or f"picture-{index + 1}.png")
        images.append(PdfImage(name=name, data=data, mime=mime))
    return images


# ── Marker ───────────────────────────────────────────────────────────────


class MarkerAdapter:
    """Marker / Surya — neural PDF pipeline, in-process or remote."""

    id = "marker"
    requires_models = True

    def is_available(self) -> bool:
        return _module_available("marker")

    def models_ready(self) -> bool:
        from .pdf_models import models_marker_path, read_models_marker

        if read_models_marker(models_marker_path()).get("marker", False) is True:
            return True
        hub = _hf_cache_dir()
        try:
            for entry in hub.iterdir():
                if entry.name.startswith("models--datalab-to--"):
                    return True
        except OSError:
            return False
        return False

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise PdfEngineError("The model download was cancelled")
        progress_cb("Resolving the Marker checkpoint list...")
        repos = _marker_checkpoint_repos()
        if not repos:
            raise PdfEngineError(
                "Could not determine the Marker checkpoints — install marker-pdf and retry"
            )
        try:
            from huggingface_hub import snapshot_download
        except ImportError as err:
            raise PdfEngineError(
                "huggingface_hub is not installed — it is required to pre-download "
                "the Marker models"
            ) from err
        with _apply_download_env(source):
            for repo_id in repos:
                if cancel_event is not None and cancel_event.is_set():
                    raise PdfEngineError("The model download was cancelled")
                progress_cb(f"Downloading {repo_id}...")
                try:
                    snapshot_download(repo_id=repo_id)
                except Exception as err:  # noqa: BLE001 - hub raises many shapes
                    raise PdfEngineError(
                        f"Failed to download the Marker checkpoint {repo_id}: {err}"
                    ) from err
                if cancel_event is not None and cancel_event.is_set():
                    raise PdfEngineError("The model download was cancelled")

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        endpoint = str(options.get("endpoint") or "").strip()
        if endpoint:
            return self._parse_remote(endpoint, pdf_path, options, progress_cb)
        return self._parse_local(pdf_path, options, progress_cb)

    def _parse_local(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        try:
            from marker.converters.pdf import PdfConverter
            from marker.models import create_model_dict
            from marker.output import text_from_rendered
        except ImportError as err:
            raise MissingDependencyError(
                self.id,
                "Marker is not installed in this environment",
                _install_hint(self.id),
            ) from err

        progress_cb("Loading the Marker models (first run downloads several GB)...")
        converter = _get_pipeline(
            "marker",
            lambda: PdfConverter(artifact_dict=create_model_dict()),
        )
        progress_cb("Converting with Marker...")
        with _HEAVY_ENGINE_LOCK:
            try:
                rendered = converter(str(pdf_path))
            except Exception as err:  # noqa: BLE001 - marker raises many shapes
                raise PdfEngineError(f"Marker failed to convert the document: {err}") from err
        try:
            text, _metadata, raw_images = text_from_rendered(rendered)
        except Exception:  # noqa: BLE001 - older/newer marker versions differ
            text = str(getattr(rendered, "markdown", "") or "")
            raw_images = getattr(rendered, "images", {}) or {}
        images = _collect_images_from_result({"images": raw_images})
        return PdfParseResult(
            markdown=str(text or ""), images=images, confidence=None, engine=self.id
        )

    def _parse_remote(
        self,
        endpoint: str,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        import httpx

        url = f"{endpoint.rstrip('/')}/api/v1/marker"
        progress_cb(f"Sending the document to the remote Marker service ({url})...")
        try:
            with pdf_path.open("rb") as handle:
                response = httpx.post(
                    url,
                    files={"file": (pdf_path.name, handle, "application/pdf")},
                    timeout=float(options.get("timeout") or 1800.0),
                )
        except httpx.HTTPError as err:
            raise PdfEngineError(
                f"Could not reach the remote Marker service at {url}: {err}"
            ) from err
        if response.status_code >= 400:
            raise PdfEngineError(
                f"The remote Marker service returned HTTP {response.status_code}: "
                f"{response.text[:400]}"
            )
        try:
            payload = response.json()
        except ValueError as err:
            raise PdfEngineError("The remote Marker service returned invalid JSON") from err
        markdown = payload.get("markdown") or payload.get("text") or ""
        if not markdown:
            raise PdfEngineError("The remote Marker service returned no Markdown")
        images: list[PdfImage] = []
        raw_images = payload.get("images")
        if isinstance(raw_images, dict):
            for name, encoded in raw_images.items():
                if not isinstance(encoded, str):
                    continue
                try:
                    data = base64.b64decode(re.sub(r"\s+", "", encoded))
                except (binascii.Error, ValueError):
                    continue
                images.append(
                    PdfImage(name=str(name), data=data, mime=_guess_mime(str(name)))
                )
        return PdfParseResult(
            markdown=str(markdown), images=images, confidence=None, engine=self.id
        )


def _marker_checkpoint_repos() -> tuple[str, ...]:
    """Read the checkpoint repositories Marker declares for this version.

    The list is version specific, so it is read from the installed package
    instead of being hard-coded. surya 3.x keeps the values on its
    ``settings`` object (``settings.settings``), older releases on the
    module itself — both are scanned.

    Only successful reads are memoized: a transient ImportError (marker
    installed after the first poll) must not pin an empty repo list for the
    process lifetime.
    """
    try:
        from surya import settings as surya_settings
    except ImportError:
        return ()
    return _marker_checkpoint_repos_cached(surya_settings)


@functools.lru_cache(maxsize=1)
def _marker_checkpoint_repos_cached(surya_settings: Any) -> tuple[str, ...]:
    repos: list[str] = []

    def _collect(obj: Any) -> None:
        if obj is None:
            return
        candidates = [
            getattr(obj, "MODEL_CHECKPOINT", None),
            getattr(obj, "CHECKPOINT", None),
        ]
        for candidate in candidates:
            if isinstance(candidate, str) and candidate:
                repos.append(candidate)
            elif isinstance(candidate, dict):
                repos.extend(str(key) for key in candidate)
        for name in dir(obj):
            if not name.isupper():
                continue
            value = getattr(obj, name, None)
            if isinstance(value, str) and value.startswith(("datalab-to/", "org/")):
                repos.append(value)

    _collect(surya_settings)
    _collect(getattr(surya_settings, "settings", None))
    seen: set[str] = set()
    unique: list[str] = []
    for repo in repos:
        if repo not in seen:
            seen.add(repo)
            unique.append(repo)
    return tuple(unique)


def _engine_model_urls(engine_id: str) -> list[dict[str, str]]:
    """The model source URLs of ``engine_id`` for the settings page.

    Both download sources are listed so users can reach the same weights
    from either the official host or the Chinese mirror.
    """
    if engine_id == "docling":
        return [
            {
                "labelKey": "pdfEngine.modelSourceOfficial",
                "param": "docling-project",
                "url": "https://huggingface.co/docling-project",
            },
            {
                "labelKey": "pdfEngine.modelSourceMirror",
                "param": "docling-project",
                "url": "https://hf-mirror.com/docling-project",
            },
        ]
    if engine_id == "marker":
        urls: list[dict[str, str]] = []
        for repo_id in _marker_checkpoint_repos():
            urls.append(
                {
                    "labelKey": "pdfEngine.modelSourceOfficial",
                    "param": repo_id,
                    "url": f"https://huggingface.co/{repo_id}",
                }
            )
            urls.append(
                {
                    "labelKey": "pdfEngine.modelSourceMirror",
                    "param": repo_id,
                    "url": f"https://hf-mirror.com/{repo_id}",
                }
            )
        return urls
    if engine_id == "paddleocr":
        return [
            {
                "labelKey": "pdfEngine.modelSourceOfficial",
                "param": "paddlepaddle",
                "url": "https://huggingface.co/paddlepaddle",
            },
            {
                "labelKey": "pdfEngine.modelSourceMirror",
                "param": "paddlepaddle",
                "url": "https://paddle-model-ecology.bj.bcebos.com",
            },
        ]
    return []


# ── PaddleOCR ────────────────────────────────────────────────────────────


class PaddleOCRAdapter:
    """PaddleOCR PP-StructureV3 — layout, table, formula and OCR models."""

    id = "paddleocr"
    requires_models = True

    def is_available(self) -> bool:
        return _module_available("paddleocr")

    def models_ready(self) -> bool:
        from .pdf_models import models_marker_path, read_models_marker

        if read_models_marker(models_marker_path()).get("paddleocr", False) is True:
            return True
        return _cache_dir_has_content(_paddlex_cache_dir())

    def download_models(
        self,
        progress_cb: ProgressCb,
        source: str = "official",
        cancel_event: threading.Event | None = None,
    ) -> None:
        try:
            from paddleocr import PPStructureV3
        except ImportError as err:
            raise MissingDependencyError(
                self.id,
                "PaddleOCR is not installed in this environment",
                _install_hint(self.id),
            ) from err
        if cancel_event is not None and cancel_event.is_set():
            raise PdfEngineError("The model download was cancelled")
        progress_cb("Instantiating PP-StructureV3 — this downloads every sub-model...")
        pipeline: Any = None
        try:
            with _apply_download_env(source):
                pipeline = PPStructureV3()
        except Exception as err:  # noqa: BLE001 - paddle raises many shapes
            raise PdfEngineError(f"Failed to download the PaddleOCR models: {err}") from err
        finally:
            del pipeline
        if cancel_event is not None and cancel_event.is_set():
            raise PdfEngineError("The model download was cancelled")

    def parse(
        self,
        pdf_path: Path,
        options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> PdfParseResult:
        try:
            from paddleocr import PPStructureV3
        except ImportError as err:
            raise MissingDependencyError(
                self.id,
                "PaddleOCR is not installed in this environment",
                _install_hint(self.id),
            ) from err

        language = str(options.get("language") or "ch").strip() or "ch"
        progress_cb(f"Loading the PP-StructureV3 pipeline (language: {language})...")
        pipeline = _get_pipeline(
            f"paddleocr:{language}",
            lambda: PPStructureV3(lang=language),
        )
        progress_cb("Running PP-StructureV3...")
        with _HEAVY_ENGINE_LOCK:
            try:
                pages = pipeline.predict(str(pdf_path))
            except Exception as err:  # noqa: BLE001 - paddle raises many shapes
                raise PdfEngineError(
                    f"PP-StructureV3 failed to parse the document: {err}"
                ) from err

        markdown_parts: list[Any] = []
        images: list[PdfImage] = []
        for page in pages or []:
            markdown = getattr(page, "markdown", None)
            if markdown is None and isinstance(page, dict):
                markdown = page.get("markdown")
            if markdown is None:
                continue
            markdown_parts.append(markdown)
            for name, payload in _markdown_images(markdown).items():
                image = _collect_images_from_result({"images": {name: payload}})
                images.extend(image)

        text = _merge_paddle_markdown(pipeline, markdown_parts)
        return PdfParseResult(
            markdown=text, images=images, confidence=None, engine=self.id
        )


def _markdown_images(markdown: Any) -> dict[str, Any]:
    """Return the ``markdown_images`` mapping of a PaddleOCR markdown result."""
    getter = getattr(markdown, "get", None)
    if callable(getter):
        try:
            value = getter("markdown_images", None)
        except TypeError:
            value = None
        if isinstance(value, dict):
            return value
    value = getattr(markdown, "markdown_images", None)
    return value if isinstance(value, dict) else {}


def _merge_paddle_markdown(pipeline: Any, parts: list[Any]) -> str:
    """Merge per-page markdown into one document."""
    if not parts:
        return ""
    try:
        merged = pipeline.concatenate_markdown_pages(parts)
    except Exception:  # noqa: BLE001 - older versions expose a different API
        merged = None
    if merged is not None:
        text = _first_attr(merged, "markdown_texts", "text", "markdown")
        if isinstance(text, str) and text.strip():
            return text
        if isinstance(text, list):
            return "\n\n".join(str(part) for part in text)
    chunks: list[str] = []
    for part in parts:
        text = _first_attr(part, "markdown_texts", "text", "markdown")
        if isinstance(text, str):
            chunks.append(text)
    return "\n\n".join(chunks)


# ── registry ─────────────────────────────────────────────────────────────

_ADAPTERS: dict[str, PdfEngineAdapter] = {
    "pdfium": PdfiumAdapter(),
    "pymupdf": PyMuPDFAdapter(),
    "pdfmux": PdfmuxAdapter(),
    "docling": DoclingAdapter(),
    "marker": MarkerAdapter(),
    "paddleocr": PaddleOCRAdapter(),
}

#: The engine used when the user has not picked one.
DEFAULT_ENGINE_ID = "pdfium"

#: Every engine id the app knows about, in display order.
ENGINE_IDS = ("pdfium", "mineru", "docling", "marker", "paddleocr", "pymupdf", "pdfmux")


class UnknownEngineError(PdfEngineError):
    """The requested engine id is not registered."""


def get_adapter(engine_id: str) -> PdfEngineAdapter:
    """Look up an adapter by id."""
    key = (engine_id or "").strip().lower()
    adapter = _ADAPTERS.get(key)
    if adapter is None:
        raise UnknownEngineError(
            f"Unknown PDF engine '{engine_id}'. Available engines: "
            f"{', '.join(sorted(_ADAPTERS))}"
        )
    return adapter


def list_adapters() -> list[PdfEngineAdapter]:
    """Every registered adapter, in display order."""
    return [_ADAPTERS[key] for key in ENGINE_IDS if key in _ADAPTERS]


def parse_pdf(
    engine_id: str,
    pdf_path: Path,
    options: dict[str, Any] | None = None,
    progress_cb: ProgressCb | None = None,
) -> PdfParseResult:
    """Parse ``pdf_path`` with ``engine_id``."""
    adapter = get_adapter(engine_id)
    callback: ProgressCb = progress_cb or (lambda _message: None)
    path = Path(pdf_path)
    if not path.is_file():
        raise PdfEngineError(f"The PDF file does not exist: {path}")
    callback(f"Parsing with the {adapter.id} engine...")
    return adapter.parse(path, dict(options or {}), callback)
