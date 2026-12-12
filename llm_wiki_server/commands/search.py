"""Hybrid retrieval — Python port of ``src-tauri/src/commands/search.rs``.

Source of truth
---------------
``src-tauri/src/commands/search.rs`` (2,453 lines), plus the HTTP adapter that
defines the request body: ``api_server.rs::SearchRequest`` / ``handle_search``
(``camelCase``, unknown fields ignored, ``topK`` default 10, clamped to 50).

Mirrored literally
------------------
* every constant (``RRF_K = 60``, filename/phrase bonuses, title token weight
  5.0, graph quota 15–30 %, ``SNIPPET_CONTEXT = 80``, ``MAX_SEARCH_FILES =
  10_000``, ``MAX_GRAPH_SEEDS = 20``);
* ``tokenize_query``: lowercase → split on the separator predicate → drop
  tokens of one char / stop words → CJK bigrams + single chars + the whole
  token → dedupe and sort;
* keyword scoring, RRF fusion, vector-only materialization, one-hop graph
  blending, and both sort keys (``score`` desc, ``path`` asc);
* the serialized shape of ``ProjectSearchResponse`` / ``ProjectSearchResult`` /
  ``PageLinksResponse``: ``camelCase`` keys, optional fields omitted exactly
  when serde skips them (``vectorScore`` / ``content`` / ``graphRelatedTo``);
* ``f32`` score arithmetic where Rust stores ``f32`` (chunk scores,
  ``vectorScore``), including serde_json's shortest-round-trip rendering.

Deliberately *not* ported here
------------------------------
* embedding HTTP transport (``fetch_embedding_with_retry`` and friends) — the
  query vector is supplied by the caller, matching the Rust signature; the
  vector backend is injected via ``vector_search`` (default:
  :func:`llm_wiki_server.storage.lance.search_chunks`);
* ``build_graph`` / ``graph_files`` — those live in ``api_server.rs``, not in
  ``search.rs``. The primitives they need are exported here instead
  (:func:`extract_graph_links`, :func:`graph_aliases`,
  :func:`graph_adjacency`) so the ``/graph`` route can reuse them.

Known deviations from the Rust behaviour
----------------------------------------
* directory traversal is sorted (``os.walk`` + sorted names) where Rust's
  ``WalkDir`` uses OS order. No ranked output depends on it: results are keyed
  by path and finally sorted by ``(score, path)``, and per-stem path lists are
  only used when they hold exactly one entry.
* ``Path.relative_to`` on Windows compares case-insensitively while Rust's
  ``strip_prefix`` compares components case-sensitively; only reachable when
  the caller passes a differently-cased project path.
* ``is_query_separator`` uses ``str.isspace()``, which also accepts the C0
  file separators (U+001C–U+001F) and NEL (U+0085) that Rust's
  ``char::is_whitespace`` rejects. Nothing else in the predicate differs.
* ``fs::canonicalize`` error text differs from ``Path.resolve``; the
  ``Failed to resolve project/page path:`` prefixes are preserved.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import string
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

logger = logging.getLogger(__name__)

# ── constants mirrored from search.rs ────────────────────────────────────

#: ``DEFAULT_RESULTS`` in search.rs is 20 (Tauri command); the HTTP body we
#: parse is ``api_server.rs::SearchRequest`` whose ``topK`` defaults to 10.
DEFAULT_RESULTS = 20
DEFAULT_HTTP_RESULTS = 10
MAX_RESULTS = 50
RRF_K = 60.0
FILENAME_EXACT_BONUS = 200.0
PHRASE_IN_TITLE_BONUS = 50.0
PHRASE_IN_CONTENT_PER_OCC = 20.0
MAX_PHRASE_OCC_COUNTED = 10
TITLE_TOKEN_WEIGHT = 5.0
CONTENT_TOKEN_WEIGHT = 1.0
SNIPPET_CONTEXT = 80
MAX_SEARCH_FILES = 10_000
MIN_GRAPH_RESULT_RATIO = 0.15
MAX_GRAPH_RESULT_RATIO = 0.30
MAX_GRAPH_SEEDS = 20
#: ``vector_search`` is asked for ``max(limit, 10)`` pages, and each page for
#: ``max(page_limit * 3, 30)`` chunks (search.rs::search_by_embedding).
VECTOR_CHUNK_FANOUT = 3
VECTOR_CHUNK_MIN = 30
VECTOR_PAGE_MIN = 10

#: ``Callable[[project_path, query_embedding, top_k], chunks]``. Chunks use the
#: ``lance.search_chunks`` shape: ``page_id``, ``chunk_index``, ``chunk_text``,
#: ``heading_path``, ``score``.
VectorSearch = Callable[[str, list[float], int], list[dict[str, Any]]]

_ASCII_PUNCTUATION = frozenset(string.punctuation)
_CJK_SEPARATORS = frozenset("，。！？、；：“”‘’（）·～…")
_STOP_WORDS = frozenset(
    {
        "的",
        "是",
        "了",
        "什么",
        "在",
        "有",
        "和",
        "与",
        "对",
        "从",
        "the",
        "is",
        "a",
        "an",
        "what",
        "how",
        "are",
        "was",
        "were",
        "do",
        "does",
        "did",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "it",
        "its",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "this",
        "that",
        "these",
        "those",
    }
)


# ── value objects (Rust structs) ─────────────────────────────────────────


@dataclass(slots=True)
class GraphPage:
    """``struct GraphPage`` in search.rs."""

    path: str
    title: str
    links: list[str]
    content: str


@dataclass(slots=True)
class SearchResult:
    """``struct ProjectSearchResult`` (serialized via :func:`_result_to_wire`)."""

    path: str
    title: str
    snippet: str
    title_match: bool
    score: float
    images: list[dict[str, str]]
    vector_score: float | None = None
    content: str | None = None
    graph_related_to: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PageVectorResult:
    """``struct PageVectorResult``: one blended vector hit per page."""

    id: str
    score: float
    chunk_text: str
    heading_path: str


@dataclass(slots=True)
class _SearchState:
    """Everything the keyword pass produces, before vector fusion."""

    results: list[SearchResult]
    page_paths_by_vector_id: dict[str, str]
    legacy_page_paths: dict[str, str]
    graph_pages: dict[str, GraphPage]
    token_rank: dict[str, int]


# ── float helpers (Rust f32 fidelity) ────────────────────────────────────


def _f32(value: float) -> float:
    """Round ``value`` to IEEE-754 binary32, the width Rust stores scores in.

    Overflow follows the ``as f32`` cast (saturates to infinity) instead of
    raising, so downstream ``is_finite`` checks see what Rust sees.
    """
    try:
        return struct.unpack("<f", struct.pack("<f", value))[0]
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _f32_shortest(value: float) -> float:
    """Shortest decimal that round-trips to the same ``f32``.

    serde_json renders ``f32`` with ryu, i.e. the shortest string that parses
    back to the identical binary32. Reproducing that here keeps ``vectorScore``
    byte-identical instead of exposing the widened binary64 value.
    """
    target = _f32(value)
    for precision in range(1, 10):
        candidate = float(f"{target:.{precision}g}")
        if _f32(candidate) == target:
            return candidate
    return target


# ── small string helpers mirroring Rust semantics ────────────────────────


def _rust_lines(text: str) -> list[str]:
    """``str::lines``: split on ``"\\n"``, strip one trailing ``"\\r"``."""
    if not text:
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    return [part[:-1] if part.endswith("\r") else part for part in parts]


def _trim_end_matches(value: str, suffix: str) -> str:
    """``str::trim_end_matches`` — removes *all* trailing copies."""
    if not suffix:
        return value
    while value.endswith(suffix):
        value = value[: -len(suffix)]
    return value


def _normalize_path(path: str) -> str:
    """``normalize_path``: backslashes to forward slashes."""
    return path.replace("\\", "/")


def _file_stem(path: str) -> str:
    """``file_stem``: ``Path::file_stem`` over a project-relative path."""
    return PurePosixPath(_normalize_path(path)).stem


def _file_name(path: str) -> str:
    """``Path::file_name`` over a project-relative, ``/``-separated path."""
    return PurePosixPath(_normalize_path(path)).name


def _relative_to_project(project_path: str, path: Path) -> str:
    """``relative_to_project``: lexical strip, ``\\`` → ``/``, never raises."""
    root = Path(project_path)
    try:
        relative = path.relative_to(root)
    except ValueError:
        return str(path).replace("\\", "/")
    return str(relative).replace("\\", "/")


def _vector_page_id(path: str) -> str | None:
    """``vector_page_id``: ``wiki/`` prefix and ``.md`` suffix stripped."""
    normalized = _normalize_path(path)
    wiki_relative = normalized[len("wiki/") :] if normalized.startswith("wiki/") else normalized
    if len(wiki_relative) < 3 or wiki_relative[-3:].lower() != ".md":
        return None
    page_id = wiki_relative[:-3].strip("/")
    return page_id or None


def _iter_markdown_files(root: Path, *, ignore_case: bool) -> Iterator[Path]:
    """``WalkDir`` replacement: files only, no symlink following, sorted.

    ``WalkDir`` defaults to ``follow_links(false)``, so a symlinked ``.md`` is
    skipped (its ``file_type().is_file()`` is false) — mirrored here.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            suffix = path.suffix.lower() if ignore_case else path.suffix
            if suffix == ".md":
                yield path


