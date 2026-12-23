"""Contract tests for the PDF engine adapters.

The heavy engines (Docling / Marker / PaddleOCR) need multi-gigabyte model
downloads, so those are only checked for *availability* — the parsing itself
is covered by the engines that ship without models.
"""

from __future__ import annotations

import asyncio
import inspect
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from llm_wiki_server.commands import pdf_models, pdf_parse


@pytest.fixture(scope="module")
def sample_pdf(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A tiny PDF with one line of text and one embedded image."""
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path_factory.mktemp("pdf-engine") / "sample.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Hello PDF engine world", fontsize=18)
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40))
    pixmap.set_rect(pixmap.irect, (200, 30, 90))
    page.insert_image(pymupdf.Rect(72, 200, 172, 300), pixmap=pixmap)
    doc.save(str(path))
    doc.close()
    return path


def _auth(settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


def _http_client(monkeypatch: pytest.MonkeyPatch, project_path: Path):
    """A test client with one registered project."""
    from fastapi.testclient import TestClient
    from llm_wiki_server import config, projects
    from llm_wiki_server.events import EventBus
    from llm_wiki_server.http import create_app

    tmp = Path(tempfile.mkdtemp(prefix="llmwiki-pdfengine-"))
    settings = config.Settings(data_dir=tmp, web_token="tok-1")
    config.invalidate_app_state_cache()
    app = create_app(settings, EventBus())
    project = {
        "id": "proj-1",
        "name": "demo",
        "path": str(project_path),
        "current": True,
    }
    monkeypatch.setattr(projects, "load_projects", lambda _s: [project])
    return TestClient(app), settings


# ── registry ─────────────────────────────────────────────────────────────


def test_every_engine_id_has_an_adapter() -> None:
    for engine in pdf_parse.ENGINE_IDS:
        if engine == "mineru":
            # MinerU is driven from the front end — it has no server adapter.
            continue
        adapter = pdf_parse.get_adapter(engine)
        assert adapter.id == engine


def test_unknown_engine_raises() -> None:
    with pytest.raises(pdf_parse.UnknownEngineError):
        pdf_parse.get_adapter("does-not-exist")


def test_default_engine_is_pdfium() -> None:
    assert pdf_parse.DEFAULT_ENGINE_ID == "pdfium"


# ── adapter contract ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "engine", ["pdfium", "pymupdf", "pdfmux", "docling", "marker", "paddleocr"]
)
def test_adapters_satisfy_the_contract(engine: str) -> None:
    adapter = pdf_parse.get_adapter(engine)
    assert isinstance(adapter.id, str)
    assert adapter.id == engine
    assert isinstance(adapter.requires_models, bool)
    assert isinstance(adapter.is_available(), bool)
    assert isinstance(adapter.models_ready(), bool)
    assert callable(adapter.download_models)
    assert callable(adapter.parse)


def test_every_downloadable_adapter_accepts_cancel_event() -> None:
    for adapter in pdf_parse.list_adapters():
        if not adapter.requires_models:
            continue
        signature = inspect.signature(adapter.download_models)
        assert "cancel_event" in signature.parameters, adapter.id


def test_engines_without_models_report_ready() -> None:
    assert pdf_parse.get_adapter("pdfium").models_ready() is True
    assert pdf_parse.get_adapter("pymupdf").models_ready() is True


def test_missing_dependency_message_carries_the_install_command() -> None:
    error = pdf_parse.MissingDependencyError("docling", "Docling is missing", "uv sync")
    assert "uv sync" in str(error)
    assert error.install == "uv sync"
    assert error.engine == "docling"


# ── parsing ──────────────────────────────────────────────────────────────


def test_pdfium_adapter_extracts_the_text(sample_pdf: Path) -> None:
    result = pdf_parse.parse_pdf("pdfium", sample_pdf)
    assert result.engine == "pdfium"
    assert "Hello PDF engine world" in result.markdown
    assert result.confidence is None


def test_pymupdf_adapter_extracts_text_and_images(sample_pdf: Path) -> None:
    result = pdf_parse.parse_pdf("pymupdf", sample_pdf)
    assert result.engine == "pymupdf"
    assert "Hello PDF engine world" in result.markdown
    assert len(result.images) >= 1
    image = result.images[0]
    assert image.data
    assert image.mime.startswith("image/")
    # The Markdown must reference the image by a name the front end can map.
    assert image.name in result.markdown


def test_pdfmux_adapter_reports_a_confidence(sample_pdf: Path) -> None:
    result = pdf_parse.parse_pdf("pdfmux", sample_pdf)
    assert result.engine == "pdfmux"
    assert "Hello PDF engine world" in result.markdown
    assert result.confidence is None or 0.0 <= result.confidence <= 1.0


def test_parse_rejects_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(pdf_parse.PdfEngineError):
        pdf_parse.parse_pdf("pdfium", tmp_path / "nope.pdf")


def test_parse_reports_progress(sample_pdf: Path) -> None:
    messages: list[str] = []
    pdf_parse.parse_pdf("pdfium", sample_pdf, {}, messages.append)
    assert messages


# ── helpers ──────────────────────────────────────────────────────────────


def test_confidence_is_normalised_to_zero_one() -> None:
    assert pdf_parse._normalise_confidence(0.5) == 0.5
    assert pdf_parse._normalise_confidence(87) == pytest.approx(0.87)
    assert pdf_parse._normalise_confidence(None) is None
    assert pdf_parse._normalise_confidence("nonsense") is None


def test_data_uri_images_are_extracted() -> None:
    import base64

    payload = base64.b64encode(b"\x89PNG-ish").decode("ascii")
    markdown = f"# Title\n\n![alt](data:image/png;base64,{payload})\n"
    cleaned, images = pdf_parse._extract_data_uri_images(markdown)
    assert len(images) == 1
    assert images[0].mime == "image/png"
    assert images[0].data == b"\x89PNG-ish"
    assert "data:image" not in cleaned
    assert images[0].name in cleaned


def test_marker_checkpoints_read_from_the_settings_instance() -> None:
    """surya 3.x keeps the checkpoints on the Settings object, not the module."""
    repos = pdf_parse._marker_checkpoint_repos()
    assert repos, "surya settings must expose at least one checkpoint repo"
    assert any(repo.startswith("datalab-to/") for repo in repos)


def test_download_command_cancel_terminates_the_subprocess() -> None:
    cancel_event = threading.Event()

    def cancel_later() -> None:
        time.sleep(0.5)
        cancel_event.set()

    threading.Thread(target=cancel_later, daemon=True).start()
    started = time.monotonic()
    with pytest.raises(pdf_parse.PdfEngineError) as exc:
        pdf_parse._run_download_command(
            [sys.executable, "-c", "print('started', flush=True); import time; time.sleep(60)"],
            "official",
            lambda _message: None,
            cancel_event=cancel_event,
        )
    assert "cancelled" in str(exc.value)
    assert time.monotonic() - started < 20


def test_download_env_only_mirrors_when_asked() -> None:
    assert pdf_parse._download_env("official") == {}
    mirror = pdf_parse._download_env("cn-mirror")
    assert mirror["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert mirror["PADDLE_PDX_MODEL_SOURCE"] == "BOS"


# ── model status ─────────────────────────────────────────────────────────


def test_status_lists_every_engine() -> None:
    status = pdf_models.all_engine_status()
    ids = {engine["id"] for engine in status["engines"]}
    assert "pdfium" in ids
    assert "docling" in ids
    assert status["modelEngines"]


def test_status_reports_availability() -> None:
    status = pdf_models.engine_status("pdfium")
    assert status["id"] == "pdfium"
    assert status["requiresModels"] is False
    assert status["modelsReady"] is True
    assert status["modelUrls"] == []


def test_status_exposes_model_urls() -> None:
    marker = pdf_models.engine_status("marker")
    marker_urls = [item["url"] for item in marker["modelUrls"]]
    assert any(url.startswith("https://huggingface.co/datalab-to/") for url in marker_urls)
    assert any(url.startswith("https://hf-mirror.com/datalab-to/") for url in marker_urls)

    docling = pdf_models.engine_status("docling")
    assert any("docling-project" in item["url"] for item in docling["modelUrls"])

    paddle = pdf_models.engine_status("paddleocr")
    paddle_urls = [item["url"] for item in paddle["modelUrls"]]
    assert any("huggingface.co" in url for url in paddle_urls)
    assert any("bcebos.com" in url for url in paddle_urls)


def test_downloading_models_for_an_engine_that_needs_none_fails() -> None:
    with pytest.raises(pdf_parse.PdfEngineError):
        pdf_models.start_download("pdfium", "official")


def test_download_progress_for_an_unknown_engine_is_rejected() -> None:
    with pytest.raises(pdf_parse.UnknownEngineError):
        pdf_parse.get_adapter("nope")


def test_model_marker_round_trip(tmp_path: Path) -> None:
    marker = tmp_path / "pdf-engine-models.json"
    pdf_models.write_models_marker({"docling": True}, marker)
    assert pdf_models.read_models_marker(marker)["docling"] is True
    assert pdf_models.read_models_marker(tmp_path / "missing.json") == {}


def test_model_marker_path_is_inside_the_app_data_dir() -> None:
    assert pdf_models.models_marker_path().name == pdf_models.MODELS_MARKER_FILENAME


# ── HTTP surface ─────────────────────────────────────────────────────────


def test_http_status_endpoint_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The status route is reachable and returns the engine table."""
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.get("/api/v1/pdf-engines/status", headers=_auth(settings))
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert any(engine["id"] == "pdfium" for engine in body["engines"])


def test_http_parse_route_rejects_an_outside_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A parse request may not read a file outside the project."""
    outside = Path(tempfile.mkdtemp(prefix="llmwiki-outside-")) / "secret.pdf"
    outside.write_bytes(b"%PDF-1.4\n")
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.post(
            "/api/v1/projects/proj-1/pdf-parse",
            json={"engine": "pdfium", "sourcePath": str(outside)},
            headers=_auth(settings),
        )
        assert response.status_code == 403


def test_http_parse_route_requires_the_engine_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.post(
            "/api/v1/projects/proj-1/pdf-parse",
            json={"sourcePath": str(tmp_path / "x.pdf")},
            headers=_auth(settings),
        )
        assert response.status_code == 400


def test_http_parse_route_parses_a_pdf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sample_pdf: Path
) -> None:
    """The happy path: a PDF inside the project is parsed."""
    inside = tmp_path / "doc.pdf"
    shutil.copy(sample_pdf, inside)
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.post(
            "/api/v1/projects/proj-1/pdf-parse",
            json={"engine": "pdfium", "sourcePath": str(inside)},
            headers=_auth(settings),
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["engine"] == "pdfium"
        assert "Hello PDF engine world" in body["markdown"]


def test_http_model_progress_route_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.get(
            "/api/v1/pdf-engines/docling/models/progress", headers=_auth(settings)
        )
        assert response.status_code == 200
        assert response.json()["ok"] is True


def test_http_model_progress_route_rejects_an_unknown_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.get(
            "/api/v1/pdf-engines/nope/models/progress", headers=_auth(settings)
        )
        assert response.status_code == 404


# ── engine scoped preprocessing cache ────────────────────────────────────


@pytest.mark.asyncio
async def test_read_file_uses_the_engine_scoped_cache(tmp_path: Path) -> None:
    """The engine-scoped cache file is preferred over the legacy one."""
    from llm_wiki_server.commands import fs as fs_cmd

    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    # The cache file is named after the source file plus the engine id.
    (cache_dir / "doc.pdf.docling.txt").write_text("docling text", encoding="utf-8")
    (cache_dir / "doc.pdf.txt").write_text("legacy text", encoding="utf-8")

    text = await fs_cmd.read_file(str(source), False, "docling")
    assert text == "docling text"

    # A different engine must not reuse the docling parse — it falls through
    # to the built-in extraction, which fails on this stub file.
    with pytest.raises(RuntimeError):
        await fs_cmd.read_file(str(source), False, "pymupdf")


@pytest.mark.asyncio
async def test_read_file_falls_back_to_the_legacy_cache_for_mineru(tmp_path: Path) -> None:
    from llm_wiki_server.commands import fs as fs_cmd

    source = tmp_path / "legacy.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    (cache_dir / "legacy.pdf.txt").write_text("legacy mineru text", encoding="utf-8")

    text = await fs_cmd.read_file(str(source), False, "mineru")
    assert text == "legacy mineru text"


def test_asyncio_is_available() -> None:
    assert asyncio.get_event_loop_policy() is not None
