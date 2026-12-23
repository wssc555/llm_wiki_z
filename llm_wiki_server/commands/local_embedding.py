"""In-process local embedding models (sentence-transformers).

The three supported local models all run inside ``llm_wiki_server`` — no
external daemon (Ollama / llama.cpp) is required. The registry below is the
single source of truth for model specs and for the asymmetric query/document
encoding each model expects:

* ``nomic-embed-text`` — ``search_query: `` / ``search_document: `` prefixes
* ``bge-m3`` — no forced prefixes (default encode for both sides)
* ``embeddinggemma-2`` — sentence-transformers ``prompt_name`` presets
  (``SearchQuery`` / ``Document``)

Weights are downloaded by :mod:`llm_wiki_server.commands.embedding_models` into
``<app-data>/embedding-models/<model_id>``; the model is loaded straight from
that directory. ``sentence_transformers`` is imported lazily so installations
without the optional dependency can still boot (the UI reports a clear error).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

Role = Literal["query", "document"]

DEFAULT_MODEL_ID = "nomic-embed-text"
MODELS_MARKER_FILENAME = "embedding-models.json"
MODELS_DIR_NAME = "embedding-models"


class LocalEmbeddingError(RuntimeError):
    """Local model failure. The message is shown to the user verbatim."""


class ModelNotInstalledError(LocalEmbeddingError):
    """The model weights have not been downloaded yet."""


class LocalEmbeddingDependencyError(LocalEmbeddingError):
    """``sentence-transformers`` / ``transformers`` is not installed."""


@dataclass(frozen=True)
class LocalEmbeddingModel:
    id: str
    label: str
    repo_id: str
    native_dim: int
    mrl_dims: tuple[int, ...]
    max_chunk_tokens: int
    query_prefix: str | None
    document_prefix: str | None
    prompt_names: dict[str, str]
    approx_size_mb: int
    license: str
    description: str = ""

    @property
    def dimension_options(self) -> tuple[int, ...]:
        if not self.mrl_dims:
            return (self.native_dim,)
        return tuple(sorted(set(self.mrl_dims) | {self.native_dim}))


MODEL_REGISTRY: dict[str, LocalEmbeddingModel] = {
    "nomic-embed-text": LocalEmbeddingModel(
        id="nomic-embed-text",
        label="nomic-embed-text",
        repo_id="nomic-ai/nomic-embed-text-v1.5",
        native_dim=768,
        mrl_dims=(256, 512, 768),
        max_chunk_tokens=8192,
        query_prefix="search_query: ",
        document_prefix="search_document: ",
        prompt_names={},
        approx_size_mb=500,
        license="Apache-2.0",
        description="Fast general-purpose English/multilingual embedding model (recommended).",
    ),
    "bge-m3": LocalEmbeddingModel(
        id="bge-m3",
        label="bge-m3",
        repo_id="BAAI/bge-m3",
        native_dim=1024,
        mrl_dims=(),
        max_chunk_tokens=8192,
        query_prefix=None,
        document_prefix=None,
        prompt_names={},
        approx_size_mb=2100,
        license="MIT",
        description="Strong multilingual (incl. Chinese) retrieval model, fixed 1024 dims.",
    ),
    "embeddinggemma-2": LocalEmbeddingModel(
        id="embeddinggemma-2",
        label="EmbeddingGemma 2",
        repo_id="google/embeddinggemma-2",
        native_dim=768,
        mrl_dims=(128, 256, 512, 768),
        max_chunk_tokens=8192,
        query_prefix=None,
        document_prefix=None,
        prompt_names={"query": "SearchQuery", "document": "Document"},
        approx_size_mb=1500,
        license="Apache-2.0",
        description="Google EmbeddingGemma 2 (Gemma 4 based, 740M params, MRL 128-768).",
    ),
}

MODEL_IDS: tuple[str, ...] = tuple(MODEL_REGISTRY.keys())


def get_model_spec(model_id: str) -> LocalEmbeddingModel:
    spec = MODEL_REGISTRY.get(model_id)
    if spec is None:
        raise LocalEmbeddingError(f"Unknown local embedding model: {model_id}")
    return spec


def model_spec_dict(spec: LocalEmbeddingModel) -> dict[str, Any]:
    return {
        "id": spec.id,
        "label": spec.label,
        "repoId": spec.repo_id,
        "repoUrl": f"https://huggingface.co/{spec.repo_id}",
        "mirrorUrl": f"https://hf-mirror.com/{spec.repo_id}",
        "nativeDim": spec.native_dim,
        "mrlDims": list(spec.mrl_dims),
        "dimensionOptions": list(spec.dimension_options),
        "maxChunkTokens": spec.max_chunk_tokens,
        "approxSizeMb": spec.approx_size_mb,
        "license": spec.license,
        "description": spec.description,
    }


def normalize_dimension(model_id: str, dimension: Any) -> int:
    """Clamp a requested dimension onto what the model actually supports."""
    spec = get_model_spec(model_id)
    if dimension is None:
        return spec.native_dim
    try:
        value = int(dimension)
    except (TypeError, ValueError):
        return spec.native_dim
    if value <= 0 or value > spec.native_dim:
        return spec.native_dim
    if not spec.mrl_dims:
        # Non-MRL models (bge-m3) cannot be truncated meaningfully.
        return spec.native_dim
    if value in spec.mrl_dims or value == spec.native_dim:
        return value
    # Pick the nearest supported MRL dimension.
    return min(spec.dimension_options, key=lambda candidate: abs(candidate - value))


# ── paths + readiness marker ─────────────────────────────────────────────


def _app_data_dir() -> Path | None:
    from .. import config

    return config.default_app_data_dir()


def models_marker_path() -> Path:
    override = os.environ.get("LLM_WIKI_DATA_DIR")
    base = Path(override) if override else None
    if base is None:
        base = _app_data_dir()
    if base is None:
        base = Path.home() / ".llm-wiki"
    return base / MODELS_MARKER_FILENAME


def models_root_dir() -> Path:
    return models_marker_path().parent / MODELS_DIR_NAME


def model_dir(model_id: str) -> Path:
    get_model_spec(model_id)
    return models_root_dir() / model_id


def read_models_marker(path: Path | None = None) -> dict[str, Any]:
    target = path or models_marker_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def write_models_marker(data: dict[str, Any], path: Path | None = None) -> None:
    target = path or models_marker_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as err:
        logger.warning("[embedding-models] could not write the marker file: %s", err)


def mark_model_ready(model_id: str, ready: bool = True) -> None:
    path = models_marker_path()
    marker = read_models_marker(path)
    if ready:
        marker[model_id] = True
    else:
        marker.pop(model_id, None)
    write_models_marker(marker, path)


def is_model_installed(model_id: str) -> bool:
    """Marker file + non-empty model directory double check.

    Callers that need publication atomicity take ``MODEL_FILES_LOCK``
    themselves; status polling must stay lock-free so it never waits on a
    multi-gigabyte cold load.
    """
    if model_id not in MODEL_REGISTRY:
        return False
    if not read_models_marker().get(model_id):
        return False
    directory = model_dir(model_id)
    try:
        if not directory.is_dir():
            return False
        return any(directory.iterdir())
    except OSError:
        return False


# ── model cache + inference ──────────────────────────────────────────────

_MODELS: dict[str, Any] = {}
#: Serialises model-directory publication with readiness checks and cold loads.
MODEL_FILES_LOCK = threading.RLock()
#: Guards ``_MODELS`` and ``_LOADING``.
_MODEL_LOCK = threading.Lock()
#: One event per in-flight load: concurrent cold-start callers wait for the
#: first load instead of each loading their own copy of the weights
#: (design §5.2 "模型加载单飞"; a duplicated GB-scale load can OOM).
_LOADING: dict[str, threading.Event] = {}
#: Upper bound for waiting on someone else's load; on expiry the loop simply
#: re-checks the cache and either returns, keeps waiting, or takes over.
_LOAD_WAIT_TIMEOUT_SECONDS = 600.0
#: Serialises encode calls so two concurrent ingests never run two CPU-heavy
#: forward passes at once (the model instance itself is not safely re-entrant
#: across threads on every backend).
_ENCODE_LOCK = threading.Lock()


def _attach_v5_attention_mask_compat(st_model: Any) -> None:
    """Re-add ``get_extended_attention_mask`` removed in transformers v5.

    nomic-embed-text-v1.5 routes through remote modelling code
    (``nomic-ai/nomic-bert-2048``) that still calls this legacy
    ``PreTrainedModel`` helper; transformers v5 dropped it. Attach the
    transformers 4.x implementation (same math) to any loaded module's
    auto-model class that lacks it. Native transformers-v5 models keep
    their own implementations, so this is a no-op for them.
    """
    for module in getattr(st_model, "_modules", {}).values():
        auto_model = getattr(module, "auto_model", None)
        if auto_model is None or hasattr(type(auto_model), "get_extended_attention_mask"):
            continue
        if getattr(getattr(auto_model, "config", None), "is_decoder", False):
            continue  # encoder-only models here; decoder masks never apply

        def _get_extended_attention_mask(
            self: Any,
            attention_mask: Any,
            input_shape: Any,
            device: Any = None,
            dtype: Any = None,
        ) -> Any:
            import torch

            if dtype is None:
                dtype = self.dtype
            if attention_mask.dim() == 3:
                extended = attention_mask[:, None, :, :]
            elif attention_mask.dim() == 2:
                extended = attention_mask[:, None, None, :]
            else:
                raise ValueError(
                    f"Wrong shape for attention_mask: {tuple(attention_mask.shape)}"
                )
            extended = extended.to(dtype=dtype)
            return (1.0 - extended) * torch.finfo(dtype).min

        type(auto_model).get_extended_attention_mask = _get_extended_attention_mask


def _load_sentence_transformer(model_id: str) -> Any:
    # Only the install check is serialised with model publication; the
    # multi-gigabyte weight load must not hold MODEL_FILES_LOCK or status
    # polling would block for the whole cold start. Per-model single-flight
    # in get_model() prevents duplicate loads. Residual race: the directory
    # could be swapped after the check but before SentenceTransformer reads
    # it; publication takes the lock, and the window is tiny. Accepted.
    with MODEL_FILES_LOCK:
        get_model_spec(model_id)
        directory = model_dir(model_id)
        installed = is_model_installed(model_id)
    if not installed:
        raise ModelNotInstalledError(
            f"Local embedding model '{model_id}' is not downloaded yet. "
            "Open Settings -> Embedding and download the model first."
        )
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as err:  # pragma: no cover - optional dependency
        raise LocalEmbeddingDependencyError(
            "sentence-transformers is not installed. Run `uv sync` to install the "
            "local embedding dependencies."
        ) from err
    kwargs: dict[str, Any] = {}
    if model_id == "nomic-embed-text":
        # nomic-embed-text-v1.5 ships custom modelling code.
        kwargs["trust_remote_code"] = True
    try:
        model = SentenceTransformer(str(directory), **kwargs)
    except ImportError as err:
        # Custom modelling code inside the model repo imports its own
        # dependencies at load time (e.g. nomic's einops). Wrap it with
        # the project's install hint; the raw message names `pip`, not uv.
        raise LocalEmbeddingDependencyError(
            f"Failed to load local embedding model '{model_id}': {err} "
            "Install the missing package (with the same Python the server "
            "runs on) — e.g. `uv sync` for a uv checkout."
        ) from err
    _attach_v5_attention_mask_compat(model)
    return model


def get_model(model_id: str) -> Any:
    """Process-wide singleton per model id; single-flight loading.

    The first cold-start caller loads the weights while concurrent callers
    wait on a per-model event, so the same model can never be loaded twice
    at once. A failed load releases the event and one waiter retries.
    """
    get_model_spec(model_id)
    while True:
        with _MODEL_LOCK:
            existing = _MODELS.get(model_id)
            if existing is not None:
                return existing
            event = _LOADING.get(model_id)
            owner = event is None
            if event is None:
                event = threading.Event()
                _LOADING[model_id] = event
        if not owner:
            # Someone else is loading this model; wait, then re-check.
            event.wait(timeout=_LOAD_WAIT_TIMEOUT_SECONDS)
            continue
        try:
            model = _load_sentence_transformer(model_id)
            with _MODEL_LOCK:
                _MODELS[model_id] = model
                # Keep at most one model resident: the weights are large and
                # switching models is rare.
                for other_id in list(_MODELS.keys()):
                    if other_id != model_id:
                        _MODELS.pop(other_id, None)
                _LOADING.pop(model_id, None)
        except BaseException:
            with _MODEL_LOCK:
                _LOADING.pop(model_id, None)
            raise
        finally:
            event.set()
        return model


def clear_model_cache() -> None:
    with _MODEL_LOCK:
        _MODELS.clear()
        waiting = list(_LOADING.values())
        _LOADING.clear()
    for event in waiting:
        event.set()


def _prepare_inputs(spec: LocalEmbeddingModel, texts: list[str], role: str) -> tuple[list[str], str | None]:
    normalized_role: Role = "query" if role == "query" else "document"
    prompt_name = spec.prompt_names.get(normalized_role)
    if prompt_name:
        return texts, prompt_name
    prefix = spec.query_prefix if normalized_role == "query" else spec.document_prefix
    if prefix:
        return [f"{prefix}{text}" for text in texts], None
    return texts, None


def _truncate_and_normalize(vector: list[float], dimension: int) -> list[float]:
    truncated = vector[:dimension] if dimension < len(vector) else list(vector)
    norm = sum(value * value for value in truncated) ** 0.5
    if norm <= 0:
        return truncated
    return [value / norm for value in truncated]


def _model_supports_prompt(model: Any, prompt_name: str) -> bool:
    """Best-effort precheck against the model's stored prompt presets.

    Real sentence-transformers models expose a ``prompts`` dict; when the
    preset is absent we skip ``prompt_name`` upfront instead of paying for a
    doomed encode. Models without a ``prompts`` attribute (unknown internals,
    test doubles) are assumed to support it — sentence-transformers itself
    decides.
    """
    prompts = getattr(model, "prompts", None)
    if not isinstance(prompts, dict):
        return True
    return prompt_name in prompts


def embed_local(
    texts: list[str],
    role: str = "document",
    model_id: str = DEFAULT_MODEL_ID,
    dimension: Any = None,
) -> list[list[float]]:
    """Encode ``texts`` in-process for ``role`` and return L2-normalised vectors.

    CPU-bound: callers on the event loop must wrap this in
    ``asyncio.to_thread(...)``. Truncating MRL models below their native
    dimension re-normalises the shortened vector as the model cards require.
    """
    if not texts:
        return []
    spec = get_model_spec(model_id)
    dim = normalize_dimension(model_id, dimension)
    model = get_model(model_id)
    prepared, prompt_name = _prepare_inputs(spec, list(texts), role)

    encode_kwargs: dict[str, Any] = {
        "normalize_embeddings": True,
        "convert_to_numpy": True,
        "show_progress_bar": False,
    }
    if prompt_name:
        if not _model_supports_prompt(model, prompt_name):
            prompt_name = None
        else:
            encode_kwargs["prompt_name"] = prompt_name
    with _ENCODE_LOCK:
        try:
            encoded = model.encode(prepared, **encode_kwargs)
        except (ValueError, TypeError) as err:
            # Stored prompts / prompt_name may be unavailable in some
            # sentence-transformers versions — fall back to plain encoding.
            logger.debug(
                "[local-embedding] prompt_name %r rejected (%s); falling back to plain encode",
                prompt_name,
                err,
            )
            encode_kwargs.pop("prompt_name", None)
            encoded = model.encode(prepared, **encode_kwargs)
    vectors = encoded.tolist() if hasattr(encoded, "tolist") else list(encoded)
    if vectors and isinstance(vectors[0], (int, float)):
        vectors = [vectors]
    return [
        _truncate_and_normalize([float(value) for value in vector], dim)
        for vector in vectors
    ]


__all__ = [
    "DEFAULT_MODEL_ID",
    "LocalEmbeddingDependencyError",
    "LocalEmbeddingError",
    "LocalEmbeddingModel",
    "MODEL_IDS",
    "MODEL_REGISTRY",
    "ModelNotInstalledError",
    "clear_model_cache",
    "embed_local",
    "get_model",
    "get_model_spec",
    "is_model_installed",
    "mark_model_ready",
    "model_dir",
    "model_spec_dict",
    "models_marker_path",
    "models_root_dir",
    "normalize_dimension",
]
