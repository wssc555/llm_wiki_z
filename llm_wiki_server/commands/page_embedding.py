"""Per-page chunk embedding — Python mirror of ``commands/page_embedding.rs``.

A page is resolved inside ``{project}/wiki``, split by the same Markdown chunker
that produced the vectors already in the Lance table, embedded through the same
provider protocol, and written with a whole-page atomic replacement. Nothing
here re-implements Lance: the write goes through
:func:`llm_wiki_server.storage.lance.upsert_chunks` and the fingerprint sidecars
through ``lance.load_revision`` / ``save_revision`` / ``invalidate_page_revision``.

Aligned with Rust (line-for-line behavior):

* constants ``DEFAULT_CHUNK_CHARS`` / ``DEFAULT_OVERLAP_CHARS`` /
  ``MIN_CHUNK_CHARS`` / ``MAX_CHUNK_CHARS`` / ``MAX_PAGE_BYTES`` /
  ``MAX_PAGE_CHUNKS`` / ``EMBEDDING_BATCH_SIZE`` /
  ``PROVIDER_PHASE_TIMEOUT_SECONDS`` (= Rust ``PROVIDER_PHASE_TIMEOUT``) /
  ``EMBEDDING_REQUEST_TIMEOUT_SECONDS`` (= ``SEARCH_EMBEDDING_TIMEOUT_SECS``) /
  ``EMBEDDING_MAX_RETRIES``;
* ``chunk_markdown`` → ``split_preserving_atomic_blocks`` →
  ``split_with_overlap``: heading stack + breadcrumb strings, CRLF
  normalization, frontmatter stripping, fenced blocks and ``|`` tables kept
  atomic, oversized atomics re-split at ``MAX_CHUNK_CHARS`` with
  ``DEFAULT_OVERLAP_CHARS``, whitespace/CJK-punctuation break points;
* ``leading_frontmatter`` / ``strip_frontmatter`` / ``find_frontmatter_close``
  (standalone ``---`` fence only) and ``extract_title`` (frontmatter ``title:``
  first, then first ``# `` ATX heading, then fallback);
* ``vector_page_id`` (``wiki/`` prefix, ``.md`` suffix, directory included,
  leading/trailing ``/`` trimmed) and the aggregate-page guard for
  ``index`` / ``log`` / ``overview``;
* ``embedding_fingerprint``: compact JSON, sorted keys (this tree's
  ``serde_json`` has no ``preserve_order``, so its map is a ``BTreeMap``),
  UTF-8, then ``sha256:`` hex over the serialized bytes. API key is *not* part
  of the signature, so key rotation does not force a re-index;
* revision = ``sha256:`` + hex of the raw page bytes; ``force=False`` skips when
  the stored fingerprint sidecar matches and the page still has chunks;
* chunk-count and page-size guards, "no indexable content", provider-phase
  ``asyncio.wait_for`` of 300 s mapped to ``Timeout``;
* request shape: OpenAI-compatible batch is ``{"model", "input": [...]}`` with
  64 inputs max, single input is ``{"model", "input": "<text>"}``; Gemini native
  (``:embedContent``) and Doubao vision endpoints keep their own bodies; batch
  is unsupported for those, exactly like ``supports_embedding_batch``;
* 8 s per-request client timeout, retry budget of 3 with the oversize auto-
  halving loop (byte-length 64 guard, char-boundary halving), 413 /
  "too long" / "max_tokens" / ... detection, first-200-chars error previews;
* extra headers: token-character name check plus the reserved blocklist
  (``authorization``, ``content-type``, ``host``, ``content-length``,
  ``origin``, ``x-goog-api-key``); ``Origin: http://localhost`` added for
  loopback/private-IPv4 ``http(s)`` endpoints;
* error kinds ``InvalidRequest`` / ``NotFound`` / ``Provider`` / ``Storage`` /
  ``Timeout`` with ``.kind`` / ``.message`` and the same English messages;
* legacy cleanup: bare-stem id only for nested pages, and only when exactly one
  ``*.md`` in ``wiki/`` owns that stem (walk without following links);
* result payload keys ``path`` / ``pageId`` / ``revision`` / ``chunks`` /
  ``vectorsWritten`` / ``status`` (``indexed`` | ``unchanged``).

Not aligned (known deltas, deliberate or unavoidable):

1. Error text: prefixes and the fixed sentences match verbatim, but the trailing
   cause comes from Python — ``OSError`` for filesystem failures and
   ``json.JSONDecodeError`` for provider payloads instead of ``std::io::Error``
   / ``serde_json``.
2. Path resolution uses ``os.path.realpath``; Rust ``fs::canonicalize`` on
   Windows yields ``\\\\?\\`` verbatim paths. The stripped, slash-normalized
   relative path is equivalent, but UNC/case normalization can differ. An
   explicit ``os.path.exists`` check reproduces ``canonicalize``'s NotFound
   ordering (``realpath`` alone never fails).
3. ``vector_page_id`` measures the ``.md`` suffix guard in characters; Rust
   slices bytes (and can split a multi-byte name at that offset).
4. Whitespace tests use ``str.isspace`` / ``str.strip`` instead of Rust
   ``char::is_whitespace`` / ``str::trim`` (a handful of control code points
   such as U+001C–U+001F differ).
5. Config coercion is permissive (dict *or* object, camelCase *or* snake_case,
   numeric strings, missing keys → defaults). Rust ``serde`` rejects those
   shapes at deserialization with a different error.
6. HTTP transport: ``httpx`` per-phase timeout (connect/read/write/pool 8 s each)
   vs ``reqwest .timeout`` whole-request deadline; proxy resolution via
   ``HTTP(S)_PROXY`` env vars (``trust_env=True``, disabled for loopback/private
   hosts) instead of the app's system proxy helper; status text is rendered as
   ``"<code> <reason>"`` from :class:`http.HTTPStatus`, unknown codes just print
   the number.
7. URL reserialization for Volcengine/Gemini endpoint shaping goes through
   ``urllib.parse`` and may reorder/re-encode a query string slightly
   differently from ``reqwest::Url``.
8. Embedding values stay ``float`` (float64) until Arrow casts to float32 in
   ``lance.chunks_to_arrow``; Rust casts each value with ``as f32`` at parse
   time. NaN/∞ are rejected in both, so stored values agree.
9. Concurrency: Rust holds a per-project ``RwLock`` around the v2 writes and the
   revision sidecar. Here ``upsert_chunks`` is atomic per page but there is no
   cross-coroutine lock, and the sidecar write happens after the table commit
   (a crash in between re-indexes on the next run rather than corrupting data).
10. ``vector_page_revision_match`` is composed from public ``lance`` primitives
    (``connect`` / ``list_tables`` / ``open_table`` / ``table_row_count`` +
    ``page_id_filter``); storage errors surface lancedb text, not Rust's
    ``"Count page chunks error: ..."`` wrapper.
11. Logging replaces ``eprintln!("[Embedding] ...")``; no tracing spans.
12. Not ported because Rust does not do it either: the TypeScript client's
    per-input fallback when a batch request fails, and its in-memory de-dup of
    legacy-cleanup attempts.
"""

from __future__ import annotations

import asyncio
import enum
import errno
import hashlib
import json
import logging
import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from llm_wiki_server.storage import lance
from llm_wiki_server.usage import (
    UsageEvent,
    begin_inflight_request,
    end_inflight_request,
    record_event,
)

