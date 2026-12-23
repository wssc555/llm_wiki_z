"""Tests for local embedding model support (design: 向量嵌入页本地模型支持设计文档).

Weight-gated: no real model weights are downloaded here. Inference is exercised
through a fake sentence-transformers model so role prefixes, ``prompt_name``
handling, MRL truncation and re-normalisation are all verified deterministically.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from llm_wiki_server.commands import (
    embedding_models,
    local_embedding,
    model_sources,
    page_embedding,
    pdf_parse,
)


class _FakeEncoded:
    def __init__(self, rows: list[list[float]]) -> None:
        self._rows = rows

    def tolist(self) -> list[list[float]]:
        return self._rows


class _FakeModel:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def encode(self, texts: list[str], **kwargs: Any) -> _FakeEncoded:
        self.calls.append({"texts": list(texts), "kwargs": dict(kwargs)})
        # 1024 dims so bge-m3 / gemma / nomic all fit; values vary per input.
        rows = []
        for index, text in enumerate(texts):
            base = 1.0 + (len(text) % 7) + index * 0.1
            rows.append([base] * 1024)
        return _FakeEncoded(rows)


def _hash_without_mode(revision: str, settings: page_embedding.EmbeddingSettings) -> str:
    signature = {
        "revision": revision,
        "endpoint": settings.endpoint.strip(),
        "model": settings.model.strip(),
        "outputDimensionality": settings.output_dimensionality,
        "extraHeaders": settings.extra_headers,
        "maxChunkChars": (
            page_embedding.DEFAULT_CHUNK_CHARS
            if settings.max_chunk_chars is None
            else settings.max_chunk_chars
        ),
        "overlapChunkChars": (
            page_embedding.DEFAULT_OVERLAP_CHARS
            if settings.overlap_chunk_chars is None
            else settings.overlap_chunk_chars
        ),
    }
    serialized = json.dumps(signature, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return "sha256:" + hashlib.sha256(serialized.encode("utf-8")).hexdigest()


# ── registry / specs ─────────────────────────────────────────────────────


def test_registry_has_the_three_models() -> None:
    assert local_embedding.MODEL_IDS == ("nomic-embed-text", "bge-m3", "embeddinggemma-2")
    nomic = local_embedding.get_model_spec("nomic-embed-text")
    assert nomic.repo_id == "nomic-ai/nomic-embed-text-v1.5"
    assert nomic.native_dim == 768
    assert nomic.mrl_dims == (256, 512, 768)
    assert nomic.query_prefix == "search_query: "
    assert nomic.document_prefix == "search_document: "
    assert nomic.max_chunk_tokens == 8192

    bge = local_embedding.get_model_spec("bge-m3")
    assert bge.repo_id == "BAAI/bge-m3"
    assert bge.native_dim == 1024
    assert bge.mrl_dims == ()
    assert bge.dimension_options == (1024,)

    gemma = local_embedding.get_model_spec("embeddinggemma-2")
    assert gemma.repo_id == "google/embeddinggemma-2"
    assert gemma.native_dim == 768
    assert gemma.mrl_dims == (128, 256, 512, 768)
    assert gemma.prompt_names == {"query": "SearchQuery", "document": "Document"}


def test_unknown_model_is_rejected() -> None:
    with pytest.raises(local_embedding.LocalEmbeddingError):
        local_embedding.get_model_spec("nope")


def test_normalize_dimension_rules() -> None:
    assert local_embedding.normalize_dimension("nomic-embed-text", None) == 768
    assert local_embedding.normalize_dimension("nomic-embed-text", 256) == 256
    assert local_embedding.normalize_dimension("nomic-embed-text", 9999) == 768
    # bge-m3 has no MRL truncation.
    assert local_embedding.normalize_dimension("bge-m3", 512) == 1024
    assert local_embedding.normalize_dimension("embeddinggemma-2", 128) == 128


# ── config coercion + fingerprint ────────────────────────────────────────


def test_coerce_legacy_cloud_config_keeps_fingerprint() -> None:
    raw = {
        "enabled": True,
        "endpoint": "http://127.0.0.1:1234/v1/embeddings",
        "apiKey": "secret",
        "model": "text-embedding-3-small",
        "outputDimensionality": 1024,
        "maxChunkChars": 1200,
        "extraHeaders": {"X-Test": "1"},
    }
    settings = page_embedding.coerce_embedding_config(raw)
    assert settings.mode == "cloud"
    assert settings.endpoint == raw["endpoint"]
    assert settings.model == raw["model"]
    # Cloud fingerprints must stay byte-identical to the legacy format.
    assert page_embedding.embedding_fingerprint("rev1", settings) == _hash_without_mode("rev1", settings)


def test_coerce_missing_mode_defaults_to_cloud() -> None:
    settings = page_embedding.coerce_embedding_config(
        {"enabled": True, "endpoint": "https://example.com/v1/embeddings", "model": "m"}
    )
    assert settings.mode == "cloud"


def test_embedding_config_fingerprint_semantics() -> None:
    """Settings-only fingerprint: model/dimension changes matter, source does not."""
    base = {
        "mode": "local",
        "enabled": True,
        "local": {"model": "nomic-embed-text", "dimension": 768, "modelSource": "cn-mirror"},
    }
    current = page_embedding.coerce_embedding_config(base)
    fingerprint = page_embedding.embedding_config_fingerprint(current)
    assert fingerprint.startswith("cfg-sha256:")

    other_model = page_embedding.coerce_embedding_config(
        {**base, "local": {"model": "bge-m3", "dimension": 1024}}
    )
    other_dim = page_embedding.coerce_embedding_config(
        {**base, "local": {"model": "nomic-embed-text", "dimension": 256}}
    )
    assert fingerprint != page_embedding.embedding_config_fingerprint(other_model)
    assert fingerprint != page_embedding.embedding_config_fingerprint(other_dim)

    # modelSource / concurrency / batchSize never require a rebuild (§6.3).
    other_source = page_embedding.coerce_embedding_config(
        {**base, "local": {"model": "nomic-embed-text", "dimension": 768, "modelSource": "official"}}
    )
    assert fingerprint == page_embedding.embedding_config_fingerprint(other_source)

    # Cloud mode keeps the legacy per-page format byte-identical and the
    # settings-only hash independent of any page revision.
    cloud = page_embedding.coerce_embedding_config(
        {"enabled": True, "endpoint": "https://example.com/v1/embeddings", "model": "m"}
    )
    assert page_embedding.embedding_fingerprint("rev1", cloud) == _hash_without_mode("rev1", cloud)
    assert page_embedding.embedding_config_fingerprint(cloud).startswith("cfg-sha256:")


def test_vector_index_stale_semantics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Marker missing → conservative False; mismatch with rows → stale."""
    from llm_wiki_server.storage import lance

    project = tmp_path / "proj"
    project.mkdir()
    settings = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "nomic-embed-text", "dimension": 768}}
    )

    class _FakeDb:
        def open_table(self, _name: str) -> object:
            return object()

    monkeypatch.setattr(page_embedding.lance, "connect", lambda _p: _FakeDb())
    monkeypatch.setattr(
        page_embedding.lance, "list_tables", lambda _db: [page_embedding.lance.TABLE_V2]
    )
    monkeypatch.setattr(page_embedding.lance, "table_row_count", lambda _t, _p=None: 12)

    # No v2 table at all → not stale.
    monkeypatch.setattr(page_embedding.lance, "list_tables", lambda _db: [])
    assert page_embedding.vector_index_stale(str(project), settings) is False
    monkeypatch.setattr(
        page_embedding.lance, "list_tables", lambda _db: [page_embedding.lance.TABLE_V2]
    )

    # Rows exist but the marker was never written (pre-upgrade data) → False.
    assert page_embedding.vector_index_stale(str(project), settings) is False

    # Marker matches the current config → False.
    lance.save_config_fingerprint(str(project), page_embedding.embedding_config_fingerprint(settings))
    assert page_embedding.vector_index_stale(str(project), settings) is False

    # Config changed since the last embed → stale.
    other = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "bge-m3", "dimension": 1024}}
    )
    assert page_embedding.vector_index_stale(str(project), other) is True

    # Empty table → nothing to rebuild.
    monkeypatch.setattr(page_embedding.lance, "table_row_count", lambda _t, _p=None: 0)
    assert page_embedding.vector_index_stale(str(project), other) is False