# ── query tokenization ───────────────────────────────────────────────────


def _is_query_separator(char: str) -> bool:
    return char.isspace() or char in _ASCII_PUNCTUATION or char in _CJK_SEPARATORS


def _is_stop_word(token: str) -> bool:
    return token in _STOP_WORDS


def _split_on(text: str, predicate: Callable[[str], bool]) -> list[str]:
    """``str::split(predicate)``; empty pieces are preserved (as in Rust)."""
    parts: list[str] = []
    current: list[str] = []
    for char in text:
        if predicate(char):
            parts.append("".join(current))
            current.clear()
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def tokenize_query(query: str) -> list[str]:
    """``pub fn tokenize_query`` — identical token set and ordering."""
    raw = [
        token
        for token in _split_on(query.lower(), _is_query_separator)
        if len(token) > 1 and not _is_stop_word(token)
    ]
    out: list[str] = []
    for token in raw:
        chars = list(token)
        has_cjk = any("\u3400" <= char <= "\u9fff" for char in chars)
        if has_cjk and len(chars) > 2:
            out.extend(chars[index] + chars[index + 1] for index in range(len(chars) - 1))
            out.extend(char for char in chars if not _is_stop_word(char))
            out.append(token)
        else:
            out.append(token)
    # Rust collects into a BTreeSet, i.e. dedupe + UTF-8 byte order; for valid
    # UTF-8 that equals code-point order, which is ``sorted(set(...))``.
    return sorted(set(out))