_LOG = logging.getLogger(__name__)

# ── constants mirrored from page_embedding.rs / search.rs ─────────────────

DEFAULT_CHUNK_CHARS = 1_000
DEFAULT_OVERLAP_CHARS = 200
MIN_CHUNK_CHARS = 64
MAX_CHUNK_CHARS = 32_000
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_PAGE_CHUNKS = 512
EMBEDDING_BATCH_SIZE = 64
PROVIDER_PHASE_TIMEOUT_SECONDS = 300
EMBEDDING_REQUEST_TIMEOUT_SECONDS = 8
EMBEDDING_MAX_RETRIES = 3

_AGGREGATE_PAGE_STEMS = frozenset({"index", "log", "overview"})
_FENCE_MARKERS = frozenset({"`", "~"})
_SENTENCE_BREAKS = frozenset("。！？.!?;；")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

#: Characters allowed in a user-supplied header name (RFC 7230 token subset).
_HEADER_TOKEN_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)
_RESERVED_HEADER_NAMES = frozenset(
    {"authorization", "content-type", "host", "content-length", "origin", "x-goog-api-key"}
)


# ── errors ───────────────────────────────────────────────────────────────


class PageEmbeddingErrorKind(enum.Enum):
    """Mirror of ``PageEmbeddingErrorKind`` (value = Rust variant name)."""

    INVALID_REQUEST = "InvalidRequest"
    NOT_FOUND = "NotFound"
    PROVIDER = "Provider"
    STORAGE = "Storage"
    TIMEOUT = "Timeout"


#: Status codes the HTTP layer should use for each kind.
HTTP_STATUS_BY_KIND: dict[PageEmbeddingErrorKind, int] = {
    PageEmbeddingErrorKind.INVALID_REQUEST: 400,
    PageEmbeddingErrorKind.NOT_FOUND: 404,
    PageEmbeddingErrorKind.PROVIDER: 502,
    PageEmbeddingErrorKind.STORAGE: 500,
    PageEmbeddingErrorKind.TIMEOUT: 504,
}


class PageEmbeddingError(Exception):
    """Mirror of ``PageEmbeddingError { kind, message }``."""

    def __init__(self, kind: PageEmbeddingErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class _EmbeddingOther(Exception):
    """Internal ``EmbeddingFetchError::Other`` (message is already user-facing)."""


class _EmbeddingOversize(Exception):
    """Internal ``EmbeddingFetchError::Oversize`` (input rejected as too long)."""


# ── config view (dict or object, camelCase or snake_case) ────────────────


@dataclass(frozen=True)
class EmbeddingSettings:
    """Normalized view of ``SearchEmbeddingConfig``.

    ``mode`` is ``"cloud"`` (default, backward compatible) or ``"local"``.
    For the local branch ``coerce_embedding_config`` maps the nested
    ``local`` object onto the existing fields: ``model = local.model``,
    ``output_dimensionality = local.dimension`` and
    ``endpoint = "local://<model_id>"`` so the fingerprint keeps working.
    """

    enabled: bool
    endpoint: str
    api_key: str
    model: str
    output_dimensionality: float | None
    extra_headers: dict[str, str] | None
    max_chunk_chars: int | None
    overlap_chunk_chars: int | None
    mode: str = "cloud"
    local_model: str = ""
    local_dimension: int | None = None

    @property
    def is_local(self) -> bool:
        return self.mode == "local"


def _cfg_get(config: Any, camel: str, snake: str, default: Any = None) -> Any:
    if isinstance(config, Mapping):
        for key in (camel, snake):
            if key in config:
                return config[key]
        return default
    for attr in (camel, snake):
        if hasattr(config, attr):
            return getattr(config, attr)
    return default


def coerce_embedding_config(config: Any) -> EmbeddingSettings:
    """Accept a dict or any object exposing the same fields in either casing."""
    raw_headers = _cfg_get(config, "extraHeaders", "extra_headers")
    extra_headers: dict[str, str] | None = None
    if raw_headers is not None:
        extra_headers = {str(name): str(value) for name, value in dict(raw_headers).items()}

    raw_mode = _cfg_get(config, "mode", "mode", None)
    mode = "local" if isinstance(raw_mode, str) and raw_mode.strip().lower() == "local" else "cloud"

    raw_dim = _cfg_get(config, "outputDimensionality", "output_dimensionality")
    raw_max = _cfg_get(config, "maxChunkChars", "max_chunk_chars")
    raw_overlap = _cfg_get(config, "overlapChunkChars", "overlap_chunk_chars")
    enabled = bool(_cfg_get(config, "enabled", "enabled", False))
    endpoint = str(_cfg_get(config, "endpoint", "endpoint", "") or "")
    api_key = str(_cfg_get(config, "apiKey", "api_key", "") or "")
    model = str(_cfg_get(config, "model", "model", "") or "")

    local_model = ""
    local_dimension: int | None = None
    if mode == "local":
        from . import local_embedding

        raw_local = _cfg_get(config, "local", "local", None)
        raw_local_model = _cfg_get(raw_local, "model", "model", "") if raw_local else ""
        raw_local_model = raw_local_model or _cfg_get(config, "localModel", "local_model", "")
        local_model = str(raw_local_model or "").strip() or local_embedding.DEFAULT_MODEL_ID
        if local_model not in local_embedding.MODEL_REGISTRY:
            local_model = local_embedding.DEFAULT_MODEL_ID
        raw_local_dim = (
            _cfg_get(raw_local, "dimension", "dimension", None) if raw_local else None
        )
        if raw_local_dim is None:
            raw_local_dim = _cfg_get(config, "localDimension", "local_dimension")
        local_dimension = local_embedding.normalize_dimension(local_model, raw_local_dim)
        # Map the local fields onto the shared settings surface (design §6.2).
        model = local_model
        endpoint = f"local://{local_model}"
        api_key = ""
        extra_headers = None
        raw_dim = local_dimension

    return EmbeddingSettings(
        enabled=enabled,
        endpoint=endpoint,
        api_key=api_key,
        model=model,
        output_dimensionality=None if raw_dim is None else float(raw_dim),
        extra_headers=extra_headers,
        max_chunk_chars=None if raw_max is None else int(raw_max),
        overlap_chunk_chars=None if raw_overlap is None else int(raw_overlap),
        mode=mode,
        local_model=local_model,
        local_dimension=local_dimension,
    )


# ── public entry point ───────────────────────────────────────────────────


async def embed_wiki_page(
    project_path: str,
    rel_path: str,
    config: Any,
    force: bool = False,
) -> dict[str, Any]:
    """Chunk, embed and store one wiki page; returns the camelCase result dict."""
    settings = coerce_embedding_config(config)
    if not settings.enabled or not settings.model.strip():
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            "Embedding is not enabled or no embedding model is configured",
        )

    page_path, normalized_path = resolve_wiki_markdown_path(project_path, rel_path)

    try:
        size = page_path.stat().st_size
    except OSError as err:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.NOT_FOUND, f"Failed to inspect wiki page: {err}"
        ) from err
    if size > MAX_PAGE_BYTES:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            f"Wiki page exceeds the {MAX_PAGE_BYTES // 1024 // 1024} MiB indexing limit",
        )
    content = _read_page_text(page_path)

    page_id = vector_page_id(normalized_path)
    if page_id is None:
        raise PageEmbeddingError(PageEmbeddingErrorKind.INVALID_REQUEST, "Invalid wiki page name")
    try:
        lance.validate_page_id(page_id)
    except ValueError as err:
        raise PageEmbeddingError(PageEmbeddingErrorKind.INVALID_REQUEST, str(err)) from err
    page_stem = page_id.rsplit("/", 1)[-1]
    if page_stem.lower() in _AGGREGATE_PAGE_STEMS:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            "Aggregate wiki pages index.md, log.md, and overview.md are maintained by the app "
            "and are not vector-indexed",
        )

    revision = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
    fingerprint = embedding_fingerprint(revision, settings)

    if not force:
        try:
            existing_chunks = await asyncio.to_thread(
                _page_revision_match, project_path, page_id, fingerprint
            )
        except Exception as err:
            raise PageEmbeddingError(PageEmbeddingErrorKind.STORAGE, str(err)) from err
        if existing_chunks is not None:
            return _result(
                path=normalized_path,
                page_id=page_id,
                revision=revision,
                chunks=existing_chunks,
                vectors_written=0,
                status="unchanged",
            )

    title = extract_title(content, page_id)
    chunk_chars = settings.max_chunk_chars
    chunk_chars = DEFAULT_CHUNK_CHARS if chunk_chars is None else chunk_chars
    chunk_chars = max(MIN_CHUNK_CHARS, min(chunk_chars, MAX_CHUNK_CHARS))
    overlap_source = (
        DEFAULT_OVERLAP_CHARS
        if settings.overlap_chunk_chars is None
        else settings.overlap_chunk_chars
    )
    overlap_chars = min(overlap_source, chunk_chars // 2)
    chunks = chunk_markdown(content, chunk_chars, overlap_chars)
    if not chunks:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST, "Wiki page has no indexable content"
        )
    if len(chunks) > MAX_PAGE_CHUNKS:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            f"Wiki page produces {len(chunks)} chunks, exceeding the {MAX_PAGE_CHUNKS} chunk "
            "limit; increase maxChunkChars or split the page",
        )

    # Only provider work is cancellable. Once storage replacement starts, let it
    # complete so a timeout cannot remove the previous page index midway.
    try:
        rows = await asyncio.wait_for(
            prepare_embedding_rows(title, chunks, settings),
            PROVIDER_PHASE_TIMEOUT_SECONDS,
        )
    except TimeoutError as err:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.TIMEOUT,
            f"Embedding provider timed out after {PROVIDER_PHASE_TIMEOUT_SECONDS} seconds",
        ) from err
    validate_embedding_rows(rows)

    try:
        await asyncio.to_thread(lance.upsert_chunks, project_path, page_id, rows)
    except Exception as err:
        raise PageEmbeddingError(PageEmbeddingErrorKind.STORAGE, str(err)) from err
    await asyncio.to_thread(_save_revision_best_effort, project_path, page_id, fingerprint)
    await asyncio.to_thread(_save_config_fingerprint_best_effort, project_path, settings)
    await remove_legacy_vector_id_if_safe(project_path, page_id)

    return _result(
        path=normalized_path,
        page_id=page_id,
        revision=revision,
        chunks=len(chunks),
        vectors_written=len(chunks),
        status="indexed",
    )