def test_coerce_local_config_maps_shared_fields() -> None:
    settings = page_embedding.coerce_embedding_config(
        {
            "mode": "local",
            "enabled": True,
            "endpoint": "http://ignored",
            "model": "ignored",
            "local": {"model": "bge-m3", "dimension": 1024, "modelSource": "cn-mirror"},
        }
    )
    assert settings.mode == "local"
    assert settings.is_local is True
    assert settings.model == "bge-m3"
    assert settings.endpoint == "local://bge-m3"
    assert settings.output_dimensionality == 1024.0
    assert settings.local_dimension == 1024
    assert settings.api_key == ""
    assert settings.extra_headers is None


def test_coerce_local_defaults_to_nomic() -> None:
    settings = page_embedding.coerce_embedding_config({"mode": "local", "enabled": False})
    assert settings.model == "nomic-embed-text"
    assert settings.output_dimensionality == 768.0
    assert settings.endpoint == "local://nomic-embed-text"


def test_coerce_local_accepts_snake_case() -> None:
    settings = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "embeddinggemma-2", "dimension": 256}}
    )
    assert settings.model == "embeddinggemma-2"
    assert settings.local_dimension == 256


def test_fingerprint_sensitive_to_model_and_dimension() -> None:
    base = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "nomic-embed-text", "dimension": 768}}
    )
    other_dim = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "nomic-embed-text", "dimension": 256}}
    )
    other_model = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "bge-m3", "dimension": 768}}
    )
    fp = page_embedding.embedding_fingerprint("rev", base)
    assert fp != page_embedding.embedding_fingerprint("rev", other_dim)
    assert fp != page_embedding.embedding_fingerprint("rev", other_model)
    # Stable across calls.
    assert fp == page_embedding.embedding_fingerprint("rev", base)