def _trim_query_punctuation(value: str) -> str:
    """``trim_query_punctuation``: repeated ``trim_matches(is_separator)``."""
    start, end = 0, len(value)
    while start < end and _is_query_separator(value[start]):
        start += 1
    while end > start and _is_query_separator(value[end - 1]):
        end -= 1
    return value[start:end]


def _token_match_score(text: str, tokens: Sequence[str]) -> int:
    """``token_match_score``: how many tokens occur in the lowercased text."""
    lower = text.lower()
    return sum(1 for token in tokens if token in lower)


def _count_occurrences(haystack: str, needle: str) -> int:
    """``count_occurrences``: non-overlapping ``match_indices`` count."""
    if not needle:
        return 0
    return haystack.count(needle)


# ── markdown extraction ──────────────────────────────────────────────────


def extract_title(content: str, file_name: str) -> str:
    """``pub fn extract_title``: frontmatter ``title:`` → ``# `` → filename."""
    has_frontmatter = content.startswith("---")
    in_frontmatter = has_frontmatter
    frontmatter_closed = False
    lines = _rust_lines(content)
    for line in lines[1:] if has_frontmatter else lines:
        trimmed = line.strip()
        if in_frontmatter and trimmed == "---":
            in_frontmatter = False
            frontmatter_closed = True
            continue
        if in_frontmatter and trimmed.startswith("title:"):
            value = trimmed
            while value.startswith("title:"):
                value = value[len("title:") :]
            return value.strip().strip('"').strip("'")
        if has_frontmatter and not frontmatter_closed:
            continue
        if trimmed.startswith("# "):
            return trimmed[2:].strip()
    return _trim_end_matches(file_name, ".md").replace("-", " ")