def _result(
    *,
    path: str,
    page_id: str,
    revision: str,
    chunks: int,
    vectors_written: int,
    status: str,
) -> dict[str, Any]:
    """``PageEmbeddingResult`` serde shape (``rename_all = "camelCase"``)."""
    return {
        "path": path,
        "pageId": page_id,
        "revision": revision,
        "chunks": chunks,
        "vectorsWritten": vectors_written,
        "status": status,
    }


# ── embedding rows ───────────────────────────────────────────────────────


def validate_embedding_rows(rows: Sequence[Mapping[str, Any]]) -> None:
    """Reject empty/inconsistent provider dimensions before touching storage."""
    if not rows:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.PROVIDER, "Embedding provider returned no vectors"
        )
    expected = len(rows[0]["embedding"])
    if expected == 0 or any(len(row["embedding"]) != expected for row in rows):
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.PROVIDER,
            "Embedding provider returned empty or inconsistent vector dimensions",
        )


async def prepare_embedding_rows(
    title: str,
    chunks: Sequence[MarkdownChunk],
    settings: EmbeddingSettings,
) -> list[dict[str, Any]]:
    """Build every vector before replacing the page, so failures keep the old index."""
    rows: list[dict[str, Any]] = []
    if supports_embedding_batch(settings):
        for offset in range(0, len(chunks), EMBEDDING_BATCH_SIZE):
            batch = list(chunks[offset : offset + EMBEDDING_BATCH_SIZE])
            texts = [enrich_chunk(title, chunk) for chunk in batch]
            try:
                embeddings = await fetch_embedding_batch(texts, settings, role="document")
            except _EmbeddingOther as err:
                raise PageEmbeddingError(PageEmbeddingErrorKind.PROVIDER, str(err)) from err
            if len(embeddings) != len(batch):
                raise PageEmbeddingError(
                    PageEmbeddingErrorKind.PROVIDER,
                    "Embedding provider returned an incomplete batch",
                )
            for chunk, embedding in zip(batch, embeddings, strict=True):
                rows.append(_chunk_row(len(rows), chunk, embedding))
    else:
        for index, chunk in enumerate(chunks):
            embedding_text = enrich_chunk(title, chunk)
            try:
                embedding = await fetch_embedding_with_retry(
                    embedding_text, settings, EMBEDDING_MAX_RETRIES, role="document"
                )
            except _EmbeddingOther as err:
                raise PageEmbeddingError(PageEmbeddingErrorKind.PROVIDER, str(err)) from err
            rows.append(_chunk_row(index, chunk, embedding))
    return rows


def _chunk_row(index: int, chunk: MarkdownChunk, embedding: Sequence[float]) -> dict[str, Any]:
    """``ChunkUpsertInput`` → the dict shape ``lance.upsert_chunks`` expects."""
    return {
        "chunk_index": index,
        "chunk_text": chunk.text,
        "heading_path": chunk.heading_path,
        "embedding": list(embedding),
    }


def _fingerprint_signature(revision: str | None, settings: EmbeddingSettings) -> dict[str, Any]:
    """Sorted-key JSON source for the fingerprint hashes.

    ``revision`` is the per-page content hash (``None`` for the settings-only
    config fingerprint, which omits the key entirely). Cloud signatures stay
    byte-identical to the legacy format so upgrading never invalidates an
    existing cloud index; local mode adds the ``mode`` marker on top of the
    mapped model/endpoint/dimension fields.
    """
    signature: dict[str, Any] = {
        "endpoint": settings.endpoint.strip(),
        "model": settings.model.strip(),
        "outputDimensionality": settings.output_dimensionality,
        "extraHeaders": settings.extra_headers,
        "maxChunkChars": (
            DEFAULT_CHUNK_CHARS if settings.max_chunk_chars is None else settings.max_chunk_chars
        ),
        "overlapChunkChars": (
            DEFAULT_OVERLAP_CHARS
            if settings.overlap_chunk_chars is None
            else settings.overlap_chunk_chars
        ),
    }
    if revision is not None:
        signature["revision"] = revision
    if settings.mode == "local":
        signature["mode"] = "local"
    return signature