# ── role encoding + MRL truncation ───────────────────────────────────────


@pytest.fixture()
def installed_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data_dir = tmp_path / "app-data"
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(data_dir))
    for model_id in local_embedding.MODEL_IDS:
        model_dir = local_embedding.model_dir(model_id)
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "config.json").write_text("{}", encoding="utf-8")
    local_embedding.write_models_marker({model_id: True for model_id in local_embedding.MODEL_IDS})
    fake = _FakeModel()
    monkeypatch.setattr(local_embedding, "_load_sentence_transformer", lambda model_id: fake)
    local_embedding.clear_model_cache()
    yield fake
    local_embedding.clear_model_cache()


def test_nomic_applies_query_and_document_prefixes(installed_model: _FakeModel) -> None:
    query_vec = local_embedding.embed_local(["hello"], "query", "nomic-embed-text", 768)
    doc_vec = local_embedding.embed_local(["hello"], "document", "nomic-embed-text", 768)
    assert installed_model.calls[0]["texts"] == ["search_query: hello"]
    assert installed_model.calls[1]["texts"] == ["search_document: hello"]
    assert len(query_vec) == 1 and len(query_vec[0]) == 768
    # Different prepared input lengths → different fake values (query != document).
    assert query_vec != doc_vec


def test_gemma_uses_prompt_names(installed_model: _FakeModel) -> None:
    local_embedding.embed_local(["hello"], "query", "embeddinggemma-2", 768)
    local_embedding.embed_local(["hello"], "document", "embeddinggemma-2", 768)
    assert installed_model.calls[0]["kwargs"]["prompt_name"] == "SearchQuery"
    assert installed_model.calls[0]["texts"] == ["hello"]
    assert installed_model.calls[1]["kwargs"]["prompt_name"] == "Document"


def test_bge_has_no_prefixes_or_prompts(installed_model: _FakeModel) -> None:
    local_embedding.embed_local(["hello"], "query", "bge-m3", 1024)
    call = installed_model.calls[0]
    assert call["texts"] == ["hello"]
    assert "prompt_name" not in call["kwargs"]