def extract_image_refs(content: str) -> list[dict[str, str]]:
    """``pub fn extract_image_refs``: ``![alt](url)`` pairs, url-deduped."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    rest = content
    while True:
        start = rest.find("![")
        if start < 0:
            break
        rest = rest[start + 2 :]
        alt_end = rest.find("](")
        if alt_end < 0:
            break
        alt = rest[:alt_end]
        rest = rest[alt_end + 2 :]
        url_end = rest.find(")")
        if url_end < 0:
            break
        url = rest[:url_end]
        if url.strip() and not any(char.isspace() for char in url) and url not in seen:
            seen.add(url)
            out.append({"url": url, "alt": alt})
        rest = rest[url_end + 1 :]
    return out


def build_snippet(content: str, query: str) -> str:
    """``pub fn build_snippet``: ±``SNIPPET_CONTEXT`` chars around the match.

    Rust mixes a byte offset found in ``content.to_lowercase()`` with the byte
    offsets of ``content.char_indices()``; that arithmetic is reproduced on
    UTF-8 bytes so the window lands on the same characters.
    """
    content_bytes = content.encode("utf-8")
    lower_bytes = content.lower().encode("utf-8")
    needle = query.lower().encode("utf-8")
    index = lower_bytes.find(needle) if needle else 0
    if index < 0:
        index = 0

    char_starts: list[int] = []
    offset = 0
    for char in content:
        char_starts.append(offset)
        offset += len(char.encode("utf-8"))
    if not char_starts:
        return ""

    match_char = next(
        (position for position, start in enumerate(char_starts) if start >= index),
        len(char_starts) - 1,
    )
    query_chars = max(len(query), 1)
    start_char = max(match_char - SNIPPET_CONTEXT, 0)
    end_char = min(match_char + query_chars + SNIPPET_CONTEXT, len(char_starts))
    start = char_starts[start_char]
    end = char_starts[end_char] if end_char < len(char_starts) else len(content_bytes)
    snippet = content_bytes[start:end].decode("utf-8").replace("\n", " ")
    if start > 0:
        snippet = f"...{snippet}"
    if end < len(content_bytes):
        snippet = f"{snippet}..."
    return snippet


def build_vector_snippet(result: PageVectorResult) -> str:
    """``build_vector_snippet``: heading prefix + truncated chunk text."""
    text = result.chunk_text.strip().replace("\n", " ")
    if not text:
        return ""
    if len(text) > SNIPPET_CONTEXT * 2:
        text = f"{text[: SNIPPET_CONTEXT * 2]}..."
    heading = result.heading_path.strip()
    return f"{heading}: {text}" if heading else text


def _normalize_related_value(value: str) -> str | None:
    """``normalize_related_value``: unquote, unwrap ``[[...]]``, drop empties."""
    value = value.strip().strip('"').strip("'").strip()
    if value.startswith("[[") and value.endswith("]]"):
        value = value[2:-2]
    value = value.strip()
    return value or None


def extract_related_frontmatter(content: str) -> list[str]:
    """``extract_related_frontmatter``: ``related:`` list or ``- item`` block."""
    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return []
    rest = normalized[len("---\n") :]
    end = rest.find("\n---")
    if end < 0:
        return []
    lines = _rust_lines(rest[:end])
    out: list[str] = []
    index = 0
    while index < len(lines):
        trimmed = lines[index].strip()
        if not trimmed.startswith("related:"):
            index += 1
            continue
        value = trimmed[len("related:") :].strip()
        if value.startswith("[") and value.endswith("]"):
            for item in value[1:-1].split(","):
                normalized_item = _normalize_related_value(item)
                if normalized_item is not None:
                    out.append(normalized_item)
        elif not value:
            index += 1
            while index < len(lines):
                item = lines[index].strip()
                if not item.startswith("-"):
                    break
                normalized_item = _normalize_related_value(item[1:])
                if normalized_item is not None:
                    out.append(normalized_item)
                index += 1
            continue
        index += 1
    return out


def extract_graph_links(content: str) -> list[str]:
    """``pub(crate) fn extract_graph_links``: wikilinks + frontmatter related."""
    links: list[str] = []
    rest = content
    while True:
        start = rest.find("[[")
        if start < 0:
            break
        rest = rest[start + 2 :]
        end = rest.find("]]")
        if end < 0:
            break
        target = rest[:end].split("|", 1)[0].strip()
        if target:
            links.append(target)
        rest = rest[end + 2 :]
    for related in extract_related_frontmatter(content):
        if related not in links:
            links.append(related)
    return links


def normalize_graph_alias(value: str) -> str:
    """``normalize_graph_alias``: anchor/title/space normalisation."""
    head = value.split("#", 1)[0].strip()
    head = _trim_end_matches(head, ".md")
    return head.replace("\\", "/").replace(" ", "-").lower()


# ── graph primitives (shared with the future /graph route) ───────────────


def graph_aliases(pages: Mapping[str, GraphPage]) -> dict[str, str]:
    """Alias → normalized path map built by ``blend_graph_results``.

    Aliases per page, in insertion order: full relative path, path without the
    ``wiki/`` prefix, file stem, title. Later pages win, iterating in sorted
    key order exactly like the Rust ``BTreeMap``.
    """
    aliases: dict[str, str] = {}
    for normalized_path in sorted(pages):
        page = pages[normalized_path]
        wiki_relative = (
            page.path[len("wiki/") :] if page.path.startswith("wiki/") else page.path
        )
        for alias in (page.path, wiki_relative, _file_stem(page.path), page.title):
            aliases[normalize_graph_alias(alias)] = normalized_path
    return aliases


def graph_adjacency(
    pages: Mapping[str, GraphPage],
    aliases: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """Undirected one-hop adjacency, neighbor lists sorted (``BTreeSet``)."""
    resolved = graph_aliases(pages) if aliases is None else aliases
    adjacency: dict[str, set[str]] = {}
    for source in sorted(pages):
        for link in pages[source].links:
            target = resolved.get(normalize_graph_alias(link))
            if target is None or target == source:
                continue
            adjacency.setdefault(source, set()).add(target)
            adjacency.setdefault(target, set()).add(source)
    return {node: sorted(neighbors) for node, neighbors in adjacency.items()}


def graph_result_quota(limit: int, vector_hits: int) -> int:
    """``graph_result_quota``: 30 % of the window when nothing was vector-hit,
    sliding down to 15 % when the vector list saturates it."""
    if limit < 2:
        return 0
    vector_coverage = min(vector_hits, limit) / limit
    ratio = MAX_GRAPH_RESULT_RATIO - (MAX_GRAPH_RESULT_RATIO - MIN_GRAPH_RESULT_RATIO) * (
        vector_coverage
    )
    return min(max(math.ceil(limit * ratio), 1), limit - 1)


def _search_mode(token_rank_empty: bool, vector_hits: int, graph_hits: int) -> str:
    if graph_hits > 0:
        return "hybrid"
    if vector_hits == 0:
        return "keyword"
    if token_rank_empty:
        return "vector"
    return "hybrid"


# ── keyword scoring ──────────────────────────────────────────────────────


def _score_file(
    project_path: str,
    path: Path,
    content: str,
    tokens: Sequence[str],
    query_phrase: str,
    query: str,
    include_content: bool,
) -> SearchResult | None:
    """``score_file``: phrase/token bonus model; ``None`` when nothing matched."""
    file_name = path.name
    title = extract_title(content, file_name)
    title_text = f"{title} {file_name}"
    title_lower = title_text.lower()
    content_lower = content.lower()
    stem = _trim_end_matches(file_name, ".md").lower()

    filename_exact = bool(query_phrase) and stem == query_phrase
    title_has_phrase = bool(query_phrase) and query_phrase in title_lower
    content_phrase_occ = min(
        _count_occurrences(content_lower, query_phrase), MAX_PHRASE_OCC_COUNTED
    )
    title_token_score = _token_match_score(title_text, tokens)
    content_token_score = _token_match_score(content, tokens)

    if (
        not filename_exact
        and not title_has_phrase
        and content_phrase_occ == 0
        and title_token_score == 0
        and content_token_score == 0
    ):
        return None

    score = (
        (FILENAME_EXACT_BONUS if filename_exact else 0.0)
        + (PHRASE_IN_TITLE_BONUS if title_has_phrase else 0.0)
        + content_phrase_occ * PHRASE_IN_CONTENT_PER_OCC
        + title_token_score * TITLE_TOKEN_WEIGHT
        + content_token_score * CONTENT_TOKEN_WEIGHT
    )

    if content_phrase_occ > 0:
        snippet_anchor = query_phrase
    else:
        snippet_anchor = next(
            (token for token in tokens if token in content_lower), query
        )

    return SearchResult(
        path=_relative_to_project(project_path, path),
        title=title,
        snippet=build_snippet(content, snippet_anchor),
        title_match=title_token_score > 0 or title_has_phrase,
        score=score,
        images=extract_image_refs(content),
        content=content if include_content else None,
    )


def _collect_corpus_sync(
    project_path: str,
    query: str,
    include_content: bool,
) -> _SearchState:
    """Keyword pass: scan ``wiki/``, score every page, derive token ranks."""
    tokens = tokenize_query(query)
    effective_tokens = tokens or [query.strip().lower()]
    query_phrase = _trim_query_punctuation(query.lower())
    results: list[SearchResult] = []
    page_paths_by_vector_id: dict[str, str] = {}
    legacy_stem_candidates: dict[str, list[str]] = {}
    graph_pages: dict[str, GraphPage] = {}

    wiki_root = Path(project_path) / "wiki"
    if wiki_root.exists():
        searched_files = 0
        for path in _iter_markdown_files(wiki_root, ignore_case=True):
            searched_files += 1
            if searched_files > MAX_SEARCH_FILES:
                logger.warning(
                    "[Search] stopped scanning wiki after %d markdown files in %s",
                    MAX_SEARCH_FILES,
                    project_path,
                )
                break
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            relative_path = _relative_to_project(project_path, path)
            vector_id = _vector_page_id(relative_path)
            if vector_id is not None:
                page_paths_by_vector_id[vector_id] = relative_path
            legacy_stem_candidates.setdefault(path.stem, []).append(relative_path)
            title = extract_title(content, path.name)
            hit = _score_file(
                project_path,
                path,
                content,
                effective_tokens,
                query_phrase,
                query,
                include_content,
            )
            graph_pages[_normalize_path(relative_path)] = GraphPage(
                path=relative_path,
                title=title,
                links=extract_graph_links(content),
                content=content,
            )
            if hit is not None:
                results.append(hit)

    legacy_page_paths = {
        stem: paths[0] for stem, paths in legacy_stem_candidates.items() if len(paths) == 1
    }
    token_sorted = sorted(
        range(len(results)), key=lambda index: (-results[index].score, results[index].path)
    )
    token_rank: dict[str, int] = {}
    for rank, result_index in enumerate(token_sorted):
        token_rank[_normalize_path(results[result_index].path)] = rank + 1

    return _SearchState(
        results=results,
        page_paths_by_vector_id=page_paths_by_vector_id,
        legacy_page_paths=legacy_page_paths,
        graph_pages=graph_pages,
        token_rank=token_rank,
    )


# ── vector pass ──────────────────────────────────────────────────────────


def _rank_page_vectors(
    raw_chunks: Sequence[Mapping[str, Any]],
    top_k: int,
) -> list[PageVectorResult]:
    """``search_by_embedding`` after the backend call: per-page blending."""
    by_page: dict[str, list[dict[str, Any]]] = {}
    for chunk in raw_chunks:
        by_page.setdefault(str(chunk["page_id"]), []).append(dict(chunk))

    ranked: list[PageVectorResult] = []
    for page_id in sorted(by_page):
        chunks = by_page[page_id]
        # Rust: score desc (f32), then chunk_index asc.
        chunks.sort(key=lambda chunk: (-_f32(float(chunk["score"])), int(chunk["chunk_index"])))
        top_chunk = chunks[0]
        top = _f32(float(top_chunk["score"]))
        tail = 0.0
        for chunk in chunks[1:]:
            tail = _f32(tail + _f32(float(chunk["score"])))
        headroom = _f32(max(_f32(1.0 - top), 0.0))
        bonus = _f32(min(_f32(tail * _f32(0.3)), headroom))
        ranked.append(
            PageVectorResult(
                id=page_id,
                score=_f32(top + bonus),
                chunk_text=str(top_chunk["chunk_text"]),
                heading_path=str(top_chunk["heading_path"]),
            )
        )

    ranked.sort(key=lambda page: (-page.score, page.id))
    del ranked[top_k:]
    return ranked


def _materialize_vector_only_results(
    page_vectors: Sequence[PageVectorResult],
    page_paths_by_vector_id: Mapping[str, str],
    legacy_page_paths: Mapping[str, str],
    project_path: str,
    results: list[SearchResult],
    include_content: bool,
) -> None:
    """``materialize_vector_only_results``: add pages only vector search found.

    Path-qualified ids are materialized first so a current row beats a legacy
    basename row regardless of the backend's ordering.
    """
    known_paths = {_normalize_path(result.path) for result in results}
    for qualified_only in (True, False):
        for page_vector in page_vectors:
            if qualified_only:
                relative = page_paths_by_vector_id.get(page_vector.id)
            elif page_vector.id in page_paths_by_vector_id:
                relative = None
            else:
                relative = legacy_page_paths.get(page_vector.id)
            if relative is None:
                continue
            normalized = _normalize_path(relative)
            if normalized in known_paths:
                continue
            try:
                content = (Path(project_path) / relative).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            results.append(
                SearchResult(
                    path=relative,
                    title=extract_title(content, _file_name(relative)),
                    snippet=build_vector_snippet(page_vector),
                    title_match=False,
                    score=0.0,
                    images=extract_image_refs(content),
                    vector_score=_f32_shortest(page_vector.score),
                    content=content if include_content else None,
                )
            )
            known_paths.add(normalized)


def _apply_rrf_scores(
    results: list[SearchResult],
    token_rank: Mapping[str, int],
    vector_rank: Mapping[str, int],
    vector_scores: Mapping[str, float],
    legacy_page_paths: Mapping[str, str],
) -> None:
    """``apply_rrf_scores``: ``Σ 1/(RRF_K + rank)`` over the two rank lists."""
    for result in results:
        token = token_rank.get(_normalize_path(result.path))
        vector_id = _vector_page_id(result.path) or _file_stem(result.path)
        legacy_stem = _file_stem(result.path)
        legacy_path = legacy_page_paths.get(legacy_stem)
        legacy_matches_page = legacy_path is not None and _normalize_path(
            legacy_path
        ) == _normalize_path(result.path)

        vector = vector_rank.get(vector_id)
        if vector is None and legacy_matches_page:
            vector = vector_rank.get(legacy_stem)

        rrf = 0.0
        if token is not None:
            rrf += 1.0 / (RRF_K + token)
        if vector is not None:
            rrf += 1.0 / (RRF_K + vector)

        score = vector_scores.get(vector_id)
        if score is None and legacy_matches_page:
            score = vector_scores.get(legacy_stem)
        if score is not None:
            result.vector_score = score
        result.score = rrf


# ── graph blending ───────────────────────────────────────────────────────


def _blend_graph_results(
    ranked_results: list[SearchResult],
    pages: Mapping[str, GraphPage],
    limit: int,
    vector_hits: int,
    include_content: bool,
) -> int:
    """``blend_graph_results``: reserve a slice of the window for neighbors."""
    if not ranked_results or not pages:
        del ranked_results[limit:]
        return 0

    aliases = graph_aliases(pages)
    adjacency = graph_adjacency(pages, aliases)

    seed_paths = [
        _normalize_path(result.path)
        for result in ranked_results[: min(limit, MAX_GRAPH_SEEDS)]
    ]
    seed_set = set(seed_paths)
    candidate_scores: dict[str, float] = {}
    candidate_seeds: dict[str, set[str]] = {}
    for rank, seed in enumerate(seed_paths):
        neighbors = adjacency.get(seed)
        if neighbors is None:
            continue
        for neighbor in neighbors:
            if neighbor in seed_set:
                continue
            candidate_scores[neighbor] = candidate_scores.get(neighbor, 0.0) + 1.0 / (
                rank + 1
            )
            seed_page = pages.get(seed)
            if seed_page is not None:
                candidate_seeds.setdefault(neighbor, set()).add(seed_page.title)

    candidates = sorted(candidate_scores.items(), key=lambda item: (-item[1], item[0]))
    del candidates[graph_result_quota(limit, vector_hits) :]
    if not candidates:
        del ranked_results[limit:]
        return 0

    selected_paths = {path for path, _ in candidates}
    existing: dict[str, SearchResult] = {}
    ranked_paths: list[str] = []
    for result in ranked_results:
        path = _normalize_path(result.path)
        ranked_paths.append(path)
        existing[path] = result
    ranked_results.clear()

    graph_count = len(candidates)
    base_limit = max(limit - graph_count, 0)
    base_results: list[SearchResult] = []
    for path in ranked_paths:
        if len(base_results) >= base_limit:
            break
        if path in selected_paths:
            continue
        result = existing.get(path)
        if result is None:
            continue
        base_results.append(result)

    for path, graph_score in candidates:
        matched = existing.pop(path, None)
        if matched is not None:
            matched.graph_related_to = sorted(candidate_seeds.pop(path, set()))
            base_results.append(matched)
            continue
        page = pages.get(path)
        if page is None:
            continue
        related_titles = sorted(candidate_seeds.pop(path, set()))
        base_results.append(
            SearchResult(
                path=page.path,
                title=page.title,
                snippet=f"Graph neighbor of {', '.join(related_titles)}",
                title_match=False,
                score=graph_score / (RRF_K + 1.0),
                images=extract_image_refs(page.content),
                vector_score=None,
                content=page.content if include_content else None,
                graph_related_to=related_titles,
            )
        )
    ranked_results.extend(base_results)
    return graph_count


# ── request parsing / serialization ──────────────────────────────────────


def _parse_search_request(
    request: Mapping[str, Any],
) -> tuple[str, int | None, bool, list[float] | None]:
    """Deserialize ``api_server.rs::SearchRequest`` (camelCase, unknown ignored).

    ``query`` is required; ``topK`` / ``includeContent`` / ``queryEmbedding``
    are optional and default to ``None`` / ``None`` / ``None``, exactly as
    serde leaves them for an absent key.
    """
    if not isinstance(request, Mapping):
        raise ValueError("invalid request body: expected a JSON object")
    if "query" not in request:
        raise ValueError("missing field `query`")
    query = request["query"]
    if not isinstance(query, str):
        raise ValueError("invalid type for field `query`: expected a string")

    raw_top_k = request.get("topK")
    top_k: int | None = None
    if raw_top_k is not None:
        if isinstance(raw_top_k, bool) or not isinstance(raw_top_k, int) or raw_top_k < 0:
            raise ValueError(
                "invalid value for field `topK`: expected a non-negative integer"
            )
        top_k = raw_top_k

    raw_include = request.get("includeContent")
    include_content = False
    if raw_include is not None:
        if not isinstance(raw_include, bool):
            raise ValueError("invalid type for field `includeContent`: expected a boolean")
        include_content = raw_include

    raw_embedding = request.get("queryEmbedding")
    query_embedding: list[float] | None = None
    if raw_embedding is not None:
        if not isinstance(raw_embedding, (list, tuple)):
            raise ValueError(
                "invalid type for field `queryEmbedding`: expected an array of numbers"
            )
        query_embedding = []
        for value in raw_embedding:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    "invalid type for field `queryEmbedding`: expected an array of numbers"
                )
            query_embedding.append(float(value))

    return query, top_k, include_content, query_embedding


def _validate_query_embedding(embedding: Sequence[float]) -> list[float]:
    """``validate_query_embedding`` — message strings kept verbatim.

    Values are narrowed to ``f32`` first: serde deserializes ``Vec<f32>``, so a
    value that overflows binary32 becomes infinity and is rejected there.
    """
    values = [_f32(float(value)) for value in embedding]
    if not values:
        raise ValueError("queryEmbedding must not be empty")
    if any(not math.isfinite(value) for value in values):
        raise ValueError("queryEmbedding must contain only finite numbers")
    return values


def _result_to_wire(result: SearchResult) -> dict[str, Any]:
    """serde layout of ``ProjectSearchResult``, including skip-if-none rules."""
    payload: dict[str, Any] = {
        "path": result.path,
        "title": result.title,
        "snippet": result.snippet,
        "titleMatch": result.title_match,
        "score": result.score,
    }
    if result.vector_score is not None:
        payload["vectorScore"] = result.vector_score
    payload["images"] = result.images
    if result.content is not None:
        payload["content"] = result.content
    if result.graph_related_to:
        payload["graphRelatedTo"] = result.graph_related_to
    return payload


# ── vector backend plumbing ──────────────────────────────────────────────


def _default_vector_search(
    project_path: str,
    query_embedding: list[float],
    top_k: int,
) -> list[dict[str, Any]]:
    """Default backend: the LanceDB v2 chunk table."""
    from llm_wiki_server.storage.lance import search_chunks

    return search_chunks(project_path, query_embedding, top_k)


async def _call_vector_search(
    searcher: VectorSearch,
    project_path: str,
    query_embedding: list[float],
    page_limit: int,
) -> list[dict[str, Any]]:
    """Run the injected backend off-loop; accept sync or async callables."""
    chunk_limit = max(page_limit * VECTOR_CHUNK_FANOUT, VECTOR_CHUNK_MIN)
    raw = await asyncio.to_thread(
        searcher, project_path, list(query_embedding), chunk_limit
    )
    if inspect.isawaitable(raw):
        raw = await raw
    return list(raw)


def _finish_search_sync(
    state: _SearchState,
    project_path: str,
    limit: int,
    include_content: bool,
    raw_chunks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Vector fusion + graph blend + serialization (CPU only)."""
    results = state.results
    vector_rank: dict[str, int] = {}
    vector_scores: dict[str, float] = {}
    vector_hits = 0

    if raw_chunks:
        page_vectors = _rank_page_vectors(raw_chunks, max(limit, VECTOR_PAGE_MIN))
        vector_hits = len(page_vectors)
        for rank, page_vector in enumerate(page_vectors):
            vector_rank[page_vector.id] = rank + 1
            vector_scores[page_vector.id] = _f32_shortest(page_vector.score)
        _materialize_vector_only_results(
            page_vectors,
            state.page_paths_by_vector_id,
            state.legacy_page_paths,
            project_path,
            results,
            include_content,
        )

    if vector_hits > 0:
        _apply_rrf_scores(
            results,
            state.token_rank,
            vector_rank,
            vector_scores,
            state.legacy_page_paths,
        )

    results.sort(key=lambda result: (-result.score, result.path))
    graph_hits = _blend_graph_results(
        results, state.graph_pages, limit, vector_hits, include_content
    )

    return {
        "mode": _search_mode(not state.token_rank, vector_hits, graph_hits),
        "results": [_result_to_wire(result) for result in results],
        "tokenHits": len(state.token_rank),
        "vectorHits": vector_hits,
        "graphHits": graph_hits,
    }