def _hash_signature(signature: dict[str, Any], prefix: str) -> str:
    serialized = json.dumps(signature, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return prefix + hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def embedding_fingerprint(revision: str, settings: EmbeddingSettings) -> str:
    """``embedding_fingerprint``: compact sorted-key JSON, sha256 hex, ``sha256:``."""
    return _hash_signature(_fingerprint_signature(revision, settings), "sha256:")


def embedding_config_fingerprint(settings: EmbeddingSettings) -> str:
    """Settings-only fingerprint (no page revision) for the whole chunk table.

    Stored in ``.llm-wiki/embedding-config-fingerprint`` after every
    successful embed; :func:`vector_index_stale` compares it against the live
    config so the "配置已变更，向量库待重建" warning survives app restarts
    (design §6.3). ``cfg-sha256:`` prefix distinguishes it from per-page
    ``sha256:`` fingerprints.
    """
    return _hash_signature(_fingerprint_signature(None, settings), "cfg-sha256:")


def vector_index_stale(project_path: str, settings: EmbeddingSettings) -> bool:
    """``True`` when chunk data exists but was built under a different config.

    * no v2 table / zero rows → ``False`` (nothing to rebuild);
    * missing sidecar → ``False`` (data written before this marker existed —
      never warn right after an upgrade);
    * stored config fingerprint ≠ current config → ``True``.
    """
    db = lance.connect(project_path)
    if lance.TABLE_V2 not in lance.list_tables(db):
        return False
    if lance.table_row_count(db.open_table(lance.TABLE_V2)) == 0:
        return False
    stored = lance.load_config_fingerprint(project_path)
    if stored is None:
        return False
    return stored != embedding_config_fingerprint(settings)


# ── page ids, revisions, legacy cleanup ──────────────────────────────────


def vector_page_id(normalized_path: str) -> str | None:
    """``wiki/<dir>/<name>.md`` → ``<dir>/<name>``; ``None`` when outside ``wiki/``."""
    normalized = normalized_path.replace("\\", "/")
    if not normalized.startswith("wiki/"):
        return None
    relative = normalized[len("wiki/") :]
    if len(relative) < 3 or relative[-3:].lower() != ".md":
        return None
    relative = relative[:-3].strip("/")
    return relative or None


def _page_revision_match(project_path: str, page_id: str, fingerprint: str) -> int | None:
    """``vector_page_revision_match``: chunk count when the sidecar matches, else ``None``."""
    lance.validate_page_id(page_id)
    if lance.load_revision(project_path, page_id) != fingerprint:
        return None
    db = lance.connect(project_path)
    if lance.TABLE_V2 not in lance.list_tables(db):
        return None
    count = lance.table_row_count(db.open_table(lance.TABLE_V2), lance.page_id_filter(page_id))
    return count if count > 0 else None


def _save_revision_best_effort(project_path: str, page_id: str, fingerprint: str) -> None:
    """Sidecar write after a successful upsert; failure invalidates it (Rust 537–544)."""
    try:
        lance.save_revision(project_path, page_id, fingerprint)
    except Exception as err:  # noqa: BLE001 - metadata is an optimization only
        _LOG.warning("failed to save revision metadata for %s: %s", page_id, err)
        try:
            lance.invalidate_page_revision(project_path, page_id)
        except Exception as invalidate_err:  # noqa: BLE001
            _LOG.warning(
                "failed to invalidate revision metadata for %s: %s", page_id, invalidate_err
            )


def _save_config_fingerprint_best_effort(project_path: str, settings: EmbeddingSettings) -> None:
    """Record the settings-only config fingerprint after a successful embed.

    Deliberately NOT written on the ``unchanged`` early-return path: when the
    config changed but no page was re-embedded yet, the stale sidecar must
    keep reporting the mismatch ("配置已变更，向量库待重建").
    """
    try:
        lance.save_config_fingerprint(project_path, embedding_config_fingerprint(settings))
    except Exception as err:  # noqa: BLE001 - metadata is an optimization only
        _LOG.warning("failed to save the embedding config fingerprint: %s", err)


async def remove_legacy_vector_id_if_safe(project_path: str, page_id: str) -> None:
    """Delete a bare-stem v1-era id only when it unambiguously means this page."""
    if "/" not in page_id:
        return
    legacy_id = page_id.rsplit("/", 1)[-1]
    if not legacy_id:
        return
    owners = await asyncio.to_thread(_legacy_stem_owners, project_path, legacy_id)
    if owners != 1:
        return
    try:
        await asyncio.to_thread(lance.delete_page, project_path, legacy_id)
    except Exception as err:  # noqa: BLE001 - cleanup is advisory
        _LOG.warning("failed to remove legacy vector id %r: %s", legacy_id, err)


def _legacy_stem_owners(project_path: str, legacy_id: str) -> int:
    """Count wiki ``*.md`` files whose stem matches, stopping at 2 (WalkDir take(2))."""
    wiki_root = os.path.join(project_path, "wiki")
    target = legacy_id.casefold()
    owners = 0
    for dirpath, _dirnames, filenames in os.walk(wiki_root, followlinks=False):
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            stem, extension = os.path.splitext(name)
            if extension.lower() != ".md" or stem.casefold() != target:
                continue
            owners += 1
            if owners >= 2:
                return owners
    return owners


# ── path guard ───────────────────────────────────────────────────────────


def resolve_wiki_markdown_path(project_path: str, relative_path: str) -> tuple[Path, str]:
    """``resolve_wiki_markdown_path``: canonical file inside ``{project}/wiki``."""
    raw = (relative_path or "").strip().replace("\\", "/")
    if not raw:
        raise PageEmbeddingError(PageEmbeddingErrorKind.INVALID_REQUEST, "path is required")
    if _invalid_relative_wiki_path(raw):
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            "path must be a project-relative Markdown file under wiki/",
        )

    project = _canonicalize(
        project_path, "Failed to resolve project path: {err}", PageEmbeddingErrorKind.NOT_FOUND
    )
    wiki = _canonicalize(
        os.path.join(project, "wiki"),
        "Failed to resolve project wiki directory: {err}",
        PageEmbeddingErrorKind.NOT_FOUND,
    )
    page = _canonicalize(
        os.path.join(project, *raw.split("/")),
        "Wiki page not found: {err}",
        PageEmbeddingErrorKind.NOT_FOUND,
    )
    if (
        not Path(page).is_relative_to(wiki)
        or not os.path.isfile(page)
        or Path(page).suffix.lower() != ".md"
    ):
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            "path must resolve to a file inside the project wiki directory",
        )
    try:
        relative = Path(page).relative_to(project).as_posix()
    except ValueError as err:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST, "Invalid page path"
        ) from err
    return Path(page), relative


def _invalid_relative_wiki_path(raw: str) -> bool:
    """Mirror the ``Component`` checks: absolute, prefix, ``..``, first part ``wiki``."""
    if raw.startswith("/") or _WINDOWS_DRIVE_RE.match(raw):
        return True
    parts = [part for part in raw.split("/") if part]
    if any(part == ".." for part in parts):
        return True
    if not parts or parts[0] != "wiki":
        return True
    return Path(raw).suffix.lower() != ".md"