def test_mrl_truncation_renormalises(installed_model: _FakeModel) -> None:
    vectors = local_embedding.embed_local(["abc"], "document", "nomic-embed-text", 256)
    vector = vectors[0]
    assert len(vector) == 256
    norm = math.sqrt(sum(value * value for value in vector))
    assert norm == pytest.approx(1.0, rel=1e-6)


def test_missing_weights_raise_model_not_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "empty"))
    local_embedding.clear_model_cache()
    assert local_embedding.is_model_installed("nomic-embed-text") is False
    with pytest.raises(local_embedding.ModelNotInstalledError):
        local_embedding.embed_local(["hello"], "query", "nomic-embed-text", 768)


def test_get_model_is_single_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Concurrent cold-start callers must not each load their own weights."""
    import threading

    data_dir = tmp_path / "app-data"
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(data_dir))
    model_dir = local_embedding.model_dir("nomic-embed-text")
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    local_embedding.write_models_marker({"nomic-embed-text": True})

    release = threading.Event()
    load_calls = 0
    lock = threading.Lock()

    def slow_load(_model_id: str) -> _FakeModel:
        nonlocal load_calls
        with lock:
            load_calls += 1
        release.wait(timeout=10)
        return _FakeModel()

    monkeypatch.setattr(local_embedding, "_load_sentence_transformer", slow_load)
    local_embedding.clear_model_cache()

    results: list[Any] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(local_embedding.get_model("nomic-embed-text"))
        except BaseException as err:  # noqa: BLE001 - surfaced below
            errors.append(err)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.2)
    assert load_calls == 1  # waiters are parked, not loading in parallel
    release.set()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert load_calls == 1
    assert len(results) == 4
    assert all(model is results[0] for model in results)
    local_embedding.clear_model_cache()


# ── page_embedding local routing ──────────────────────────────────────────


def test_fetch_embedding_batch_routes_local_and_passes_role(
    installed_model: _FakeModel,
) -> None:
    settings = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "nomic-embed-text", "dimension": 256}}
    )
    assert page_embedding.supports_embedding_batch(settings) is True
    vectors = asyncio.run(
        page_embedding.fetch_embedding_batch(["a", "b"], settings, role="query")
    )
    assert len(vectors) == 2 and all(len(vector) == 256 for vector in vectors)
    assert installed_model.calls[-1]["texts"] == ["search_query: a", "search_query: b"]

    single = asyncio.run(
        page_embedding.fetch_embedding_with_retry("q", settings, 0, role="query")
    )
    assert len(single) == 256
    assert installed_model.calls[-1]["texts"] == ["search_query: q"]


def test_v5_attention_mask_compat_patches_missing_helper() -> None:
    """The transformers-v5 shim matches the 4.x mask math for encoder masks."""
    import torch

    class _AutoModel:
        def __init__(self) -> None:
            self.config = type("Config", (), {"is_decoder": False})()
            self.dtype = torch.float32

    class _TransformerModule:
        def __init__(self) -> None:
            self.auto_model = _AutoModel()

    class _StubST:
        _modules = {"0": _TransformerModule()}

    st_model = _StubST()
    local_embedding._attach_v5_attention_mask_compat(st_model)
    model = st_model._modules["0"].auto_model
    assert hasattr(type(model), "get_extended_attention_mask")

    mask_2d = torch.tensor([[1, 1, 0]], dtype=torch.float32)
    extended = model.get_extended_attention_mask(mask_2d, (1, 3))
    assert extended.shape == (1, 1, 1, 3)
    assert (extended[..., 2] == torch.finfo(torch.float32).min).all()
    assert extended[..., :2].sum() == 0

    mask_3d = torch.ones(1, 2, 3, dtype=torch.float32)
    extended3 = model.get_extended_attention_mask(mask_3d, (1, 2, 3))
    assert extended3.shape == (1, 1, 2, 3)
    # all-ones 3D mask → every position attended → 0 everywhere.
    assert (extended3 == 0).all()

    # Idempotent: already-patched classes are not re-wrapped.
    patch = type(model).get_extended_attention_mask
    local_embedding._attach_v5_attention_mask_compat(st_model)
    assert type(model).get_extended_attention_mask is patch


def test_missing_model_dependency_is_wrapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A custom-code ImportError surfaces as LocalEmbeddingDependencyError."""
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    target = local_embedding.model_dir("nomic-embed-text")
    target.mkdir(parents=True)
    (target / "config.json").write_text("{}", encoding="utf-8")
    local_embedding.mark_model_ready("nomic-embed-text", True)
    local_embedding.clear_model_cache()

    class _BrokenModel:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise ImportError(
                "This modeling file requires the following packages that were "
                "not found in your environment: einops. Run `pip install einops`"
            )

    import sentence_transformers

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", _BrokenModel)
    try:
        with pytest.raises(local_embedding.LocalEmbeddingDependencyError) as exc:
            local_embedding.get_model("nomic-embed-text")
    finally:
        local_embedding.clear_model_cache()
    assert "einops" in str(exc.value)