# ── public entry points ──────────────────────────────────────────────────


async def search_project(
    project_path: str,
    request: Mapping[str, Any],
    *,
    vector_search: VectorSearch | None = None,
) -> dict[str, Any]:
    """Hybrid search over ``{project_path}/wiki``.

    ``request`` is the HTTP body: ``{"query": str, "topK"?: int,
    "includeContent"?: bool, "queryEmbedding"?: list[float]}``.

    ``vector_search`` is the injection point for stage-2 retrieval
    (``Callable[[project_path, embedding, top_k], chunks]``). When it is absent
    or raises, the request degrades to keyword + graph results, mirroring the
    Rust fallback branch.
    """
    query, top_k, include_content, query_embedding = _parse_search_request(request)
    if not query.strip():
        raise ValueError("query is required")

    effective_top_k = DEFAULT_HTTP_RESULTS if top_k is None else top_k
    limit = min(max(effective_top_k, 1), MAX_RESULTS)
    embedding = (
        None if query_embedding is None else _validate_query_embedding(query_embedding)
    )

    state = await asyncio.to_thread(
        _collect_corpus_sync, project_path, query, include_content
    )

    raw_chunks: list[dict[str, Any]] = []
    if embedding:
        searcher = vector_search or _default_vector_search
        try:
            raw_chunks = await _call_vector_search(
                searcher, project_path, embedding, max(limit, VECTOR_PAGE_MIN)
            )
        except Exception as err:  # Rust only logs and keeps keyword results
            logger.warning(
                "[Search] vector search failed; falling back to keyword results: %s", err
            )
            raw_chunks = []

    return await asyncio.to_thread(
        _finish_search_sync, state, project_path, limit, include_content, raw_chunks
    )