def _canonicalize(raw_path: str, template: str, kind: PageEmbeddingErrorKind) -> str:
    resolved = os.path.realpath(raw_path)
    # ``os.path.realpath`` never fails on a missing target; ``fs::canonicalize``
    # does, and the Rust error ordering depends on it.
    if not os.path.exists(resolved):
        err = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), raw_path)
        raise PageEmbeddingError(kind, template.format(err=err))
    return resolved


def _read_page_text(page_path: Path) -> str:
    try:
        return page_path.read_bytes().decode("utf-8")
    except FileNotFoundError as err:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.NOT_FOUND,
            f"Failed to read wiki page as UTF-8 text: {err}",
        ) from err
    except (OSError, UnicodeDecodeError) as err:
        raise PageEmbeddingError(
            PageEmbeddingErrorKind.INVALID_REQUEST,
            f"Failed to read wiki page as UTF-8 text: {err}",
        ) from err


# ── title / frontmatter ──────────────────────────────────────────────────


def extract_title(content: str, fallback: str) -> str:
    """``extract_title``: frontmatter ``title:``, else first ``# `` line, else fallback."""
    normalized = content.replace("\r\n", "\n")
    frontmatter = leading_frontmatter(normalized)
    if frontmatter is not None:
        for line in _lines(frontmatter):
            stripped = line.strip()
            if stripped.startswith("title:"):
                title = stripped[len("title:") :].strip().strip("\"'")
                if title:
                    return title
    for line in _lines(normalized):
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            if title:
                return title
            break
    return fallback


def leading_frontmatter(content: str) -> str | None:
    """Body between the opening ``---`` fence and the next standalone fence."""
    if not content.startswith("---\n"):
        return None
    rest = content[len("---\n") :]
    found = find_frontmatter_close(rest)
    if found is None:
        return None
    end, _close_len = found
    return rest[:end]


def strip_frontmatter(content: str) -> str:
    """Drop a leading frontmatter block plus the newline that follows it."""
    if not content.startswith("---\n"):
        return content
    rest = content[len("---\n") :]
    found = find_frontmatter_close(rest)
    if found is None:
        return content
    end, close_len = found
    after_fence = rest[end + close_len :]
    return after_fence[1:] if after_fence.startswith("\n") else after_fence


def find_frontmatter_close(rest: str) -> tuple[int, int] | None:
    """``find_frontmatter_close``: standalone ``---`` line → (offset, line length)."""
    offset = 0
    for line in _split_inclusive_newline(rest):
        if line.rstrip("\r\n").strip() == "---":
            return offset, len(line)
        offset += len(line)
    if rest.strip() == "---":
        return 0, len(rest)
    return None


def _split_inclusive_newline(text: str) -> list[str]:
    """Rust ``str::split_inclusive('\\n')`` on a string that may not end in ``\\n``."""
    if not text:
        return []
    pieces = text.split("\n")
    out = [piece + "\n" for piece in pieces[:-1]]
    if pieces[-1]:
        out.append(pieces[-1])
    return out


def _lines(text: str) -> list[str]:
    """Rust ``str::lines``: split on ``\\n``, drop the final empty piece, trim ``\\r``."""
    if not text:
        return []
    pieces = text.split("\n")
    if text.endswith("\n"):
        pieces.pop()
    return [piece[:-1] if piece.endswith("\r") else piece for piece in pieces]


# ── chunker ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MarkdownChunk:
    """Mirror of the private ``MarkdownChunk { text, heading_path }``."""

    text: str
    heading_path: str


def chunk_markdown(content: str, target_chars: int, overlap_chars: int) -> list[MarkdownChunk]:
    """Heading-aware sectioning, then atomic-block-aware splitting inside a section."""
    normalized = content.replace("\r\n", "\n")
    body = strip_frontmatter(normalized)
    chunks: list[MarkdownChunk] = []
    heading_stack: list[tuple[int, str]] = []
    heading_path = ""
    section = ""

    def flush() -> None:
        nonlocal section
        text = section.strip()
        if text:
            for piece in split_preserving_atomic_blocks(text, target_chars, overlap_chars):
                chunks.append(MarkdownChunk(text=piece, heading_path=heading_path))
        section = ""

    open_fence: tuple[str, int] | None = None
    for line in _lines(body):
        marker = fence_marker(line.lstrip())
        if marker is not None:
            if open_fence is None:
                open_fence = marker
            elif open_fence[0] == marker[0] and marker[1] >= open_fence[1]:
                open_fence = None
        heading = parse_heading(line) if open_fence is None else None
        if heading is not None:
            level, title = heading
            flush()
            heading_stack = [(lv, text) for lv, text in heading_stack if lv < level]
            heading_stack.append((level, title))
            heading_path = " > ".join("#" * lv + " " + text for lv, text in heading_stack)
        if section:
            section += "\n"
        section += line
    flush()
    return chunks


def split_preserving_atomic_blocks(text: str, target_chars: int, overlap_chars: int) -> list[str]:
    """Split prose with overlap, but keep fenced blocks and tables whole."""
    lines = _lines(text)
    chunks: list[str] = []
    normal: list[str] = []
    index = 0

    def flush_normal() -> None:
        if not normal:
            return
        chunks.extend(split_with_overlap("\n".join(normal), target_chars, overlap_chars))
        normal.clear()

    while index < len(lines):
        marker = fence_marker(lines[index])
        if marker is not None:
            flush_normal()
            start = index
            index += 1
            while index < len(lines):
                candidate = fence_marker(lines[index])
                index += 1
                if (
                    candidate is not None
                    and candidate[0] == marker[0]
                    and candidate[1] >= marker[1]
                ):
                    break
            push_atomic_chunk(chunks, "\n".join(lines[start:index]))
            continue

        if lines[index].lstrip().startswith("|"):
            flush_normal()
            start = index
            while index < len(lines) and lines[index].lstrip().startswith("|"):
                index += 1
            push_atomic_chunk(chunks, "\n".join(lines[start:index]))
            continue

        normal.append(lines[index])
        index += 1
    flush_normal()
    return [chunk for chunk in chunks if chunk.strip()]


def push_atomic_chunk(chunks: list[str], chunk: str) -> None:
    """Keep an atomic block whole unless it exceeds the hard provider limit."""
    if len(chunk) <= MAX_CHUNK_CHARS:
        chunks.append(chunk)
    else:
        chunks.extend(split_with_overlap(chunk, MAX_CHUNK_CHARS, DEFAULT_OVERLAP_CHARS))


def fence_marker(line: str) -> tuple[str, int] | None:
    """Return ``(marker, width)`` for a line starting with ≥3 ``` or ~~~."""
    trimmed = line.lstrip()
    if not trimmed or trimmed[0] not in _FENCE_MARKERS:
        return None
    marker = trimmed[0]
    width = 0
    for ch in trimmed:
        if ch != marker:
            break
        width += 1
    return (marker, width) if width >= 3 else None


def parse_heading(line: str) -> tuple[int, str] | None:
    """ATX heading at column 0: 1–6 ``#`` followed by a space and a title."""
    hashes = 0
    for ch in line:
        if ch != "#":
            break
        hashes += 1
    if not 1 <= hashes <= 6 or len(line) <= hashes or line[hashes] != " ":
        return None
    title = line[hashes + 1 :].strip()
    return (hashes, title) if title else None