def test_fetch_embedding_local_failure_is_wrapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "empty"))
    local_embedding.clear_model_cache()
    settings = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "nomic-embed-text"}}
    )
    with pytest.raises(page_embedding._EmbeddingOther) as exc:
        asyncio.run(page_embedding.fetch_embedding_with_retry("hi", settings, 0, role="query"))
    assert "not downloaded" in str(exc.value)


# ── download sources + download tasks ─────────────────────────────────────


def test_download_env_is_shared_with_pdf_engines() -> None:
    assert model_sources.download_env("official") == {}
    mirror = model_sources.download_env("cn-mirror")
    assert mirror["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert mirror["HF_HUB_DISABLE_XET"] == "1"
    assert pdf_parse._download_env("cn-mirror") == mirror
    assert pdf_parse._download_env("official") == {}


def test_apply_download_env_restores_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    with model_sources.apply_download_env("cn-mirror"):
        import os

        assert os.environ["HF_ENDPOINT"] == "https://hf-mirror.com"
    import os

    assert "HF_ENDPOINT" not in os.environ


def test_marker_round_trip_and_readiness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    marker = local_embedding.models_marker_path()
    assert marker.name == local_embedding.MODELS_MARKER_FILENAME
    local_embedding.write_models_marker({"bge-m3": True}, marker)
    assert local_embedding.read_models_marker(marker)["bge-m3"] is True
    # Marker without a non-empty directory is not considered installed.
    assert local_embedding.is_model_installed("bge-m3") is False
    target = local_embedding.model_dir("bge-m3")
    target.mkdir(parents=True)
    (target / "model.safetensors").write_bytes(b"x")
    assert local_embedding.is_model_installed("bge-m3") is True
    local_embedding.mark_model_ready("bge-m3", False)
    assert local_embedding.is_model_installed("bge-m3") is False


def test_download_task_marks_model_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    captured: dict[str, Any] = {}

    def fake_snapshot_download(**kwargs: Any) -> str:
        import os

        captured.update(kwargs)
        captured["hf_endpoint"] = os.environ.get("HF_ENDPOINT")
        target = Path(kwargs["local_dir"])
        target.mkdir(parents=True, exist_ok=True)
        (target / "config.json").write_text("{}", encoding="utf-8")
        return str(target)

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

    with pytest.raises(local_embedding.LocalEmbeddingError):
        embedding_models.start_download("unknown-model", "cn-mirror")

    embedding_models.start_download("nomic-embed-text", "cn-mirror")
    deadline = time.time() + 5
    task = embedding_models.get_task("nomic-embed-text")
    while time.time() < deadline and task is not None and task.state in ("pending", "running"):
        time.sleep(0.02)
    assert task is not None
    assert task.state == "done", task.error
    assert task.percent == 100
    assert captured["repo_id"] == "nomic-ai/nomic-embed-text-v1.5"
    assert captured["hf_endpoint"] == "https://hf-mirror.com"
    assert local_embedding.is_model_installed("nomic-embed-text") is True
    status = embedding_models.model_status("nomic-embed-text")
    assert status["modelsReady"] is True
    assert status["spec"]["nativeDim"] == 768
    assert status["spec"]["dimensionOptions"] == [256, 512, 768]
    assert status["spec"]["repoUrl"] == "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5"
    assert status["spec"]["mirrorUrl"] == "https://hf-mirror.com/nomic-ai/nomic-embed-text-v1.5"
    assert Path(captured["local_dir"]).name.startswith(".nomic-embed-text.download-")
    assert not Path(captured["local_dir"]).exists()


def test_cancel_without_task_is_rejected() -> None:
    with pytest.raises(local_embedding.LocalEmbeddingError):
        embedding_models.cancel_download("bge-m3")


def test_cancel_download_cleans_temporary_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    started = threading.Event()
    release = threading.Event()

    def fake_snapshot_download(**kwargs: Any) -> str:
        target = Path(kwargs["local_dir"])
        target.mkdir(parents=True, exist_ok=True)
        (target / "partial.bin").write_bytes(b"partial")
        started.set()
        release.wait(timeout=5)
        return str(target)

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)
    embedding_models.start_download("bge-m3", "official")
    assert started.wait(timeout=5)
    task = embedding_models.get_task("bge-m3")
    assert task is not None
    assert embedding_models.cancel_download("bge-m3")["state"] in ("pending", "running")
    release.set()

    deadline = time.time() + 5
    while time.time() < deadline:
        task = embedding_models.get_task("bge-m3")
        if task is not None and task.state not in ("pending", "running"):
            break
        time.sleep(0.02)
    assert task is not None
    assert task.state == "cancelled"
    assert not local_embedding.model_dir("bge-m3").exists()
    assert not list(local_embedding.models_root_dir().glob(".bge-m3.download-*"))


