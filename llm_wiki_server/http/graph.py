"""Knowledge-graph route — Python port of ``src-tauri/src/api_server.rs``.

Source of truth
---------------
* ``ApiGraphNode`` / ``ApiGraphEdge`` / ``GraphPage`` / ``handle_graph`` /
  ``select_graph_page`` / ``load_graph`` / ``graph_files`` (2634–2837)
* ``build_graph_from_files`` / ``wiki_page_id`` / ``GraphAliases`` /
  ``graph_aliases`` / ``insert_graph_alias`` / ``link_alias_keys`` /
  ``name_alias_keys`` / ``extract_type`` / ``resolve_link`` /
  ``invalidate_graph_cache`` (3707–3919)

Mirrored literally
------------------
* ``wiki/`` recursive ``*.md`` scan (``eq_ignore_ascii_case``), sorted like
  Rust's ``Path`` ordering (component-wise), symlinks skipped because
  ``entry.file_type().is_file()`` is false for them;
* per-stem uniqueness rule: a unique stem becomes the node id, a duplicated
  stem falls back to the ``wiki/``-relative path (so ``a/x.md`` and ``b/x.md``
  never collapse onto ``x``);
* ``query`` pages are dropped *before* link resolution so no edge can point at
  a node the response omits;
* the four-tier resolution order ``exact id → ids → stems → titles`` where a
  tier hit with an ambiguous (``None``) entry stops the search — that is how
  ambiguous bare stems stay unresolved;
* ``linkCount`` = degree over deduped undirected edges, ``weight`` = 1.0;
* paging: default ``limit`` 200 clamped to 1000, ``offset`` unbounded,
  ``edgeScope=page`` (default) keeps edges inside the page while
  ``edgeScope=filtered`` keeps ``source`` in the page and ``target`` anywhere
  in the filtered set; ``totalCount`` counts filtered nodes pre-paging and
  ``hasMore`` is ``offset + len(nodes) < totalCount``;
* 5 s TTL / 8 project cache keyed by project path, with the fingerprint
  (path, len, mtime) short-circuit that survives a TTL miss, expired-entry
  sweep and oldest-entry eviction.

Known deviations from the Rust behaviour
----------------------------------------
* the fingerprint is a Python tuple instead of Rust's ``DefaultHasher`` u64; it
  is never exposed on the wire, only compared against the previous build;
* Rust's ``WalkDir`` yields OS order and only sorts afterwards, exactly what
  this module does — no output depends on the unsorted pass;
* ``load_graph`` cannot fail here: unreadable files are skipped
  (``fs::read_to_string`` failure → ``continue`` in Rust too) and a missing
  ``wiki/`` directory yields an empty graph, not a 404/500;
* there is no ``?depth=`` parameter in the Rust handler (nor here): the graph is
  always the full project graph and paging is done with ``offset``/``limit``.
  Unknown query parameters are ignored by both sides.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..commands.search import extract_graph_links, extract_title
from ..errors import ApiError
from .reviews import parse_query

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
GRAPH_CACHE_TTL = 5.0
GRAPH_CACHE_MAX_PROJECTS = 8
DEFAULT_GRAPH_LIMIT = 200
HARD_GRAPH_LIMIT = 1_000

_QUERY_NODE_TYPE = "query"

router = APIRouter()


@dataclass(slots=True)
class _CachedGraph:
    loaded_at: float
    fingerprint: tuple
    nodes: list[dict]
    edges: list[dict]


@dataclass(slots=True)
class _GraphPage:
    nodes: list[dict]
    edges: list[dict]
    total_count: int
    has_more: bool


_cache: dict[str, _CachedGraph] = {}
_cache_lock = threading.Lock()


# ── string helpers (Rust semantics) ──────────────────────────────────────


def _rust_lines(text: str) -> list[str]:
    """``str::lines``: split on ``\\n``, drop one trailing ``\\r`` per line."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _trim_end_matches(value: str, suffix: str) -> str:
    """``str::trim_end_matches`` — repeated suffix removal, not just one."""
    while suffix and value.endswith(suffix):
        value = value[: -len(suffix)]
    return value