def split_with_overlap(text: str, target_chars: int, overlap_chars: int) -> list[str]:
    """Character-bounded split with sentence/whitespace break preference + overlap."""
    chars = list(text)
    if len(chars) <= target_chars:
        return [text]
    out: list[str] = []
    start = 0
    total = len(chars)
    while start < total:
        hard_end = min(start + target_chars, total)
        if hard_end < total:
            end = hard_end
            lower = start + target_chars // 2
            for index in range(hard_end - 1, lower - 1, -1):
                ch = chars[index]
                if ch.isspace() or ch in _SENTENCE_BREAKS:
                    end = index + 1
                    break
        else:
            end = hard_end
        piece = "".join(chars[start:end])
        if piece.strip():
            out.append(piece.strip())
        if end == total:
            break
        start = max(end - overlap_chars, start + 1)
    return out


def enrich_chunk(title: str, chunk: MarkdownChunk) -> str:
    """Title, breadcrumb and body joined by blank lines (empty parts dropped)."""
    parts = [title.strip(), chunk.heading_path.strip(), chunk.text.strip()]
    return "\n\n".join(part for part in parts if part)


# ── embedding HTTP transport (mirror of search.rs) ───────────────────────


def _embedding_usage_provider(settings: EmbeddingSettings, endpoint: str) -> str:
    if is_google_embedding_config(settings):
        return "google"
    if is_doubao_multimodal_embedding_config(settings):
        return "doubao"
    try:
        host = (httpx.URL(endpoint).host or "").lower()
    except Exception:  # noqa: BLE001
        host = ""
    if not host:
        return "embedding"
    if "volces.com" in host or "volcengine" in host:
        return "volcengine"
    if host in ("api.openai.com",) or host.endswith(".openai.com"):
        return "openai"
    return "embedding" if is_local_or_private_http_endpoint(endpoint) else host


def _record_embedding_usage(
    settings: EmbeddingSettings,
    endpoint: str,
    request_body: Any,
    *,
    started_at_ms: int,
    t0: float,
    status: str,
    error: str | None,
) -> None:
    try:
        record_event(
            UsageEvent(
                source="embedding",
                provider=_embedding_usage_provider(settings, endpoint),
                model=settings.model,
                started_at_ms=started_at_ms,
                request_kind="embedding",
                stream=False,
                status=status,
                duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                first_token_ms=None,
                request_body=request_body,
                response_body=None,
                error=error,
            )
        )
    except Exception:  # noqa: BLE001 - usage logging must never break embedding
        _LOG.debug("[usage] failed to record embedding event", exc_info=True)


def supports_embedding_batch(settings: EmbeddingSettings) -> bool:
    """``supports_embedding_batch``: everything except Gemini native / Doubao vision."""
    if settings.is_local:
        return True
    return not is_google_embedding_config(settings) and not is_doubao_multimodal_embedding_config(
        settings
    )


def _local_dimension(settings: EmbeddingSettings) -> int | None:
    if settings.local_dimension is not None:
        return settings.local_dimension
    if settings.output_dimensionality is not None:
        return int(settings.output_dimensionality)
    return None


def _record_local_embedding_usage(
    settings: EmbeddingSettings,
    *,
    batch_size: int,
    role: str,
    started_at_ms: int,
    t0: float,
    status: str,
    error: str | None,
) -> None:
    try:
        record_event(
            UsageEvent(
                source="embedding",
                provider="local",
                model=settings.model,
                started_at_ms=started_at_ms,
                request_kind="embedding",
                stream=False,
                status=status,
                duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                first_token_ms=None,
                request_body={"model": settings.model, "role": role, "inputs": batch_size},
                response_body=None,
                error=error,
            )
        )
    except Exception:  # noqa: BLE001 - usage logging must never break embedding
        _LOG.debug("[usage] failed to record local embedding event", exc_info=True)


async def _embed_local_texts(
    texts: Sequence[str], settings: EmbeddingSettings, role: str
) -> list[list[float]]:
    """Run local inference off the event loop and map failures to _EmbeddingOther."""
    from . import local_embedding

    started_at_ms = int(time.time() * 1000)
    t0 = time.monotonic()
    normalized_role = "query" if role == "query" else "document"
    begin_inflight_request()
    try:
        vectors = await asyncio.to_thread(
            local_embedding.embed_local,
            list(texts),
            normalized_role,
            settings.model,
            _local_dimension(settings),
        )
    except asyncio.CancelledError:
        _record_local_embedding_usage(
            settings,
            batch_size=len(texts),
            role=normalized_role,
            started_at_ms=started_at_ms,
            t0=t0,
            status="cancelled",
            error=None,
        )
        raise
    except Exception as err:  # noqa: BLE001 - surface a user-facing provider error
        _record_local_embedding_usage(
            settings,
            batch_size=len(texts),
            role=normalized_role,
            started_at_ms=started_at_ms,
            t0=t0,
            status="error",
            error=str(err),
        )
        raise _EmbeddingOther(str(err)) from err
    finally:
        end_inflight_request()
    _record_local_embedding_usage(
        settings,
        batch_size=len(texts),
        role=normalized_role,
        started_at_ms=started_at_ms,
        t0=t0,
        status="ok",
        error=None,
    )
    return vectors


async def fetch_embedding_batch(
    texts: Sequence[str],
    settings: EmbeddingSettings,
    role: str = "document",
) -> list[list[float]]:
    """Embed ``texts``: local in-process inference or cloud batch call.

    ``role`` distinguishes query-side and document-side encoding — the three
    local models encode the two asymmetrically (prefixes or ``prompt_name``).
    """
    if settings.is_local:
        if not texts:
            raise _EmbeddingOther("Embedding batch must contain at least one input")
        return await _embed_local_texts(texts, settings, role)
    if not texts or len(texts) > EMBEDDING_BATCH_SIZE:
        raise _EmbeddingOther("Embedding batch must contain between 1 and 64 inputs")
    if is_google_embedding_config(settings) or is_doubao_multimodal_embedding_config(settings):
        raise _EmbeddingOther(
            "This embedding provider does not use the OpenAI-compatible batch format"
        )

    endpoint = volcengine_embedding_endpoint(settings)
    headers = _request_headers(settings, endpoint, google=False)
    request_body = {"model": settings.model, "input": list(texts)}
    started_at_ms = int(time.time() * 1000)
    t0 = time.monotonic()
    status = "ok"
    error_text: str | None = None
    begin_inflight_request()
    try:
        async with _client(endpoint) as client:
            try:
                response = await client.post(
                    endpoint, headers=headers, json=request_body
                )
            except httpx.HTTPError as err:
                raise _EmbeddingOther(f"Embedding batch request failed: {err}") from err
            response_text = response.text
        if not 200 <= response.status_code < 300:
            raise _EmbeddingOther(
                f"Embedding batch API HTTP {_status_text(response.status_code)}: {response_text[:200]}"
            )
        try:
            data = json.loads(response_text)
        except ValueError as err:
            raise _EmbeddingOther(
                f"Embedding batch response parse failed: {err}: {response_text[:200]}"
            ) from err
        return parse_embedding_batch_values(data, len(texts))
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as err:
        status = "error"
        error_text = str(err)
        raise
    finally:
        end_inflight_request()
        _record_embedding_usage(
            settings,
            endpoint,
            request_body,
            started_at_ms=started_at_ms,
            t0=t0,
            status=status,
            error=error_text,
        )