def test_all_model_status_lists_specs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    payload = embedding_models.all_model_status()
    ids = [model["id"] for model in payload["models"]]
    assert ids == ["nomic-embed-text", "bge-m3", "embeddinggemma-2"]
    assert payload["sources"] == ["official", "cn-mirror"]
    for model in payload["models"]:
        assert model["installed"] is False
        assert "nativeDim" in model["spec"]
        assert model["spec"]["maxChunkTokens"] == 8192
        assert model["spec"]["repoUrl"].startswith("https://huggingface.co/")
        assert model["spec"]["mirrorUrl"].startswith("https://hf-mirror.com/")


# ── HTTP surface ──────────────────────────────────────────────────────────


def _http_client(monkeypatch: pytest.MonkeyPatch, project_path: Path):
    from fastapi.testclient import TestClient
    from llm_wiki_server import config, projects
    from llm_wiki_server.events import EventBus
    from llm_wiki_server.http import create_app

    tmp = project_path.parent / "app-data"
    settings = config.Settings(data_dir=tmp, web_token="tok-1")
    config.invalidate_app_state_cache()
    app = create_app(settings, EventBus())
    project = {"id": "proj-1", "name": "demo", "path": str(project_path), "current": True}
    monkeypatch.setattr(projects, "load_projects", lambda _s: [project])
    return TestClient(app), settings


def _auth(settings) -> dict[str, str]:
    return {"x-llm-wiki-token": settings.web_token}


def test_http_status_endpoint_lists_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.get("/api/v1/embedding/models/status", headers=_auth(settings))
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert [model["id"] for model in body["models"]] == list(local_embedding.MODEL_IDS)
        assert body["sources"] == ["official", "cn-mirror"]


def test_http_progress_rejects_unknown_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        bad = client.get(
            "/api/v1/embedding/models/nope/progress", headers=_auth(settings)
        )
        assert bad.status_code == 404
        ok_resp = client.get(
            "/api/v1/embedding/models/nomic-embed-text/progress", headers=_auth(settings)
        )
        assert ok_resp.status_code == 200
        task = ok_resp.json()["task"]
        assert task is None or task["state"] in ("done", "failed", "cancelled")