def _file_stem(path: Path) -> str | None:
    stem = path.stem
    return stem or None


def _relative_to_project(project_path: Path, path: Path) -> str:
    try:
        relative = path.relative_to(project_path)
    except ValueError:
        return str(path).replace("\\", "/")
    return str(relative).replace("\\", "/")


def _wiki_page_id(wiki_root: Path, path: Path) -> str:
    try:
        relative = path.relative_to(wiki_root)
    except ValueError:
        relative = path
    if relative.name:
        relative = relative.with_name(relative.stem)
    return str(relative).replace("\\", "/")


def _extract_type(content: str) -> str:
    for line in _rust_lines(content):
        trimmed = line.strip()
        if trimmed.startswith("type:"):
            value = trimmed[len("type:") :].strip()
            value = value.strip('"').strip("'")
            return value.lower()
    return "other"


def _name_alias_keys(raw: str) -> list[str]:
    normalized = raw.strip().replace("\\", "/").lower()
    normalized = normalized.strip("/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.startswith("wiki/"):
        normalized = normalized[len("wiki/") :]
    if normalized.endswith(".md"):
        normalized = normalized[: -len(".md")]
    if not normalized:
        return []
    slugged = normalized.replace(" ", "-")
    return [normalized] if slugged == normalized else [normalized, slugged]


def _link_alias_keys(raw: str) -> list[str]:
    target = raw.split("|", 1)[0].split("#", 1)[0].strip()
    return _name_alias_keys(target)


def _insert_graph_alias(
    aliases: dict[str, str | None], keys: list[str], page_id: str
) -> None:
    for key in keys:
        if key not in aliases:
            aliases[key] = page_id
        elif aliases[key] is not None and aliases[key] != page_id:
            aliases[key] = None


@dataclass(slots=True)
class _GraphAliases:
    exact_ids: dict[str, str]
    ids: dict[str, str | None]
    stems: dict[str, str | None]
    titles: dict[str, str | None]


def _graph_aliases(raw: dict[str, tuple[str, str, str, list[str]]]) -> _GraphAliases:
    aliases = _GraphAliases(exact_ids={}, ids={}, stems={}, titles={})
    for page_id in sorted(raw):
        title, _node_type, path, _links = raw[page_id]
        aliases.exact_ids[page_id] = page_id
        _insert_graph_alias(aliases.ids, _name_alias_keys(page_id), page_id)
        canonical_path = path[len("wiki/") :] if path.startswith("wiki/") else path
        canonical_path = _trim_end_matches(canonical_path, ".md")
        _insert_graph_alias(aliases.ids, _name_alias_keys(canonical_path), page_id)
        stem = page_id.rsplit("/", 1)[-1]
        _insert_graph_alias(aliases.stems, _name_alias_keys(stem), page_id)
        _insert_graph_alias(aliases.titles, _name_alias_keys(title), page_id)
    return aliases


def _resolve_link(raw: str, aliases: _GraphAliases) -> str | None:
    exact = raw.split("|", 1)[0].split("#", 1)[0].strip()
    if exact in aliases.exact_ids:
        return aliases.exact_ids[exact]
    keys = _link_alias_keys(raw)
    for tier in (aliases.ids, aliases.stems, aliases.titles):
        for key in keys:
            if key in tier:
                # Present-but-``None`` means "ambiguous": stop, do not fall
                # through to the next tier (Rust returns the ``None``).
                return tier[key]
    return None


# ── scanning ─────────────────────────────────────────────────────────────


def graph_files(project_path: Path) -> tuple[tuple, list[Path]]:
    wiki_root = project_path / "wiki"
    files: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(wiki_root):
        for name in filenames:
            candidate = Path(dirpath) / name
            if candidate.suffix[1:].lower() != "md":
                continue
            if candidate.is_symlink():
                continue
            files.append(candidate)
    files.sort(key=lambda path: path.parts)

    fingerprint: list[tuple] = []
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            fingerprint.append((str(path), None, None))
            continue
        fingerprint.append((str(path), stat.st_size, stat.st_mtime_ns))
    return tuple(fingerprint), files


def build_graph_from_files(
    project_path: Path, files: list[Path]
) -> tuple[list[dict], list[dict]]:
    wiki_root = project_path / "wiki"
    stem_counts: dict[str, int] = {}
    for path in files:
        stem = _file_stem(path)
        if stem is not None:
            stem_counts[stem] = stem_counts.get(stem, 0) + 1

    raw: dict[str, tuple[str, str, str, list[str]]] = {}
    for path in files:
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative_id = _wiki_page_id(wiki_root, path)
        stem = _file_stem(path) or ""
        page_id = stem if stem_counts.get(stem) == 1 else relative_id
        if not page_id:
            continue
        title = extract_title(content, path.name)
        node_type = _extract_type(content)
        relative_path = _relative_to_project(project_path, path)
        raw[page_id] = (title, node_type, relative_path, extract_graph_links(content))

    # Query pages are intermediate artifacts rather than graph nodes. Drop them
    # before link resolution so no edge can point at an omitted node.
    raw = {page_id: entry for page_id, entry in raw.items() if entry[1] != _QUERY_NODE_TYPE}

    aliases = _graph_aliases(raw)
    link_count: dict[str, int] = {page_id: 0 for page_id in raw}
    seen: set[str] = set()
    edges: list[dict] = []
    for source in sorted(raw):
        for link in raw[source][3]:
            target = _resolve_link(link, aliases)
            if target is None or target == source:
                continue
            key = f"{source}::{target}" if source < target else f"{target}::{source}"
            if key in seen:
                continue
            seen.add(key)
            link_count[source] = link_count.get(source, 0) + 1
            link_count[target] = link_count.get(target, 0) + 1
            edges.append({"source": source, "target": target, "weight": 1.0})

    nodes = [
        {
            "id": page_id,
            "label": raw[page_id][0],
            "nodeType": raw[page_id][1],
            "path": raw[page_id][2],
            "linkCount": link_count.get(page_id, 0),
        }
        for page_id in sorted(raw)
    ]
    return nodes, edges


def _load_graph(project_path: Path) -> _CachedGraph:
    key = str(project_path)
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry is not None and now - entry.loaded_at < GRAPH_CACHE_TTL:
            return entry

    fingerprint, files = graph_files(project_path)

    with _cache_lock:
        entry = _cache.get(key)
        if entry is not None and entry.fingerprint == fingerprint:
            return entry

    nodes, edges = build_graph_from_files(project_path, files)
    graph = _CachedGraph(
        loaded_at=time.monotonic(), fingerprint=fingerprint, nodes=nodes, edges=edges
    )
    with _cache_lock:
        now = time.monotonic()
        for stale in [
            stale_key
            for stale_key, stale_entry in _cache.items()
            if now - stale_entry.loaded_at >= GRAPH_CACHE_TTL
        ]:
            _cache.pop(stale, None)
        if len(_cache) >= GRAPH_CACHE_MAX_PROJECTS and key not in _cache:
            oldest = min(_cache.items(), key=lambda item: item[1].loaded_at)[0]
            _cache.pop(oldest, None)
        _cache[key] = graph
    logger.debug("graph rebuilt for %s: %d nodes, %d edges", key, len(nodes), len(edges))
    return graph


def invalidate_graph_cache(project_path: Path) -> None:
    with _cache_lock:
        _cache.pop(str(project_path), None)


# ── paging ───────────────────────────────────────────────────────────────


def select_graph_page(
    nodes: list[dict],
    edges: list[dict],
    q: str | None,
    node_type: str | None,
    offset: int,
    limit: int,
    paged_edges: bool,
) -> _GraphPage:
    def matches(node: dict) -> bool:
        if q is not None and q not in node["id"].lower() and q not in node["label"].lower():
            return False
        return node_type is None or node["nodeType"] == node_type

    total_count = sum(1 for node in nodes if matches(node))
    filtered_ids = {node["id"] for node in nodes if matches(node)} if paged_edges else None

    selected = [node for node in nodes if matches(node)][offset : offset + limit]
    page_ids = {node["id"] for node in selected}

    kept: list[dict] = []
    for edge in edges:
        if edge["source"] not in page_ids:
            continue
        if paged_edges:
            if filtered_ids is not None and edge["target"] in filtered_ids:
                kept.append(edge)
        elif edge["target"] in page_ids:
            kept.append(edge)

    return _GraphPage(
        nodes=selected,
        edges=kept,
        total_count=total_count,
        has_more=offset + len(selected) < total_count,
    )


# ── route ────────────────────────────────────────────────────────────────


def _parse_count(raw: str) -> int | None:
    """``str::parse::<usize>`` — ASCII digits only, no sign, no whitespace."""
    if raw.isascii() and raw.isdigit():
        return int(raw)
    return None


@router.get(f"{API_PREFIX}/projects/{{project_id}}/graph/metadata")
async def project_graph_metadata(request: Request, project_id: str) -> JSONResponse:
    """Batch ``(path, size, mtime_ns)`` fingerprints for graph cache validation."""
    from .api import _resolve_project, ok

    project = _resolve_project(request, project_id)
    project_path = Path(project["path"])

    def collect() -> list[dict[str, object]]:
        fingerprint, _files = graph_files(project_path)
        # mtime_ns (~1.7e18) exceeds Number.MAX_SAFE_INTEGER: JSON numbers
        # round to the nearest double on the client. The rounding is
        # deterministic, and every fingerprint comparison happens between
        # double-rounded values, so cache validation stays exact.
        files: list[dict[str, object]] = []
        for entry in fingerprint:
            path, size, mtime_ns = entry
            files.append({
                "path": str(path).replace("\\", "/"),
                "size": size,
                "mtimeNs": mtime_ns,
            })
        return files

    files = await asyncio.to_thread(collect)
    return ok({"projectId": project["id"], "files": files})


@router.get(f"{API_PREFIX}/projects/{{project_id}}/graph")
async def project_graph(request: Request, project_id: str) -> JSONResponse:
    from .api import _resolve_project, ok

    project = _resolve_project(request, project_id)
    params = parse_query(request.url.query)
    raw_q = params.get("q")
    raw_node_type = params.get("nodeType")
    q = raw_q.lower() if raw_q is not None else None
    node_type = raw_node_type.lower() if raw_node_type is not None else None

    edge_scope = params.get("edgeScope")
    if edge_scope is None or edge_scope == "page":
        paged_edges = False
    elif edge_scope == "filtered":
        paged_edges = True
    else:
        raise ApiError(400, "edgeScope must be 'page' or 'filtered'")

    raw_offset = params.get("offset")
    if raw_offset is None:
        offset = 0
    else:
        parsed_offset = _parse_count(raw_offset)
        if parsed_offset is None:
            raise ApiError(400, "offset must be a non-negative integer")
        offset = parsed_offset

    raw_limit = params.get("limit")
    if raw_limit is None:
        limit = DEFAULT_GRAPH_LIMIT
    else:
        parsed_limit = _parse_count(raw_limit)
        if parsed_limit is None or parsed_limit < 1:
            raise ApiError(400, "limit must be a positive integer")
        limit = min(parsed_limit, HARD_GRAPH_LIMIT)

    graph = await asyncio.to_thread(_load_graph, Path(project["path"]))
    page = select_graph_page(graph.nodes, graph.edges, q, node_type, offset, limit, paged_edges)
    return ok(
        {
            "projectId": project["id"],
            "nodes": page.nodes,
            "edges": page.edges,
            "offset": offset,
            "limit": limit,
            "totalCount": page.total_count,
            "hasMore": page.has_more,
        }
    )