def parse_embedding_batch_values(data: Any, expected: int) -> list[list[float]]:
    """``parse_embedding_batch_values``: index-ordered, deduped, same-dimension vectors."""
    entries = data.get("data") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise _EmbeddingOther("Embedding batch response missing data array")
    if len(entries) != expected:
        raise _EmbeddingOther(
            f"Embedding batch returned {len(entries)} vectors for {expected} inputs"
        )
    indexed: list[tuple[int, list[float]]] = []
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise _EmbeddingOther("Embedding batch response missing vector")
        raw_index = entry.get("index")
        # serde's ``as_u64`` only accepts unsigned JSON integers; anything else
        # (float, string, negative, bool) falls back to the list position.
        index = (
            raw_index
            if isinstance(raw_index, int) and not isinstance(raw_index, bool) and raw_index >= 0
            else position
        )
        if index >= expected:
            raise _EmbeddingOther("Embedding batch response contains an out-of-range index")
        values = entry.get("embedding")
        if not isinstance(values, list):
            raise _EmbeddingOther("Embedding batch response missing vector")
        vector: list[float] = []
        for value in values:
            number = _as_finite_float(value, "Embedding batch response")
            vector.append(number)
        if not vector:
            raise _EmbeddingOther("Embedding batch response vector is empty")
        indexed.append((index, vector))
    indexed.sort(key=lambda item: item[0])
    if any(indexed[offset][0] == indexed[offset + 1][0] for offset in range(len(indexed) - 1)):
        raise _EmbeddingOther("Embedding batch response contains duplicate indexes")
    dimension = len(indexed[0][1]) if indexed else 0
    if any(len(vector) != dimension for _, vector in indexed):
        raise _EmbeddingOther("Embedding batch response contains inconsistent vector dimensions")
    return [vector for _, vector in indexed]


async def fetch_embedding_with_retry(
    text: str,
    settings: EmbeddingSettings,
    max_retries: int,
    role: str = "document",
) -> list[float]:
    """``fetch_embedding_with_retry``: auto-halve on oversize input, then give up."""
    if settings.is_local:
        vectors = await _embed_local_texts([text], settings, role)
        if not vectors:
            raise _EmbeddingOther("Embedding provider returned no vectors")
        return vectors[0]
    current = text
    attempts = 0
    while True:
        attempts += 1
        try:
            return await _fetch_embedding_once(current, settings)
        except _EmbeddingOversize as err:
            halved = _halve_text_on_char_boundary(current) if attempts <= max_retries else None
            if halved is not None and len(current.encode("utf-8")) > 64:
                _LOG.warning(
                    "auto-halving after oversize error at %d chars; retrying at %d chars (%d/%d)",
                    len(text),
                    len(halved),
                    attempts,
                    max_retries + 1,
                )
                current = halved
                continue
            # Rust prints ``current.len()`` here, i.e. the UTF-8 byte length.
            raise _EmbeddingOther(
                f"Endpoint rejected input even at {len(current.encode('utf-8'))} chars. "
                "Lower Settings -> Embedding -> Max Chunk Chars. "
                f"{err}"
            ) from err