def _resolve_reader_wikilink(
    pages: Mapping[str, GraphPage],
    link: str,
) -> str | None:
    """``resolve_reader_wikilink``: path-shaped links must match exactly, bare
    links resolve by exact filename after appending ``.md``."""
    link = link.strip().replace("\\", "/")
    if "/" in link:
        return link if link in pages else None
    filename = link if link.endswith(".md") else f"{link}.md"
    for path in sorted(pages):
        if _file_name(path) == filename:
            return path
    return None


def _dedupe_consecutive(
    entries: list[dict[str, Any]],
    key: str,
) -> list[dict[str, Any]]:
    """``Vec::dedup_by``: compare against the last *retained* entry."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        if out and out[-1].get(key) == entry.get(key):
            continue
        out.append(entry)
    return out


def _get_page_links_sync(project_path: str, file_path: str) -> dict[str, Any]:
    """``get_page_links_inner``: outgoing / backlinks / missing for one page."""
    try:
        project = Path(project_path).resolve(strict=True)
    except OSError as err:
        raise ValueError(f"Failed to resolve project path: {err}") from err
    try:
        page_path = Path(file_path).resolve(strict=True)
    except OSError as err:
        raise ValueError(f"Failed to resolve page path: {err}") from err

    wiki_root = project / "wiki"
    if (
        not page_path.is_relative_to(wiki_root)
        or not page_path.is_file()
        or page_path.suffix != ".md"
    ):
        raise ValueError(
            "Page links target must be an existing Markdown file under wiki/"
        )

    pages: dict[str, GraphPage] = {}
    canonical_project = str(project)
    for path in _iter_markdown_files(wiki_root, ignore_case=False):
        if len(pages) >= MAX_SEARCH_FILES:
            break
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative_path = _relative_to_project(canonical_project, path)
        pages[_normalize_path(relative_path)] = GraphPage(
            path=relative_path,
            title=extract_title(content, path.name),
            links=extract_graph_links(content),
            content=content,
        )

    current_path = _normalize_path(_relative_to_project(canonical_project, page_path))
    current = pages.get(current_path)
    if current is None:
        raise ValueError("Page is not available in the current wiki index")

    outgoing: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for link in current.links:
        target_path = _resolve_reader_wikilink(pages, link)
        if target_path is None:
            missing.append({"title": link, "path": None, "snippet": None})
            continue
        if target_path == current_path:
            continue
        target = pages.get(target_path)
        if target is not None:
            outgoing.append(
                {"title": target.title, "path": target.path, "snippet": None}
            )

    backlinks: list[dict[str, Any]] = []
    for path in sorted(pages):
        if path == current_path:
            continue
        page = pages[path]
        if any(
            _resolve_reader_wikilink(pages, link) == current_path for link in page.links
        ):
            backlinks.append(
                {
                    "title": page.title,
                    "path": page.path,
                    "snippet": build_snippet(page.content, current.title),
                }
            )

    outgoing.sort(key=lambda entry: entry["title"])
    backlinks.sort(key=lambda entry: entry["title"])
    missing.sort(key=lambda entry: entry["title"])
    return {
        "outgoing": _dedupe_consecutive(outgoing, "path"),
        "backlinks": backlinks,
        "missing": _dedupe_consecutive(missing, "title"),
    }


async def get_page_links(project_path: str, file_path: str) -> dict[str, Any]:
    """Async wrapper over the blocking link index (Rust uses spawn_blocking)."""
    return await asyncio.to_thread(_get_page_links_sync, project_path, file_path)


__all__ = [
    "DEFAULT_HTTP_RESULTS",
    "DEFAULT_RESULTS",
    "MAX_GRAPH_SEEDS",
    "MAX_RESULTS",
    "MAX_SEARCH_FILES",
    "RRF_K",
    "GraphPage",
    "PageVectorResult",
    "SearchResult",
    "VectorSearch",
    "build_snippet",
    "build_vector_snippet",
    "extract_graph_links",
    "extract_image_refs",
    "extract_related_frontmatter",
    "extract_title",
    "get_page_links",
    "graph_adjacency",
    "graph_aliases",
    "graph_result_quota",
    "normalize_graph_alias",
    "search_project",
    "tokenize_query",
]
