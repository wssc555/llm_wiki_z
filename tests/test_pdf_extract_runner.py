"""Tests for the killable PDF text-extraction subprocess boundary."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from llm_wiki_server.commands import pdf_extract_runner
from llm_wiki_server.commands.pdf_extract_child import main as child_main


@pytest.fixture(scope="module")
def sample_pdf(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A tiny one-line PDF, generated the same way the engine tests do."""
    pymupdf = pytest.importorskip("pymupdf")
    path = tmp_path_factory.mktemp("pdf-extract") / "sample.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Hello killable extraction", fontsize=18)
    doc.save(str(path))
    doc.close()
    return path


def test_child_extracts_text(sample_pdf: Path, tmp_path: Path) -> None:
    request_path = tmp_path / "request.json"
    response_path = tmp_path / "response.json"
    request_path.write_text(
        json.dumps({"path": str(sample_pdf), "include_images": False}),
        encoding="utf-8",
    )
    assert child_main([str(request_path), str(response_path)]) == 0
    payload = json.loads(response_path.read_text(encoding="utf-8"))
    assert "Hello killable extraction" in payload["text"]


def test_child_reports_extraction_errors(tmp_path: Path) -> None:
    request_path = tmp_path / "request.json"
    response_path = tmp_path / "response.json"
    request_path.write_text(
        json.dumps({"path": str(tmp_path / "missing.pdf"), "include_images": False}),
        encoding="utf-8",
    )
    assert child_main([str(request_path), str(response_path)]) == 1
    payload = json.loads(response_path.read_text(encoding="utf-8"))
    assert "error" in payload
    assert "text" not in payload


def test_child_rejects_malformed_requests(tmp_path: Path) -> None:
    request_path = tmp_path / "request.json"
    response_path = tmp_path / "response.json"
    request_path.write_text("[]", encoding="utf-8")
    assert child_main([str(request_path), str(response_path)]) == 2
    payload = json.loads(response_path.read_text(encoding="utf-8"))
    assert "error" in payload


def test_runner_end_to_end(sample_pdf: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_extract_runner, "DEFAULT_TIMEOUT_S", 300)
    text = pdf_extract_runner.run_pdf_text_extract(str(sample_pdf), timeout_s=120)
    assert "Hello killable extraction" in text


def test_runner_terminates_on_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A wedged child is killed at the deadline and surfaces a clear error."""

    def hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="child", timeout=5)

    monkeypatch.setattr(pdf_extract_runner.subprocess, "run", hang)
    monkeypatch.setattr(pdf_extract_runner.tempfile, "mkdtemp", lambda **_: str(tmp_path))
    with pytest.raises(TimeoutError) as exc:
        pdf_extract_runner.run_pdf_text_extract(str(tmp_path / "wedged.pdf"), timeout_s=5)
    assert "deadline" in str(exc.value)
    # No partial cache file may exist next to a terminated extraction.
    assert not (tmp_path / "wedged.cache").exists()


def test_runner_reports_child_failure_without_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    response_path = tmp_path / "response.json"

    def complete(*args: object, **kwargs: object) -> object:
        response_path.write_text(json.dumps({"error": "Failed to open PDF"}), encoding="utf-8")
        return mock.Mock(returncode=1)

    monkeypatch.setattr(pdf_extract_runner.subprocess, "run", complete)
    monkeypatch.setattr(pdf_extract_runner.tempfile, "mkdtemp", lambda **_: str(tmp_path))
    with pytest.raises(RuntimeError) as exc:
        pdf_extract_runner.run_pdf_text_extract(str(tmp_path / "broken.pdf"), timeout_s=60)
    assert "Failed to open PDF" in str(exc.value)


def test_runner_falls_back_to_inprocess_without_interpreter(
    monkeypatch: pytest.MonkeyPatch, sample_pdf: Path,
) -> None:
    monkeypatch.setattr(pdf_extract_runner.sys, "executable", "")
    text = pdf_extract_runner.run_pdf_text_extract(str(sample_pdf), timeout_s=120)
    assert "Hello killable extraction" in text


def test_timeout_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_WIKI_PDF_EXTRACT_TIMEOUT_S", "42")
    assert pdf_extract_runner.extract_timeout_s() == 42
    monkeypatch.setenv("LLM_WIKI_PDF_EXTRACT_TIMEOUT_S", "bogus")
    assert pdf_extract_runner.extract_timeout_s() == pdf_extract_runner.DEFAULT_TIMEOUT_S
    monkeypatch.setenv("LLM_WIKI_PDF_EXTRACT_TIMEOUT_S", "-1")
    assert pdf_extract_runner.extract_timeout_s() == pdf_extract_runner.DEFAULT_TIMEOUT_S


def test_child_module_is_invokable() -> None:
    """``python -m llm_wiki_server.commands.pdf_extract_child`` stays runnable."""
    completed = subprocess.run(
        [sys.executable, "-m", "llm_wiki_server.commands.pdf_extract_child"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 2
    assert "usage" in completed.stderr