def _halve_text_on_char_boundary(text: str) -> str | None:
    char_count = len(text)
    if char_count <= 1:
        return None
    keep = max(char_count // 2, 1)
    return text[:keep]


async def _fetch_embedding_once(text: str, settings: EmbeddingSettings) -> list[float]:
    """``fetch_embedding_once``: one request, oversize detection, vector parsing."""
    is_google = is_google_embedding_config(settings)
    is_doubao_multimodal = is_doubao_multimodal_embedding_config(settings)
    endpoint = (
        google_embedding_endpoint(settings)
        if is_google
        else volcengine_embedding_endpoint(settings)
    )
    headers = _request_headers(settings, endpoint, google=is_google)
    if is_google:
        body: dict[str, Any] = google_embedding_body(
            settings.model, text, settings.output_dimensionality
        )
    elif is_doubao_multimodal:
        body = doubao_multimodal_embedding_body(settings.model, text)
    else:
        body = {"model": settings.model, "input": text}

    started_at_ms = int(time.time() * 1000)
    t0 = time.monotonic()
    status = "ok"
    error_text: str | None = None
    begin_inflight_request()
    try:
        async with _client(endpoint) as client:
            try:
                response = await client.post(endpoint, headers=headers, json=body)
            except httpx.HTTPError as err:
                raise _EmbeddingOther(f"Embedding request failed: {err}") from err
            response_text = response.text
        status_code = response.status_code
        if not 200 <= status_code < 300:
            preview = response_text[:200]
            message = f"Embedding API HTTP {_status_text(status_code)}: {preview}"
            if looks_like_oversize_error(status_code, response_text):
                raise _EmbeddingOversize(message)
            raise _EmbeddingOther(message)
        try:
            data = json.loads(response_text)
        except ValueError as err:
            raise _EmbeddingOther(
                f"Embedding response parse failed: {err}: {response_text[:200]}"
            ) from err
        return parse_embedding_values(data, is_google, is_doubao_multimodal)
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as err:
        status = "error"
        error_text = str(err)
        raise
    finally:
        end_inflight_request()
        _record_embedding_usage(
            settings,
            endpoint,
            body,
            started_at_ms=started_at_ms,
            t0=t0,
            status=status,
            error=error_text,
        )


def parse_embedding_values(data: Any, is_google: bool, is_doubao_multimodal: bool) -> list[float]:
    """``parse_embedding_values``: provider-specific vector location, finite floats."""
    values: Any = None
    if isinstance(data, dict):
        if is_google:
            embedding = data.get("embedding")
            values = embedding.get("values") if isinstance(embedding, dict) else None
        elif is_doubao_multimodal:
            row = data.get("data")
            values = row.get("embedding") if isinstance(row, dict) else None
        else:
            rows = data.get("data")
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                values = rows[0].get("embedding")
    if not isinstance(values, list):
        raise _EmbeddingOther("Embedding response missing vector")
    vector = [_as_finite_float(value, "Embedding response") for value in values]
    if not vector:
        raise _EmbeddingOther("Embedding response vector is empty")
    return vector


def _as_finite_float(value: Any, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _EmbeddingOther(f"{context} contains non-number values")
    try:
        number = float(value)
    except OverflowError:
        raise _EmbeddingOther(f"{context} contains non-finite values") from None
    if not math.isfinite(number):
        raise _EmbeddingOther(f"{context} contains non-finite values")
    return number


def looks_like_oversize_error(status: int, body: str) -> bool:
    """``looks_like_oversize_error``: 413 or a well-known context-length phrase."""
    if status == 413:
        return True
    lower = body.lower()
    return any(
        phrase in lower
        for phrase in (
            "too long",
            "maximum context",
            "max_tokens",
            "max tokens",
            "context length",
            "token limit",
            "exceeds",
            "input length",
        )
    )


def _client(endpoint: str) -> httpx.AsyncClient:
    """8 s client per request; env proxies only for non-local endpoints.

    ``trust_env`` picks up ``HTTP(S)_PROXY`` like ``reqwest``'s system-proxy
    default, but loopback/private hosts bypass it so a local model server is
    never routed through an unrelated corporate proxy.
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(EMBEDDING_REQUEST_TIMEOUT_SECONDS),
        trust_env=not is_local_or_private_http_endpoint(endpoint),
    )


def _request_headers(settings: EmbeddingSettings, endpoint: str, *, google: bool) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if is_local_or_private_http_endpoint(endpoint):
        headers["Origin"] = "http://localhost"
    api_key = settings.api_key.strip()
    if api_key:
        if google:
            headers["x-goog-api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
    if settings.extra_headers:
        for raw_name, raw_value in settings.extra_headers.items():
            name = raw_name.strip()
            value = raw_value.strip()
            if not name or not value:
                continue
            if not _is_safe_extra_header_name(name) or _is_reserved_extra_header_name(name):
                continue
            headers[name] = value
    return headers


def _is_safe_extra_header_name(name: str) -> bool:
    return bool(name) and all(ch in _HEADER_TOKEN_CHARS for ch in name)


def _is_reserved_extra_header_name(name: str) -> bool:
    return name.strip().lower() in _RESERVED_HEADER_NAMES


def is_google_embedding_config(settings: EmbeddingSettings) -> bool:
    endpoint = settings.endpoint.lower()
    return "generativelanguage.googleapis.com" in endpoint or ":embedcontent" in endpoint


def is_local_or_private_http_endpoint(endpoint: str) -> bool:
    parts = urlsplit(endpoint)
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    octets = host.split(".")
    if len(octets) != 4:
        return False
    try:
        first, second = int(octets[0]), int(octets[1])
        int(octets[2])
        int(octets[3])
    except ValueError:
        return False
    if not all(0 <= int(octet) <= 255 for octet in octets):
        return False
    return (
        first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
        or first == 127
    )


def is_volcengine_embedding_endpoint(endpoint: str) -> bool:
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    if not host:
        trimmed = endpoint.strip()
        rest = trimmed.split("://", 1)[1] if "://" in trimmed else trimmed
        for separator in ("/", "?", "#"):
            rest = rest.split(separator, 1)[0]
        host = rest.lower()
    return host == "volces.com" or host.endswith(".volces.com") or "volcengine" in host


def is_doubao_multimodal_embedding_config(settings: EmbeddingSettings) -> bool:
    return "doubao-embedding-vision" in settings.model.strip().lower()


def volcengine_embedding_endpoint(settings: EmbeddingSettings) -> str:
    raw = settings.endpoint.strip()
    if not is_volcengine_embedding_endpoint(raw):
        return raw
    suffix = (
        "/embeddings/multimodal"
        if is_doubao_multimodal_embedding_config(settings)
        else "/embeddings"
    )
    return _append_endpoint_path(raw, suffix)


def _append_endpoint_path(endpoint: str, target_suffix: str) -> str:
    """``append_endpoint_path``: idempotent suffix append, query preserved."""
    suffix = target_suffix.lstrip("/")
    parts = urlsplit(endpoint)
    if parts.scheme and parts.netloc:
        path = parts.path.rstrip("/")
        lower_path = path.lower()
        lower_suffix = "/" + suffix.lower()
        if lower_path.endswith(lower_suffix):
            return urlunsplit(
                (parts.scheme, parts.netloc, path or "/", parts.query, parts.fragment)
            )
        if lower_path.endswith("/embeddings/multimodal") and lower_suffix == "/embeddings":
            base = path.removesuffix("/multimodal")
            return urlunsplit(
                (parts.scheme, parts.netloc, base or "/", parts.query, parts.fragment)
            )
        if lower_path.endswith("/embeddings") and lower_suffix == "/embeddings/multimodal":
            return urlunsplit(
                (parts.scheme, parts.netloc, f"{path}/multimodal", parts.query, parts.fragment)
            )
        next_path = f"{path}/{suffix}".replace("//", "/")
        return urlunsplit((parts.scheme, parts.netloc, next_path, parts.query, parts.fragment))
    base, _sep, query = endpoint.partition("?")
    trimmed = base.rstrip("/")
    lower = trimmed.lower()
    lower_suffix = "/" + suffix.lower()
    if lower.endswith(lower_suffix):
        next_base = trimmed
    elif lower.endswith("/embeddings/multimodal") and lower_suffix == "/embeddings":
        next_base = trimmed.removesuffix("/multimodal")
    elif lower.endswith("/embeddings") and lower_suffix == "/embeddings/multimodal":
        next_base = f"{trimmed}/multimodal"
    else:
        next_base = f"{trimmed}/{suffix}"
    return next_base if not query else f"{next_base}?{query}"


def google_embedding_endpoint(settings: EmbeddingSettings) -> str:
    raw = _strip_google_api_key_query(settings.endpoint.strip()).rstrip("/")
    lower = raw.lower()
    if ":batchembedcontents" in lower:
        return raw.replace(":batchEmbedContents", ":embedContent").replace(
            ":batchembedcontents", ":embedContent"
        )
    if ":embedcontent" in lower:
        return raw
    model = settings.model.strip()
    while model.startswith("models/"):
        model = model[len("models/") :]
    if "/models/" in lower:
        return f"{raw}:embedContent"
    return f"{raw}/models/{model}:embedContent"


def _strip_google_api_key_query(endpoint: str) -> str:
    if "?" not in endpoint:
        return endpoint
    parts = urlsplit(endpoint)
    if parts.scheme and parts.netloc:
        pairs = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.lower() != "key"
        ]
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment)
        ).rstrip("?")
    base, _sep, query = endpoint.partition("?")
    kept = [pair for pair in query.split("&") if pair.split("=", 1)[0].lower() != "key"]
    return base if not kept else f"{base}?{'&'.join(kept)}"


def google_embedding_body(
    model: str, text: str, output_dimensionality: float | None
) -> dict[str, Any]:
    trimmed = model.strip()
    model_path = trimmed if trimmed.startswith("models/") else f"models/{trimmed}"
    body: dict[str, Any] = {
        "model": model_path,
        "content": {"parts": [{"text": text}]},
    }
    if (
        output_dimensionality is not None
        and math.isfinite(output_dimensionality)
        and output_dimensionality >= 1.0
    ):
        body["output_dimensionality"] = int(math.floor(output_dimensionality))
    return body


def doubao_multimodal_embedding_body(model: str, text: str) -> dict[str, Any]:
    return {
        "model": model,
        "encoding_format": "float",
        "input": [{"type": "text", "text": text}],
    }


def _status_text(status: int) -> str:
    """Approximate ``http::StatusCode``'s ``Display`` (``"<code> <reason>"``)."""
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        return str(status)
    return f"{status} {phrase}"


__all__ = [
    "EmbeddingSettings",
    "HTTP_STATUS_BY_KIND",
    "MarkdownChunk",
    "PageEmbeddingError",
    "PageEmbeddingErrorKind",
    "chunk_markdown",
    "coerce_embedding_config",
    "embed_wiki_page",
    "embedding_config_fingerprint",
    "embedding_fingerprint",
    "enrich_chunk",
    "extract_title",
    "fence_marker",
    "find_frontmatter_close",
    "leading_frontmatter",
    "parse_heading",
    "resolve_wiki_markdown_path",
    "split_preserving_atomic_blocks",
    "split_with_overlap",
    "strip_frontmatter",
    "vector_index_stale",
    "vector_page_id",
]