def test_http_download_unknown_model_is_400(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.post(
            "/api/v1/embedding/models/nope/download",
            json={"source": "cn-mirror"},
            headers=_auth(settings),
        )
        assert response.status_code == 400


def test_http_embedding_fetch_routes_local(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_embed_local(texts, role="document", model_id=local_embedding.DEFAULT_MODEL_ID, dimension=None):
        calls.append(((tuple(texts), role, model_id, dimension), {}))
        dim = local_embedding.normalize_dimension(model_id, dimension)
        return [[0.5] * dim for _ in texts]

    monkeypatch.setattr(local_embedding, "embed_local", fake_embed_local)
    client, settings = _http_client(monkeypatch, tmp_path)
    cfg = {
        "mode": "local",
        "enabled": True,
        "local": {"model": "nomic-embed-text", "dimension": 256, "modelSource": "cn-mirror"},
    }
    with client:
        single = client.post(
            "/api/v1/embedding/fetch",
            json={"text": "hello", "role": "query", "cfg": cfg},
            headers=_auth(settings),
        )
        assert single.status_code == 200, single.text
        assert len(single.json()["embedding"]) == 256
        assert calls[-1][0] == (("hello",), "query", "nomic-embed-text", 256)

        batch = client.post(
            "/api/v1/embedding/fetch",
            json={"texts": ["a", "b"], "cfg": cfg},
            headers=_auth(settings),
        )
        assert batch.status_code == 200, batch.text
        assert len(batch.json()["embeddings"]) == 2
        assert calls[-1][0][1] == "document"

        missing = client.post(
            "/api/v1/embedding/fetch",
            json={"cfg": cfg},
            headers=_auth(settings),
        )
        assert missing.status_code == 400


def test_http_embedding_fetch_requires_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        response = client.post(
            "/api/v1/embedding/fetch",
            json={"text": "hello"},
            headers=_auth(settings),
        )
        assert response.status_code == 400


def test_http_vector_clear_and_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, settings = _http_client(monkeypatch, tmp_path)
    with client:
        count = client.get("/api/v1/projects/proj-1/vector/count", headers=_auth(settings))
        assert count.status_code == 200
        assert count.json()["count"] == 0
        cleared = client.post(
            "/api/v1/projects/proj-1/vector/clear", json={}, headers=_auth(settings)
        )
        assert cleared.status_code == 200
        legacy = client.get(
            "/api/v1/projects/proj-1/vector/legacy-count", headers=_auth(settings)
        )
        assert legacy.status_code == 200
        dropped = client.post(
            "/api/v1/projects/proj-1/vector/drop-legacy", json={}, headers=_auth(settings)
        )
        assert dropped.status_code == 200


def test_http_vector_index_stale_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No embeddingConfig → stale False; fingerprint mismatch → stale True."""
    from llm_wiki_server import config as server_config
    from llm_wiki_server.storage import lance

    monkeypatch.setenv("LLM_WIKI_DATA_DIR", str(tmp_path / "data"))
    client, settings = _http_client(monkeypatch, tmp_path)
    url = "/api/v1/projects/proj-1/vector/index-stale"
    with client:
        # Fresh app-state (no embeddingConfig) → not stale.
        fresh = client.get(url, headers=_auth(settings))
        assert fresh.status_code == 200
        assert fresh.json()["stale"] is False

    # Store a local config in app-state, and a mismatching marker on disk.
    state_path = settings.app_state_path()
    assert state_path is not None
    state_path.write_text(
        json.dumps(
            {
                "embeddingConfig": {
                    "mode": "local",
                    "enabled": True,
                    "local": {"model": "nomic-embed-text", "dimension": 256},
                }
            }
        ),
        encoding="utf-8",
    )
    server_config.invalidate_app_state_cache()
    marker_settings = page_embedding.coerce_embedding_config(
        {"mode": "local", "enabled": True, "local": {"model": "bge-m3", "dimension": 1024}}
    )
    lance.save_config_fingerprint(
        str(tmp_path), page_embedding.embedding_config_fingerprint(marker_settings)
    )

    with client:
        class _FakeDb:
            def open_table(self, _name: str) -> object:
                return object()

        monkeypatch.setattr(page_embedding.lance, "connect", lambda _p: _FakeDb())
        monkeypatch.setattr(
            page_embedding.lance,
            "list_tables",
            lambda _db: [page_embedding.lance.TABLE_V2],
        )
        monkeypatch.setattr(
            page_embedding.lance, "table_row_count", lambda _t, _p=None: 5
        )
        stale = client.get(url, headers=_auth(settings))
        assert stale.status_code == 200
        assert stale.json()["stale"] is True
