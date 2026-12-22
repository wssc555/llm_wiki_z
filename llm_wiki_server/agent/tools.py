"""Agent tool execution — port of ``agent/tools.rs``.

Every tool reachable from the Agent runtime (and from API/MCP callers that reuse
the same registry) lives here: wiki read/write/search, workspace artifacts,
source/graph/web/AnyTXT retrieval, ``shell.exec`` and the deep-research stub.

Backend boundaries preserved verbatim
-------------------------------------
* Limits: 2 MiB per wiki/workspace write, 2 MiB per page read, 512 KiB rollback
  snapshots, 10 000 files per source/graph scan, 20 knowledge-context items,
  30 s network/shell timeouts, 4 000 command chars, 20 000 output chars, 50
  reported generated files.
* ``wiki.write_page`` holds one process-wide lock, is create-only unless
  ``allowOverwrite``, refuses symlinks, only creates parents inside the project,
  replaces atomically, verifies the bytes and restores the previous state on a
  mismatch. The write primitive itself (atomic replace + baseline history) is
  reused from :mod:`llm_wiki_server.wiki_pages`.
* Path validation errors are the Rust strings: they are part of the API
  contract and the UI surfaces them unchanged.
* ``shell.exec`` clears the environment (only PATH/LANG/locale plus platform
  basics survive), runs in ``agent-workspace`` and kills the whole process
  group/session on timeout so children die with the shell. This is environment
  minimization, not an OS sandbox: an approved command can still reach the
  user's filesystem through the shell.
* Blocking filesystem walks (``graph.search``, ``source.search``,
  ``shell.exec``) always run off the event loop.

Rust constructs without a Python analogue
-----------------------------------------
* ``spawn_blocking``/``JoinHandle`` failures become ``asyncio.to_thread``
  exceptions; the "worker failed" messages are kept where they are reachable.
* Reader tasks for shell stdout/stderr become threads with the same byte cap
  (``max_chars * 4``) and the same one-second drain window.
* ``WalkDir`` error-skipping is emulated with ``os.walk(onerror=...)``.
* Non-UTF-8 files are rejected exactly like ``read_to_string``; the Rust decode
  message is reproduced for ``wiki.read_page``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import signal
import subprocess
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .. import ingest_leases
from ..commands import file_history
from ..commands.fs import read_preprocessed_cache
from ..wiki_pages import write_wiki_page_verified as _write_page_bytes_verified
from .types import reference
from .workspace import AGENT_WORKSPACE_DIR, agent_workspace_path

_LOG = logging.getLogger(__name__)

# Tool I/O limits are backend security boundaries. Do not relax them only in
# the UI: API and MCP callers can invoke the same tools without going through
# React components.
MAX_READ_PAGE_BYTES = 2 * 1024 * 1024
MAX_WRITE_PAGE_BYTES = 2 * 1024 * 1024
MAX_WORKSPACE_WRITE_BYTES = 2 * 1024 * 1024
# Rollback snapshots are returned to the trusted desktop UI only for the current
# process lifetime. Bound them independently from write size so a large Agent
# artifact cannot multiply IPC and in-memory chat costs merely to enable Undo.
MAX_WORKSPACE_ROLLBACK_BYTES = 512 * 1024
MAX_SOURCE_SEARCH_FILES = 10_000
MAX_SOURCE_SNIPPET_CHARS = 500
MAX_GRAPH_SEARCH_FILES = 10_000
MAX_KNOWLEDGE_CONTEXT_ITEMS = 20
WEB_SEARCH_TIMEOUT_SECS = 30
SHELL_EXEC_TIMEOUT_SECS = 30
MAX_SHELL_COMMAND_CHARS = 4_000
MAX_SHELL_OUTPUT_CHARS = 20_000
MAX_SHELL_GENERATED_FILES = 50
SHELL_OUTPUT_DRAIN_TIMEOUT_SECS = 1
DEFAULT_ANYTXT_ENDPOINT = "http://127.0.0.1:9920"
DEFAULT_ANYTXT_LIMIT = 20
ANYTXT_LAST_MODIFY_END = 2_147_483_647
ANYTXT_SNIPPET_CHARS = 1200
ERROR_TEXT_PREVIEW_CHARS = 300
DEFAULT_TOP_K = 5

# One global write lock for wiki pages: two concurrent tool calls must not
# interleave "check exists" with "replace".
_WIKI_WRITE_LOCK = threading.Lock()

_TEXT_SOURCE_EXTENSIONS = frozenset(
    {
        "md",
        "markdown",
        "org",
        "txt",
        "json",
        "csv",
        "tsv",
        "yaml",
        "yml",
        "xml",
        "html",
    }
)
_BINARY_SOURCE_EXTENSIONS = frozenset(
    {
        "pdf",
        "doc",
        "docx",
        "docm",
        "ppt",
        "pps",
        "pot",
        "pptx",
        "pptm",
        "ppsx",
        "ppsm",
        "xls",
        "xlsx",
        "xlsm",
        "xlsb",
        "odt",
        "ods",
        "odp",
        "rtf",
        "epub",
        "mobi",
    }
)
_SOURCE_TERM_STOPWORDS = frozenset(
    {
        "raw",
        "source",
        "sources",
        "file",
        "files",
        "原始资料",
        "原始文件",
        "源文件",
    }
)
_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)
_INVALID_SEGMENT_CHARS = frozenset('<>:"|?*')
_GRAPH_QUERY_SEPARATORS = frozenset(
    {",", "，", ";", "；", ":", "：", "/", "|"}
)
_SOURCE_QUERY_SEPARATORS = frozenset({",", "，", ";", "；", ":", "："})


class ToolError(Exception):
    """Raised for every Rust ``Err(String)`` path; the message is the contract."""


@dataclass(slots=True)
class WebSearchProviderOverride:
    api_key: str | None = None
    base_url: str | None = None
    ollama_url: str | None = None
    sear_xng_url: str | None = None
    sear_xng_categories: list[str] | None = None
    serp_api_engine: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WebSearchProviderOverride:
        return cls(
            api_key=_opt_str(_pick(data, "apiKey", "api_key")),
            base_url=_opt_str(_pick(data, "baseUrl", "base_url")),
            ollama_url=_opt_str(_pick(data, "ollamaUrl", "ollama_url")),
            sear_xng_url=_opt_str(
                _pick(data, "searXngUrl", "searxngUrl", "sear_xng_url")
            ),
            sear_xng_categories=_opt_str_list(
                _pick(data, "searXngCategories", "searxngCategories", "sear_xng_categories")
            ),
            serp_api_engine=_opt_str(_pick(data, "serpApiEngine", "serp_api_engine")),
        )


@dataclass(slots=True)
class WebSearchConfig:
    """``WebSearchConfig`` — provider plus the per-provider override map."""

    provider: str = ""
    api_key: str = ""
    ollama_url: str | None = None
    sear_xng_url: str | None = None
    sear_xng_categories: list[str] | None = None
    serp_api_engine: str | None = None
    provider_configs: dict[str, WebSearchProviderOverride] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> WebSearchConfig:
        if not isinstance(data, Mapping):
            return cls()
        raw_configs = _pick(data, "providerConfigs", "provider_configs")
        configs: dict[str, WebSearchProviderOverride] = {}
        if isinstance(raw_configs, Mapping):
            for name, value in raw_configs.items():
                if isinstance(value, Mapping):
                    configs[str(name)] = WebSearchProviderOverride.from_dict(value)
        return cls(
            provider=str(_pick(data, "provider") or ""),
            api_key=str(_pick(data, "apiKey", "api_key") or ""),
            ollama_url=_opt_str(_pick(data, "ollamaUrl", "ollama_url")),
            sear_xng_url=_opt_str(
                _pick(data, "searXngUrl", "searxngUrl", "sear_xng_url")
            ),
            sear_xng_categories=_opt_str_list(
                _pick(data, "searXngCategories", "searxngCategories", "sear_xng_categories")
            ),
            serp_api_engine=_opt_str(_pick(data, "serpApiEngine", "serp_api_engine")),
            provider_configs=configs,
        )

    def resolved(self) -> WebSearchConfig:
        """Overlay the active provider's override on the shared settings."""
        provider = self.provider.strip().lower()
        override = self.provider_configs.get(provider)
        if override is None:
            return self
        return WebSearchConfig(
            provider=self.provider,
            api_key=override.api_key if override.api_key is not None else self.api_key,
            ollama_url=(
                override.ollama_url if override.ollama_url is not None else self.ollama_url
            ),
            sear_xng_url=(
                override.sear_xng_url
                if override.sear_xng_url is not None
                else self.sear_xng_url
            ),
            sear_xng_categories=(
                override.sear_xng_categories
                if override.sear_xng_categories is not None
                else self.sear_xng_categories
            ),
            serp_api_engine=(
                override.serp_api_engine
                if override.serp_api_engine is not None
                else self.serp_api_engine
            ),
            provider_configs=self.provider_configs,
        )


@dataclass(slots=True)
class AnyTxtConfig:
    enabled: bool | None = None
    endpoint: str | None = None
    filter_dir: str | None = None
    filter_ext: str | None = None
    limit: int | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> AnyTxtConfig:
        if not isinstance(data, Mapping):
            return cls()
        raw_enabled = _pick(data, "enabled")
        raw_limit = _pick(data, "limit")
        return cls(
            enabled=raw_enabled if isinstance(raw_enabled, bool) else None,
            endpoint=_opt_str(_pick(data, "endpoint")),
            filter_dir=_opt_str(_pick(data, "filterDir", "filter_dir")),
            filter_ext=_opt_str(_pick(data, "filterExt", "filter_ext")),
            limit=(
                raw_limit
                if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                else None
            ),
        )


@dataclass(slots=True)
class ToolContext:
    project_path: str
    embedding_config: Any | None = None
    web_search_config: WebSearchConfig | None = None
    anytxt_config: AnyTxtConfig | None = None


# ---------------------------------------------------------------------------
# Tool specs
# ---------------------------------------------------------------------------

_SearchParams = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "topK": {"type": "integer", "minimum": 1, "maximum": 10},
    },
    "required": ["query"],
}


def _spec(
    name: str,
    description: str,
    effects: Sequence[str],
    parameters: Mapping[str, Any] | None,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": name,
        "description": description,
        "effects": list(effects),
    }
    if parameters is not None:
        spec["parameters"] = dict(parameters)
    return spec


def builtin_tool_specs() -> list[dict[str, Any]]:
    """Keep the spec list close to the executor.

    API/MCP tool discovery and native tool-calling must use this list instead of
    duplicating tool metadata. Effects serialize as snake_case values, exactly
    like Rust's ``ToolEffect``.
    """
    return [
        _spec(
            "wiki.search",
            "Search generated LLM Wiki pages using backend keyword/vector retrieval.",
            ["read"],
            _SearchParams,
        ),
        _spec(
            "wiki.read_page",
            "Read a project wiki markdown page by project-relative path.",
            ["read"],
            {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        ),
        _spec(
            "source.search",
            "Search raw source files stored under raw/sources for exact keyword snippets.",
            ["read"],
            _SearchParams,
        ),
        _spec(
            "web.search",
            "Search external web sources when the user enables web search.",
            ["network"],
            _SearchParams,
        ),
        _spec(
            "graph.search",
            "Retrieve graph relationships, neighbors, backlinks, dependencies, and "
            "connections between project entities. Use concise entity or concept "
            "names rather than a full question.",
            ["read"],
            _SearchParams,
        ),
        _spec(
            "anytxt.search",
            "Search files indexed by an AnyTXT JSON-RPC service.",
            ["network", "read"],
            _SearchParams,
        ),
        _spec(
            "deep_research.run",
            "Collect broader external/local evidence for deep research turns before "
            "synthesis.",
            ["network", "read"],
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "sources": {
                        "type": "array",
                        "items": {"enum": ["web", "anytxt", "wiki", "source"]},
                    },
                },
                "required": ["query"],
            },
        ),
        _spec(
            "wiki.write_page",
            "Create a Markdown wiki page under wiki/ with project-bound path checks. "
            "Existing files require allowOverwrite=true.",
            ["write"],
            {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Project-relative path such as wiki/queries/new-page.md",
                    },
                    "content": {"type": "string"},
                    "allowOverwrite": {
                        "type": "boolean",
                        "description": "Defaults to false. Set true only when the user "
                        "explicitly asks to overwrite an existing wiki page.",
                    },
                },
                "required": ["path", "content"],
            },
        ),
        _spec(
            "llm.generate",
            "Generate a final assistant answer from retrieved context.",
            ["network"],
            None,
        ),
        _spec(
            "skills.load",
            "Load instruction-only project skills from .llm-wiki/skills.",
            ["read"],
            None,
        ),
        _spec(
            "skill.read_file",
            "Read a text reference file from an active skill directory by relative path.",
            ["read"],
            {
                "type": "object",
                "properties": {
                    "skill": {
                        "type": "string",
                        "description": "Optional active skill name; required when "
                        "multiple skills are active.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Relative path inside the active skill directory, "
                        "such as references/types.md.",
                    },
                },
                "required": ["path"],
            },
        ),
        _spec(
            "workspace.write_file",
            "Write a generated artifact file under the visible agent-workspace directory.",
            ["write"],
            {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path under agent-workspace, such as "
                        "cover-image/cover.svg.",
                    },
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        ),
        _spec(
            "workspace.append_file",
            "Append generated artifact content under agent-workspace. Use after "
            "workspace.write_file for large HTML/PPT files.",
            ["write"],
            {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path under agent-workspace, matching the "
                        "file being appended.",
                    },
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        ),
        _spec(
            "shell.exec",
            "Run a project-scoped shell command requested by an active skill instruction.",
            ["read", "process"],
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeoutSeconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": SHELL_EXEC_TIMEOUT_SECS,
                    },
                },
                "required": ["command"],
            },
        ),
    ]


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def execute_tool(name: str, tool_input: dict[str, Any], context: ToolContext) -> Any:
    """Dispatch one builtin tool call; unknown names raise :class:`ToolError`.

    Input keys accept both camelCase (Rust wire format) and snake_case where
    Rust reads an alias.
    """
    payload: Mapping[str, Any] = tool_input if isinstance(tool_input, Mapping) else {}

    if name == "wiki.write_page":
        path = _required_str(payload, "path", "wiki.write_page requires path")
        content = _required_str(payload, "content", "wiki.write_page requires content")
        allow_overwrite = _optional_bool(
            _pick(payload, "allowOverwrite", "allow_overwrite"), False
        )
        return _write_wiki_page_with_activity(
            context.project_path, path, content, allow_overwrite
        )

    if name == "wiki.search":
        query = _tool_query(payload, "wiki.search")
        include_content = _optional_bool(
            _pick(payload, "includeContent", "include_content"), False
        )
        return await run_wiki_search(
            context.project_path,
            query,
            _tool_top_k(payload),
            include_content,
            context.embedding_config,
        )

    if name == "wiki.read_page":
        path = _required_trimmed_str(payload, "path", "wiki.read_page requires path")
        content = read_wiki_page(context.project_path, path)
        normalized_path = _normalize_rel_path(path)
        knowledge_context = _build_knowledge_context_index(context.project_path).get(
            normalized_path
        )
        _attach_latest_version(context.project_path, normalized_path, knowledge_context)
        return {
            "path": path,
            "content": content,
            "knowledgeContext": knowledge_context,
        }

    if name == "workspace.write_file":
        path = _required_str(payload, "path", "workspace.write_file requires path")
        content = _required_str(payload, "content", "workspace.write_file requires content")
        return write_workspace_file(context.project_path, path, content)

    if name == "workspace.append_file":
        path = _required_str(payload, "path", "workspace.append_file requires path")
        content = _required_str(payload, "content", "workspace.append_file requires content")
        return append_workspace_file(context.project_path, path, content)

    if name == "source.search":
        query = _tool_query(payload, "source.search")
        # ``search_sources`` walks the filesystem synchronously. Keep it off the
        # event loop so a large source tree cannot stall unrelated Agent/API work.
        return await asyncio.to_thread(
            search_sources, context.project_path, query, _tool_top_k(payload)
        )

    if name == "graph.search":
        query = _tool_query(payload, "graph.search")
        # Graph search also performs synchronous markdown walks.
        return await asyncio.to_thread(
            search_graph, context.project_path, query, _tool_top_k(payload)
        )

    if name == "web.search":
        query = _tool_query(payload, "web.search")
        return await run_web_search(query, context.web_search_config, _tool_top_k(payload))

    if name == "anytxt.search":
        query = _tool_query(payload, "anytxt.search")
        return await run_anytxt_search(query, context.anytxt_config, _tool_top_k(payload))

    if name == "deep_research.run":
        query = _tool_query(payload, "deep_research.run")
        return {"query": query, "status": "orchestrated_by_agent_runtime"}

    if name == "shell.exec":
        raw_command = _pick(payload, "command", "query")
        if not isinstance(raw_command, str):
            raise ToolError("shell.exec requires command")
        raw_timeout = _pick(payload, "timeoutSeconds", "timeout_seconds")
        # Rust reads a u64 and clamps into 1..=30; anything else means "default".
        if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) and raw_timeout >= 0:
            timeout_secs = max(1, min(raw_timeout, SHELL_EXEC_TIMEOUT_SECS))
        else:
            timeout_secs = SHELL_EXEC_TIMEOUT_SECS
        return await run_shell_exec(context.project_path, raw_command, timeout_secs)

    raise ToolError(f"Unknown Agent tool: {name}")


def _required_str(payload: Mapping[str, Any], key: str, message: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ToolError(message)
    return value


def _required_trimmed_str(payload: Mapping[str, Any], key: str, message: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(message)
    return value.strip()


def _tool_query(payload: Mapping[str, Any], tool: str) -> str:
    value = payload.get("query")
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{tool} requires query")
    return value.strip()


def _tool_top_k(payload: Mapping[str, Any]) -> int:
    value = _pick(payload, "topK", "top_k")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return _clamp_top_k(value)
    return _clamp_top_k(DEFAULT_TOP_K)


def _clamp_top_k(value: int) -> int:
    return max(1, min(value, 10))


# ---------------------------------------------------------------------------
# Field coercion helpers
# ---------------------------------------------------------------------------


def _pick(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data:
            return data[key]
    return None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _opt_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str)]


def _optional_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


# ---------------------------------------------------------------------------
# wiki.write_page
# ---------------------------------------------------------------------------


def write_wiki_page_with_options(
    project_path: str,
    rel_path: str,
    content: str,
    allow_overwrite: bool,
) -> dict[str, Any]:
    """Return only the ``AgentReference`` half of the write result."""
    output = _write_wiki_page_with_activity(project_path, rel_path, content, allow_overwrite)
    return _reference_from_output(output)


def write_wiki_page_verified(
    project_path: str,
    rel_path: str,
    content: str,
    allow_overwrite: bool,
) -> dict[str, Any]:
    """``VerifiedWikiWriteOutput`` — the shape the HTTP write route returns."""
    output = _write_wiki_page_with_activity(project_path, rel_path, content, allow_overwrite)
    return {
        "path": output["path"],
        "bytes": len(content.encode("utf-8")),
        "allowOverwrite": bool(allow_overwrite),
        "verified": True,
        "existedBefore": output["existedBefore"],
    }


@ingest_leases.project_mutation
def _write_wiki_page_with_activity(
    project_path: str,
    rel_path: str,
    content: str,
    allow_overwrite: bool,
) -> dict[str, Any]:
    with _WIKI_WRITE_LOCK:
        payload = content.encode("utf-8")
        if len(payload) > MAX_WRITE_PAGE_BYTES:
            raise ToolError("wiki.write_page content is too large")
        rel = _normalize_wiki_write_path(rel_path)
        path = _safe_project_join(project_path, rel)
        existed_before = path.is_file()
        # Bounded Undo snapshot for the desktop UI (never for the model).
        previous_content = _workspace_rollback_snapshot(path)
        # Reused from wiki_pages: ancestor containment, parent creation,
        # create-only/symlink refusal, atomic replace, read-back verify, rollback
        # and the "baseline" history entry taken before the replace.
        try:
            _write_page_bytes_verified(project_path, rel, content, allow_overwrite)
        except FileExistsError as err:
            raise ToolError(str(err)) from err
        except ValueError as err:
            raise ToolError(str(err)) from err
        except RuntimeError as err:
            raise ToolError(str(err)) from err
        except OSError as err:
            raise ToolError(f"Failed to replace wiki page: {err}") from err
        file_history.record_file_version(path, "agent", "wiki.write_page")
        return _wiki_write_output(rel, content, existed_before, previous_content)


def _wiki_write_output(
    rel: str,
    content: str,
    existed_before: bool,
    previous_content: str | None,
) -> dict[str, Any]:
    """serde layout of ``WikiWriteOutput`` (flattened reference + extras)."""
    output = _reference_from_output(
        {
            "title": _extract_markdown_title(content)
            or _path_stem(rel).replace("-", " ")
            or "Wiki page",
            "path": rel,
            "kind": "wiki",
            "snippet": _or_none(
                _trim_text(_collapse_markdown_preview(content), 500)
            ),
            "score": None,
            "knowledgeContext": None,
        }
    )
    output["existedBefore"] = existed_before
    if previous_content is not None:
        output["previousContent"] = previous_content
    return output


def _reference_from_output(output: Mapping[str, Any]) -> dict[str, Any]:
    snippet = output.get("snippet")
    score = output.get("score")
    knowledge_context = output.get("knowledgeContext")
    return reference(
        str(output.get("title") or ""),
        str(output.get("path") or ""),
        str(output.get("kind") or ""),
        snippet=snippet if isinstance(snippet, str) else None,
        score=float(score) if isinstance(score, int | float) else None,
        knowledge_context=knowledge_context if isinstance(knowledge_context, Mapping) else None,
    )


def _or_none(value: str) -> str | None:
    return value if value.strip() else None


def _path_stem(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name else name


def _extract_markdown_title(content: str) -> str | None:
    """First ``title:`` frontmatter-ish line or ``# heading`` in the first 80 lines."""
    for line in content.splitlines()[:80]:
        trimmed = line.strip()
        if trimmed.startswith("title:"):
            title = trimmed[len("title:") :].strip().strip('"').strip("'")
            if title:
                return title
        if trimmed.startswith("# "):
            heading = trimmed[2:].strip()
            if heading:
                return heading
    return None


def _collapse_markdown_preview(content: str) -> str:
    lines = [
        line
        for line in content.splitlines()
        if line.strip() and line.strip() != "---" and not line.strip().startswith("title:")
    ][:12]
    return " ".join(lines)


def _trim_text(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + "..."


# ---------------------------------------------------------------------------
# workspace.write_file / workspace.append_file
# ---------------------------------------------------------------------------


def write_workspace_file(
    project_path: str,
    rel_path: str,
    content: str,
) -> dict[str, Any]:
    if len(content.encode("utf-8")) > MAX_WORKSPACE_WRITE_BYTES:
        raise ToolError("workspace.write_file content is too large")
    rel, path = _resolve_workspace_write_target(project_path, rel_path, "workspace.write_file")
    if _is_symlink(path):
        raise ToolError("workspace.write_file refuses to overwrite a symlink")
    existed_before = path.is_file()
    previous_content = _workspace_rollback_snapshot(path)
    file_history.record_file_version(path, "baseline", "before.workspace.write_file")
    try:
        path.write_bytes(content.encode("utf-8"))
    except OSError as err:
        raise ToolError(f"workspace.write_file failed: {err}") from err
    file_history.record_file_version(path, "agent", "workspace.write_file")
    return _workspace_write_output(
        f"{AGENT_WORKSPACE_DIR}/{rel}",
        len(content.encode("utf-8")),
        existed_before,
        previous_content,
    )


def append_workspace_file(
    project_path: str,
    rel_path: str,
    content: str,
) -> dict[str, Any]:
    if len(content.encode("utf-8")) > MAX_WORKSPACE_WRITE_BYTES:
        raise ToolError("workspace.append_file content is too large")
    rel, path = _resolve_workspace_write_target(project_path, rel_path, "workspace.append_file")
    if _is_symlink(path):
        raise ToolError("workspace.append_file refuses to overwrite a symlink")
    existed_before = path.is_file()
    previous_content = _workspace_rollback_snapshot(path)
    file_history.record_file_version(path, "baseline", "before.workspace.append_file")
    try:
        with path.open("ab") as stream:
            stream.write(content.encode("utf-8"))
    except OSError as err:
        raise ToolError(f"workspace.append_file failed: {err}") from err
    file_history.record_file_version(path, "agent", "workspace.append_file")
    try:
        size = path.stat().st_size
    except OSError:
        size = len(content.encode("utf-8"))
    return _workspace_write_output(
        f"{AGENT_WORKSPACE_DIR}/{rel}", size, existed_before, previous_content
    )


def _workspace_write_output(
    path: str,
    size: int,
    existed_before: bool,
    previous_content: str | None,
) -> dict[str, Any]:
    output: dict[str, Any] = {
        "path": path,
        "bytes": size,
        "existedBefore": existed_before,
    }
    if previous_content is not None:
        output["previousContent"] = previous_content
    return output


def _resolve_workspace_write_target(
    project_path: str,
    rel_path: str,
    tool_name: str,
) -> tuple[str, Path]:
    rel = _normalize_workspace_write_path(rel_path, tool_name)
    project = Path(project_path)
    if not project.is_dir():
        raise ToolError(f"{tool_name} project directory is not available")
    workspace = agent_workspace_path(project)
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise ToolError(f"{tool_name} failed to create workspace: {err}") from err
    _ensure_project_bound_path(project_path, workspace)
    path = workspace / rel
    parent = path.parent
    _ensure_existing_ancestor_bound(project_path, parent)
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise ToolError(f"{tool_name} failed to create directory: {err}") from err
    _ensure_project_bound_path(project_path, parent)
    return rel, path


def _workspace_rollback_snapshot(path: Path) -> str | None:
    """Text snapshot bounded to 512 KiB; non-UTF-8 or oversized files opt out."""
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file() or stat.st_size > MAX_WORKSPACE_ROLLBACK_BYTES:
        return None
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# wiki.search
# ---------------------------------------------------------------------------


async def run_wiki_search(
    project_path: str,
    query: str,
    top_k: int,
    include_content: bool,
    embedding_config: Any | None,
) -> dict[str, Any]:
    query_embedding = await _resolve_query_embedding(query, embedding_config)
    from ..commands import search as search_cmd

    try:
        search = await search_cmd.search_project(
            project_path,
            {
                "query": query,
                "topK": top_k,
                "includeContent": include_content,
                "queryEmbedding": query_embedding,
            },
            vector_search=_lance_vector_search,
        )
    except (ValueError, RuntimeError) as err:
        raise ToolError(str(err)) from err

    try:
        context_index = await asyncio.to_thread(_build_knowledge_context_index, project_path)
    except Exception as err:  # noqa: BLE001 - graph context is a bounded enhancement
        # Retrieval must remain useful if optional graph enrichment fails.
        _LOG.warning("wiki.search graph context worker failed: %s", err)
        context_index = {}

    references: list[dict[str, Any]] = []
    raw_results = search.get("results")
    for item in raw_results if isinstance(raw_results, list) else []:
        if not isinstance(item, Mapping):
            continue
        result_path = str(item.get("path") or "")
        normalized_path = _normalize_rel_path(result_path)
        related = item.get("graphRelatedTo")
        related_list = [str(value) for value in related] if isinstance(related, list) else []
        knowledge_context = context_index.pop(normalized_path, None)
        if knowledge_context is not None and related_list:
            knowledge_context["relatedTo"] = list(related_list)
        _attach_latest_version(project_path, normalized_path, knowledge_context)
        raw_snippet = item.get("snippet")
        snippet = str(raw_snippet) if isinstance(raw_snippet, str) else ""
        raw_score = item.get("score")
        references.append(
            reference(
                str(item.get("title") or ""),
                result_path,
                "graph" if related_list else "wiki",
                snippet=_or_none(snippet),
                score=float(raw_score) if isinstance(raw_score, int | float) else 0.0,
                knowledge_context=knowledge_context,
            )
        )

    return {
        "mode": search.get("mode"),
        "tokenHits": _as_int(search.get("tokenHits")),
        "vectorHits": _as_int(search.get("vectorHits")),
        "graphHits": _as_int(search.get("graphHits")),
        "references": references,
    }


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _lance_vector_search(
    project_path: str,
    query_embedding: list[float],
    top_k: int,
) -> list[dict[str, Any]]:
    """Default vector backend, matching the HTTP search route."""
    from ..storage.lance import search_chunks

    return search_chunks(project_path, query_embedding, top_k)


async def _resolve_query_embedding(
    query: str,
    embedding_config: Any | None,
) -> list[float] | None:
    """Embed the query when embedding is enabled; degrade to keyword+graph.

    Mirrors ``search::resolve_query_embedding``: a disabled/incomplete config is
    not an error, a transport failure is logged and skipped, but an embedding
    that fails validation (empty / non-finite) is a hard error like Rust's
    ``?`` on ``validate_query_embedding``.
    """
    if embedding_config is None:
        return None
    from ..commands.page_embedding import (
        coerce_embedding_config,
        fetch_embedding_with_retry,
    )

    try:
        settings = coerce_embedding_config(embedding_config)
    except Exception as err:  # noqa: BLE001 - malformed config means "no embedding"
        _LOG.warning("[Search] embedding config is unusable: %s", err)
        return None
    if not settings.enabled or not settings.endpoint.strip() or not settings.model.strip():
        return None
    try:
        # Rust passes ``max_retries = 0`` here: a query embedding either works
        # or this request degrades to keyword+graph, it never auto-halves.
        # ``role="query"`` selects the model's asymmetric query encoding.
        vector = await fetch_embedding_with_retry(query, settings, 0, role="query")
    except Exception as err:  # noqa: BLE001 - optional stage-2 retrieval
        _LOG.warning("[Search] embedding disabled for this request: %s", err)
        return None
    if not vector:
        raise ToolError("queryEmbedding must not be empty")
    values = [float(value) for value in vector]
    if any(not _is_finite(value) for value in values):
        raise ToolError("queryEmbedding must contain only finite numbers")
    return values


def _is_finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


# ---------------------------------------------------------------------------
# wiki.read_page
# ---------------------------------------------------------------------------


def read_wiki_page(project_path: str, rel_path: str) -> str:
    rel = _normalize_rel_path(rel_path)
    if not _is_public_read_rel(rel) or not rel.lower().startswith("wiki/"):
        raise ToolError("wiki.read_page path must stay under wiki/")
    path = _safe_project_join(project_path, rel)
    try:
        stat = path.stat()
    except OSError as err:
        raise ToolError(f"Failed to read page metadata: {err}") from err
    if not path.is_file():
        raise ToolError("wiki.read_page path is not a file")
    if stat.st_size > MAX_READ_PAGE_BYTES:
        raise ToolError("wiki.read_page file is too large")
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as err:
        raise ToolError("Failed to read wiki page: stream did not contain valid UTF-8") from err
    except OSError as err:
        raise ToolError(f"Failed to read wiki page: {err}") from err


# ---------------------------------------------------------------------------
# graph.search / knowledge context
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _KnowledgePage:
    path: str
    title: str
    stem: str
    tags: list[str]
    links: list[str]
    matches_query: bool
    neighbors: list[str] = field(default_factory=list)


def _build_knowledge_context_index(project_path: str) -> dict[str, dict[str, Any]]:
    """One bounded graph/provenance index per tool invocation.

    Never call this once per result: large projects would otherwise turn top-k
    retrieval into top-k full filesystem scans.
    """
    return _build_knowledge_graph_snapshot(project_path, None)[1]


def _build_knowledge_graph_snapshot(
    project_path: str,
    query: str | None,
) -> tuple[list[_KnowledgePage], dict[str, dict[str, Any]]]:
    from ..commands import search as search_cmd

    wiki_root = Path(project_path) / "wiki"
    if not wiki_root.is_dir():
        return [], {}

    pages: list[_KnowledgePage] = []
    for path in _walk_files(wiki_root):
        if len(pages) >= MAX_GRAPH_SEARCH_FILES:
            continue
        # Rust compares the extension to "md" case-sensitively.
        if path.suffix != ".md":
            continue
        try:
            content = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = _relative_to_project(project_path, path)
        if _is_hidden_rel(rel):
            continue
        title = search_cmd.extract_title(content, path.name)
        matches_query = False
        if query is not None:
            haystack = f"{title} {rel} {content}".lower()
            matches_query = query in haystack or any(
                term in haystack for term in _graph_query_terms(query)
            )
        pages.append(
            _KnowledgePage(
                path=rel,
                title=title,
                stem=_path_stem(path.name),
                tags=_extract_frontmatter_list(content, "tags"),
                links=_extract_wikilinks(content),
                matches_query=matches_query,
            )
        )

    aliases: dict[str, str] = {}
    for page in pages:
        wiki_relative_path = (
            page.path[len("wiki/") :] if page.path.startswith("wiki/") else page.path
        )
        for alias in (page.stem, page.title, page.path, wiki_relative_path):
            aliases[_normalize_wiki_link(alias)] = page.path

    backlinks: dict[str, set[str]] = {}
    neighbors: dict[str, set[str]] = {}
    for page in pages:
        for link in page.links:
            target = aliases.get(_normalize_wiki_link(link))
            if target is None or target == page.path:
                continue
            backlinks.setdefault(target, set()).add(page.path)
            neighbors.setdefault(page.path, set()).add(target)
            neighbors.setdefault(target, set()).add(page.path)

    for page in pages:
        # Rust's BTreeSet iterates ascending; keep the same deterministic order.
        page.neighbors = sorted(neighbors.pop(page.path, set()))[
            :MAX_KNOWLEDGE_CONTEXT_ITEMS
        ]

    contexts: dict[str, dict[str, Any]] = {}
    for page in pages:
        outgoing_links = sorted(set(page.links))
        total_outgoing = len(outgoing_links)
        outgoing_links = outgoing_links[:MAX_KNOWLEDGE_CONTEXT_ITEMS]
        page_backlinks = sorted(backlinks.pop(page.path, set()))
        total_backlinks = len(page_backlinks)
        page_backlinks = page_backlinks[:MAX_KNOWLEDGE_CONTEXT_ITEMS]
        contexts[page.path] = _knowledge_context(
            tags=page.tags[:MAX_KNOWLEDGE_CONTEXT_ITEMS],
            outgoing_links=outgoing_links,
            backlinks=page_backlinks,
            link_count=total_outgoing + total_backlinks,
        )
    return pages, contexts


def _knowledge_context(
    *,
    related_to: Sequence[str] = (),
    tags: Sequence[str] = (),
    outgoing_links: Sequence[str] = (),
    backlinks: Sequence[str] = (),
    link_count: int = 0,
) -> dict[str, Any]:
    """serde layout of ``AgentKnowledgeContext``: empty lists are omitted."""
    context: dict[str, Any] = {}
    if related_to:
        context["relatedTo"] = list(related_to)
    if tags:
        context["tags"] = list(tags)
    if outgoing_links:
        context["outgoingLinks"] = list(outgoing_links)
    if backlinks:
        context["backlinks"] = list(backlinks)
    context["linkCount"] = link_count
    return context


def _attach_latest_version(
    project_path: str,
    relative_path: str,
    context: dict[str, Any] | None,
) -> None:
    if context is None:
        return
    latest = file_history.latest_file_version(Path(project_path) / relative_path)
    if latest is not None:
        timestamp, author, tool = latest
        context["latestVersion"] = {
            "timestamp": timestamp,
            "author": author,
            "tool": tool,
        }


def _normalize_wiki_link(value: str) -> str:
    normalized = value.split("#", 1)[0].strip()
    # Rust's ``trim_end_matches(".md")`` removes repeated suffixes.
    while normalized.endswith(".md"):
        normalized = normalized[: -len(".md")]
    return normalized.replace("\\", "/").lower().replace(" ", "-")


def _graph_query_terms(query: str) -> list[str]:
    terms: list[str] = []
    for raw in _split_on(
        query, lambda ch: ch.isspace() or ch in _GRAPH_QUERY_SEPARATORS
    ):
        term = raw.strip()
        if term:
            terms.append(term)
    return terms


def _split_on(text: str, predicate: Any) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    for ch in text:
        if predicate(ch):
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _extract_wikilinks(content: str) -> list[str]:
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
    return links


def _extract_frontmatter_list(content: str, key: str) -> list[str]:
    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return []
    rest = normalized[len("---\n") :]
    end = rest.find("\n---")
    if end < 0:
        return []
    prefix = f"{key}:"
    lines = rest[:end].split("\n")
    for index, line in enumerate(lines):
        trimmed = line.strip()
        if not trimmed.startswith(prefix):
            continue
        inline = trimmed[len(prefix) :].strip()
        if inline.startswith("[") and inline.endswith("]") and len(inline) >= 2:
            items = [
                item.strip().strip("'\"").strip()
                for item in inline[1:-1].split(",")
            ]
            return [item for item in items if item]
        values: list[str] = []
        for next_line in lines[index + 1 :]:
            item = next_line.strip()
            if not item.startswith("-"):
                break
            cleaned = item[1:].strip().strip("'\"").strip()
            if cleaned:
                values.append(cleaned)
        return values
    return []


def search_graph(project_path: str, query: str, top_k: int) -> list[dict[str, Any]]:
    normalized_query = query.strip().lower()
    if not normalized_query:
        return []
    pages, context_index = _build_knowledge_graph_snapshot(project_path, normalized_query)
    seed_paths = {page.path for page in pages if page.matches_query}
    if not seed_paths:
        return []

    references: list[dict[str, Any]] = []
    for page in pages:
        page_context = context_index.get(page.path)
        if page_context is None:
            continue
        link_count = page_context["linkCount"]
        connected_to_seed = any(neighbor in seed_paths for neighbor in page.neighbors)
        if not page.matches_query and not connected_to_seed:
            continue
        relation = "matched entity" if page.matches_query else "direct neighbor"
        knowledge_context = context_index.pop(page.path)
        _attach_latest_version(project_path, page.path, knowledge_context)
        references.append(
            reference(
                page.title,
                page.path,
                "graph",
                snippet=f"{relation}; {link_count} related link(s)",
                score=(10_000.0 if page.matches_query else 5_000.0) + link_count,
                knowledge_context=knowledge_context,
            )
        )

    references.sort(key=lambda item: (-item["score"], item["path"]))
    return references[: _clamp_top_k(top_k)]


# ---------------------------------------------------------------------------
# source.search
# ---------------------------------------------------------------------------


def search_sources(project_path: str, query: str, top_k: int) -> list[dict[str, Any]]:
    trimmed = query.strip()
    if not trimmed:
        raise ToolError("source.search query is required")
    root = Path(project_path) / "raw" / "sources"
    if not root.exists():
        return []
    lower_query = trimmed.lower()
    query_terms = _source_query_terms(lower_query)
    limit = _clamp_top_k(top_k)
    references: list[dict[str, Any]] = []
    seen_files = 0
    for path in _walk_files(root):
        rel = _relative_to_project(project_path, path)
        if _is_hidden_rel(rel):
            continue
        seen_files += 1
        if seen_files > MAX_SOURCE_SEARCH_FILES:
            _LOG.warning(
                "[Agent] source.search stopped after %s files in %s",
                MAX_SOURCE_SEARCH_FILES,
                project_path,
            )
            break
        extension = path.suffix.lower().lstrip(".") if path.suffix else ""
        if not extension:
            continue
        if extension in _TEXT_SOURCE_EXTENSIONS:
            try:
                content = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        elif extension in _BINARY_SOURCE_EXTENSIONS:
            cached = read_preprocessed_cache(path)
            if cached is None:
                continue
            content = cached
        else:
            continue
        lower = content.lower()
        matched_index = -1
        for term in [lower_query, *query_terms]:
            index = lower.find(term)
            if index >= 0:
                matched_index = index
                break
        if matched_index < 0:
            continue
        references.append(
            reference(
                path.name or rel,
                rel,
                "source",
                snippet=_snippet_around(content, matched_index, MAX_SOURCE_SNIPPET_CHARS),
            )
        )
        if len(references) >= limit:
            break
    return references


def _source_query_terms(query: str) -> list[str]:
    terms: list[str] = []
    for raw in _split_on(
        query, lambda ch: ch.isspace() or ch in _SOURCE_QUERY_SEPARATORS
    ):
        term = raw.strip()
        if len(term) < 2:
            continue
        if term in _SOURCE_TERM_STOPWORDS:
            continue
        terms.append(term)
    return terms


def _snippet_around(content: str, char_index: int, max_chars: int) -> str:
    char_count = len(content)
    start = max(0, min(char_index, char_count) - max_chars // 2)
    snippet = content[start : start + max_chars]
    if start > 0:
        snippet = "..." + snippet
    if char_count > start + max_chars:
        snippet = snippet + "..."
    return " ".join(snippet.split())


# ---------------------------------------------------------------------------
# shell.exec
# ---------------------------------------------------------------------------


async def run_shell_exec(project_path: str, command: str, timeout_secs: int) -> dict[str, Any]:
    """Run an approved command in ``agent-workspace`` (blocking work in a thread)."""
    return await asyncio.to_thread(
        _run_shell_exec_sync, project_path, command, int(timeout_secs)
    )


def _run_shell_exec_sync(project_path: str, command: str, timeout_secs: int) -> dict[str, Any]:
    command = command.strip()
    if not command:
        raise ToolError("shell.exec command is empty")
    if len(command) > MAX_SHELL_COMMAND_CHARS:
        raise ToolError("shell.exec command is too long")
    cwd = Path(project_path)
    if not cwd.is_dir():
        raise ToolError("shell.exec project directory is not available")
    workspace = agent_workspace_path(cwd)
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise ToolError(f"shell.exec failed to create {AGENT_WORKSPACE_DIR}: {err}") from err
    _ensure_project_bound_path(project_path, workspace)
    before_files = _snapshot_workspace_files(workspace)

    argv, spawn_kwargs = _shell_invocation(command)
    env = _sanitized_shell_env(project_path, workspace)
    try:
        process: subprocess.Popen[Any] = subprocess.Popen(  # noqa: S603 - approved skill flow
            argv,
            cwd=str(workspace),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **spawn_kwargs,
        )
    except OSError as err:
        raise ToolError(f"shell.exec failed to start: {err}") from err

    if process.stdout is None:
        raise ToolError("shell.exec failed to capture stdout")
    if process.stderr is None:
        raise ToolError("shell.exec failed to capture stderr")

    stdout_box: list[str] = []
    stderr_box: list[str] = []
    stdout_thread = threading.Thread(
        target=_collect_output,
        args=(process.stdout, MAX_SHELL_OUTPUT_CHARS, stdout_box),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_collect_output,
        args=(process.stderr, MAX_SHELL_OUTPUT_CHARS, stderr_box),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()

    exit_code: int | None
    timed_out = False
    timeout_message: str | None = None
    try:
        exit_code = process.wait(timeout=timeout_secs)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        process.wait()
        exit_code = None
        timed_out = True
        timeout_message = f"Command timed out after {timeout_secs}s"

    stdout = _drain_output(stdout_thread, stdout_box, "stdout")
    stderr = _drain_output(stderr_thread, stderr_box, "stderr")
    if timeout_message is not None:
        if stderr:
            stderr += "\n"
        stderr += timeout_message

    generated_files = _changed_workspace_files(workspace, before_files)
    for output in generated_files:
        relative = output["path"][len(f"{AGENT_WORKSPACE_DIR}/") :]
        file_history.record_file_version(workspace / relative, "agent", "shell.exec")

    return {
        "command": command,
        "exitCode": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "timedOut": timed_out,
        "generatedFiles": generated_files,
    }


def _collect_output(reader: Any, max_chars: int, sink: list[str]) -> None:
    try:
        sink.append(_read_limited_output(reader, max_chars))
    finally:
        with contextlib.suppress(OSError):
            reader.close()


def _read_limited_output(reader: Any, max_chars: int) -> str:
    """Drain a pipe while keeping at most ``max_chars * 4`` bytes (Rust parity)."""
    max_bytes = max_chars * 4
    kept = bytearray()
    while True:
        try:
            chunk = reader.read(8192)
        except (OSError, ValueError):
            break
        if not chunk:
            break
        if len(kept) < max_bytes:
            kept.extend(chunk[: max_bytes - len(kept)])
    text = bytes(kept).decode("utf-8", errors="replace")
    if len(text) > max_chars:
        text = _trim_text(text, max_chars)
    return text


def _drain_output(thread: threading.Thread, sink: list[str], label: str) -> str:
    thread.join(SHELL_OUTPUT_DRAIN_TIMEOUT_SECS)
    if thread.is_alive() or not sink:
        return f"[{label} output was still open after command exit and was truncated]"
    return sink[0]


def _shell_invocation(command: str) -> tuple[list[str], dict[str, Any]]:
    if os.name == "nt":
        shell = _windows_comspec()
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
        return [shell, "/C", command], {"creationflags": flags}
    return ["/bin/sh", "-c", command], {"start_new_session": True}


def _windows_comspec() -> str:
    # Windows environment lookups are case-insensitive; try the canonical spelling
    # first so the value matches what Rust reads through ``std::env::var_os``.
    for key in ("ComSpec", "COMSPEC"):
        value = os.environ.get(key)
        if value:
            return value
    return "cmd"


def _kill_process_tree(process: subprocess.Popen[Any]) -> None:
    """Kill the shell *and* its children; a plain kill leaves grandchildren."""
    if os.name == "nt":
        try:
            subprocess.run(  # noqa: S603, S607 - fixed taskkill invocation
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except OSError:
            pass
        with contextlib.suppress(OSError):
            process.kill()
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, AttributeError):
        with contextlib.suppress(OSError):
            process.kill()


def _sanitized_shell_env(project_path: str, workspace: Path) -> dict[str, str]:
    """Environment minimization, not an OS sandbox.

    ``shell.exec`` is only reachable after an exact user approval in the Agent
    runtime, and approved commands can still access the user's normal filesystem
    through the shell. Keep generated artifacts in ``LLM_WIKI_AGENT_WORKSPACE``,
    but do not imply stronger process isolation here without a real sandbox.
    """
    env: dict[str, str] = {}
    keys = ["PATH", "LANG", "LC_ALL", "LC_CTYPE"]
    if os.name == "nt":
        keys += [
            "ComSpec",
            "SystemRoot",
            "WINDIR",
            "PATHEXT",
            "USERPROFILE",
            "USERNAME",
            "HOMEDRIVE",
            "HOMEPATH",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "ProgramData",
        ]
    else:
        keys += [
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
            "TMPDIR",
            "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME",
            "XDG_DATA_HOME",
        ]
    for key in keys:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["LLM_WIKI_PROJECT"] = project_path
    env["LLM_WIKI_PROJECT_PATH"] = project_path
    env["LLM_WIKI_AGENT_WORKSPACE"] = str(workspace)
    return env


# (len, mtime_ns, bounded content signature)
_FileSnapshot = tuple[int, int | None, str | None]


def _snapshot_workspace_files(workspace: Path) -> dict[str, _FileSnapshot]:
    files: dict[str, _FileSnapshot] = {}
    for path in _walk_files(workspace):
        rel = _forward_relative(workspace, path)
        if rel is None:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        files[rel] = (
            stat.st_size,
            stat.st_mtime_ns,
            _workspace_file_content_hash(path, stat.st_size),
        )
    return files


def _workspace_file_content_hash(path: Path, size: int) -> str | None:
    # Shell-generated artifacts can be rewritten faster than some filesystems
    # update mtimes, especially on Windows/external/network volumes. A bounded
    # content signature prevents same-size rewrites from disappearing from the
    # generated-output list without turning every shell command into an
    # unbounded full-workspace read.
    full_hash_limit_bytes = 8 * 1024 * 1024
    edge_sample_bytes = 64 * 1024
    try:
        with path.open("rb") as stream:
            hasher = hashlib.blake2b(digest_size=16)
            hasher.update(str(size).encode("ascii"))
            if size <= full_hash_limit_bytes:
                hasher.update(stream.read())
            else:
                hasher.update(stream.read(edge_sample_bytes))
                stream.seek(size - edge_sample_bytes)
                hasher.update(stream.read(edge_sample_bytes))
    except OSError:
        return None
    return hasher.hexdigest()


def _changed_workspace_files(
    workspace: Path,
    before: Mapping[str, _FileSnapshot],
) -> list[dict[str, Any]]:
    after = _snapshot_workspace_files(workspace)
    changed: list[dict[str, Any]] = []
    for rel in sorted(after):
        snapshot = after[rel]
        if before.get(rel) == snapshot:
            continue
        changed.append(
            _workspace_write_output(
                f"{AGENT_WORKSPACE_DIR}/{rel}",
                snapshot[0],
                rel in before,
                None,
            )
        )
        if len(changed) >= MAX_SHELL_GENERATED_FILES:
            break
    return changed


# ---------------------------------------------------------------------------
# web.search
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _WebSearchItem:
    title: str
    url: str
    snippet: str


async def run_web_search(
    query: str,
    config: WebSearchConfig | None,
    top_k: int,
) -> list[dict[str, Any]]:
    trimmed = query.strip()
    if not trimmed:
        return []
    if config is None:
        raise ToolError(
            "Web search is enabled for this turn but no search provider is configured."
        )
    resolved = config.resolved()
    provider = resolved.provider.strip().lower()
    if not provider or provider == "none":
        raise ToolError("Web search provider is not configured.")
    max_results = _web_search_result_limit(provider, top_k)
    async with _http_client(WEB_SEARCH_TIMEOUT_SECS) as client:
        if provider == "firecrawl":
            raw = await _firecrawl_search(client, trimmed, resolved, max_results)
        elif provider == "searxng":
            raw = await _searxng_search(client, trimmed, resolved, max_results)
        elif provider == "tavily":
            raw = await _tavily_search(client, trimmed, resolved, max_results)
        elif provider == "ollama":
            raw = await _ollama_search(client, trimmed, resolved, max_results)
        elif provider == "brave":
            raw = await _brave_search(client, trimmed, resolved, max_results)
        elif provider == "bocha":
            raw = await _bocha_search(client, trimmed, resolved, max_results)
        elif provider == "serpapi":
            raw = await _serpapi_search(client, trimmed, resolved, max_results)
        else:
            raise ToolError(
                f"Web search provider '{provider}' is not supported by the Rust Agent yet"
            )
    return _web_items_to_references(raw, max_results)


def _http_client(timeout_secs: int) -> httpx.AsyncClient:
    """One client per request; system proxies apply exactly like reqwest."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(float(timeout_secs)),
        trust_env=True,
        follow_redirects=True,
    )


def _web_search_result_limit(provider: str, requested: int) -> int:
    # Bocha documents a 1-50 range. Existing providers retain the historical
    # 20-result ceiling so adding Bocha cannot increase their request cost.
    provider_max = 50 if provider == "bocha" else 20
    return max(1, min(requested, provider_max))


async def _firecrawl_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    override = config.provider_configs.get("firecrawl")
    base = (
        _non_empty(override.base_url if override is not None else None)
        or "https://api.firecrawl.dev"
    ).rstrip("/")
    headers = {"Accept": "application/json"}
    api_key = _non_empty(override.api_key if override is not None else None)
    if api_key is not None:
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    try:
        response = await client.post(
            f"{base}/v2/search",
            headers=headers,
            json={"query": query, "limit": max_results},
        )
        text = response.text
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching Firecrawl Search: {err}") from err
    parsed = _parse_json(text, "Firecrawl search")
    success = parsed.get("success") if isinstance(parsed, Mapping) else None
    if not response.is_success or success is False:
        error = parsed.get("error") if isinstance(parsed, Mapping) else None
        message = (
            _friendly_firecrawl_error(error)
            if isinstance(error, str)
            else f"Firecrawl search failed ({_status_text(response)})"
        )
        raise ToolError(message)
    items = _extract_web_items(parsed, ["data", "results"])
    return [_normalize_web_result(item) for item in items]


async def _searxng_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    base = _non_empty(config.sear_xng_url)
    if base is None:
        raise ToolError("SearXNG URL is required for web.search")
    url = _normalize_searxng_url(base)
    categories = config.sear_xng_categories or ["general"]
    url += (
        f"?q={_url_encode(query)}&format=json"
        f"&categories={_url_encode(','.join(categories))}"
    )
    try:
        response = await client.get(url, headers={"Accept": "application/json"})
        text = response.text
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching SearXNG: {err}") from err
    if not response.is_success:
        raise ToolError(
            f"SearXNG search failed ({_status_text(response)}): "
            f"{_trim_text(text, ERROR_TEXT_PREVIEW_CHARS)}"
        )
    parsed = _parse_json(text, "SearXNG")
    results = parsed.get("results") if isinstance(parsed, Mapping) else None
    items = results if isinstance(results, list) else []
    return [_normalize_web_result(item) for item in items[:max_results]]


async def _tavily_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    key = _required_api_key(config, "Tavily")
    body = {
        "api_key": key,
        "query": query,
        "max_results": max_results,
        "search_depth": "advanced",
        "include_answer": False,
    }
    try:
        response = await client.post("https://api.tavily.com/search", json=body)
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching Tavily: {err}") from err
    return await _parse_web_json_response(
        response,
        "Tavily",
        lambda value: [
            _normalize_web_result(item) for item in _list_at(value, "results")
        ],
    )


async def _ollama_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    key = _required_api_key(config, "Ollama")
    base = (_non_empty(config.ollama_url) or "https://ollama.com").strip().rstrip("/")
    try:
        response = await client.post(
            f"{base}/api/web_search",
            headers={"Accept": "application/json", "Authorization": f"Bearer {key}"},
            json={"query": query, "max_results": max_results},
        )
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching Ollama Web Search: {err}") from err
    return await _parse_web_json_response(
        response,
        "Ollama Web Search",
        lambda value: [
            _normalize_web_result(item) for item in _list_at(value, "results")
        ],
    )


async def _brave_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    key = _required_api_key(config, "Brave")
    url = (
        "https://api.search.brave.com/res/v1/web/search"
        f"?q={_url_encode(query)}&count={min(max_results, 20)}"
    )
    try:
        response = await client.get(
            url,
            headers={"Accept": "application/json", "X-Subscription-Token": key},
        )
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching Brave Search: {err}") from err

    def parse(value: Mapping[str, Any]) -> list[_WebSearchItem]:
        web = value.get("web")
        results = web.get("results") if isinstance(web, Mapping) else None
        items = results if isinstance(results, list) else []
        return [_normalize_web_result(item) for item in items]

    return await _parse_web_json_response(response, "Brave Search", parse)


async def _bocha_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    key = _required_api_key(config, "Bocha")
    body = {
        "query": query,
        "freshness": "noLimit",
        "summary": True,
        "count": max(1, min(max_results, 50)),
    }
    try:
        response = await client.post(
            "https://api.bocha.cn/v1/web-search",
            headers={"Accept": "application/json", "Authorization": f"Bearer {key}"},
            json=body,
        )
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching Bocha Search: {err}") from err
    return await _parse_web_json_response(response, "Bocha Search", _parse_bocha_results)


def _parse_bocha_results(value: Mapping[str, Any]) -> list[_WebSearchItem]:
    data = value.get("data")
    web_pages = data.get("webPages") if isinstance(data, Mapping) else None
    pages = web_pages.get("value") if isinstance(web_pages, Mapping) else None
    items = pages if isinstance(pages, list) else []
    results: list[_WebSearchItem] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        name = item.get("name")
        url = item.get("url")
        summary = item.get("summary")
        snippet = item.get("snippet")
        results.append(
            _WebSearchItem(
                title=name if isinstance(name, str) else "Untitled",
                url=url if isinstance(url, str) else "",
                snippet=(
                    summary
                    if isinstance(summary, str)
                    else snippet
                    if isinstance(snippet, str)
                    else ""
                ),
            )
        )
    return results


async def _serpapi_search(
    client: httpx.AsyncClient,
    query: str,
    config: WebSearchConfig,
    max_results: int,
) -> list[_WebSearchItem]:
    key = _required_api_key(config, "SerpApi")
    engine = config.serp_api_engine or "google"
    url = (
        f"https://serpapi.com/search?engine={_url_encode(engine)}"
        f"&q={_url_encode(query)}&api_key={_url_encode(key)}&num={max_results}"
    )
    try:
        response = await client.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as err:
        raise ToolError(f"Network error reaching SerpApi: {err}") from err

    def parse(value: Mapping[str, Any]) -> list[_WebSearchItem]:
        for key_name in (
            "organic_results",
            "news_results",
            "images_results",
            "video_results",
            "videos_results",
            "shopping_results",
        ):
            items = value.get(key_name)
            if isinstance(items, list):
                return [_normalize_web_result(item) for item in items]
        return []

    return await _parse_web_json_response(response, "SerpApi", parse)


async def _parse_web_json_response(
    response: httpx.Response,
    provider: str,
    parse: Any,
) -> list[_WebSearchItem]:
    text = response.text
    if not response.is_success:
        raise ToolError(
            f"{provider} search failed ({_status_text(response)}): "
            f"{_trim_text(text, ERROR_TEXT_PREVIEW_CHARS)}"
        )
    value = _parse_json(text, provider)
    error = value.get("error") if isinstance(value, Mapping) else None
    if isinstance(error, str):
        raise ToolError(f"{provider} search failed: {error}")
    if isinstance(value, Mapping):
        payload_error = _provider_payload_error(provider, value)
        if payload_error is not None:
            raise ToolError(payload_error)
    return parse(value)


def _provider_payload_error(provider: str, value: Mapping[str, Any]) -> str | None:
    if provider == "Bocha Search":
        raw_code = value.get("code")
        code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
        if code != 200:
            raw_message = value.get("msg")
            message = (
                raw_message
                if isinstance(raw_message, str) and raw_message.strip()
                else "unknown API error"
            )
            return f"{provider} failed (code {code if code is not None else 0}): {message}"
    if provider == "Brave Search" and value.get("web") is None:
        message = value.get("message")
        if isinstance(message, str):
            return f"{provider} search failed: {message}"
    return None


def _web_items_to_references(
    raw: Sequence[_WebSearchItem],
    max_results: int,
) -> list[dict[str, Any]]:
    references: list[dict[str, Any]] = []
    for item in raw[:max_results]:
        if not item.url.strip():
            continue
        references.append(
            reference(item.title, item.url, "web", snippet=_or_none(item.snippet))
        )
    return references


def _normalize_web_result(value: Any) -> _WebSearchItem:
    if not isinstance(value, Mapping):
        return _WebSearchItem("Untitled", "", "")
    metadata = value.get("metadata")
    meta: Mapping[str, Any] = metadata if isinstance(metadata, Mapping) else {}

    def pick_str(*candidates: Any) -> str:
        for candidate in candidates:
            if isinstance(candidate, str):
                return candidate
        return ""

    title = pick_str(value.get("title"), meta.get("title")) or "Untitled"
    url = pick_str(
        value.get("url"),
        value.get("link"),
        meta.get("sourceURL"),
        meta.get("url"),
        value.get("original"),
        value.get("thumbnail"),
    )
    snippet = pick_str(
        value.get("snippet"),
        value.get("content"),
        value.get("description"),
        meta.get("description"),
        value.get("summary"),
        value.get("markdown"),
    )
    return _WebSearchItem(title, url, snippet)


def _extract_web_items(value: Any, keys: Sequence[str]) -> list[Any]:
    if not isinstance(value, Mapping):
        return []
    for key in keys:
        candidate = value.get(key)
        if isinstance(candidate, list):
            return candidate
        if isinstance(candidate, Mapping):
            for nested_key in ("web", "results", "items"):
                nested = candidate.get(nested_key)
                if isinstance(nested, list):
                    return nested
    return []


def _list_at(value: Mapping[str, Any], key: str) -> list[Any]:
    items = value.get(key)
    return items if isinstance(items, list) else []


def _required_api_key(config: WebSearchConfig, provider: str) -> str:
    key = config.api_key.strip()
    if not key:
        raise ToolError(f"{provider} web.search requires an API key in Settings.")
    return key


def _normalize_searxng_url(value: str) -> str:
    trimmed = value.strip().rstrip("/")
    if not trimmed:
        raise ToolError("SearXNG URL is required")
    url = (
        trimmed
        if trimmed.startswith(("http://", "https://"))
        else f"https://{trimmed}"
    )
    if not url.endswith("/search"):
        url += "/search"
    return url


def _friendly_firecrawl_error(error: str) -> str:
    if "ip address looks suspicious" in error.lower():
        return (
            "Firecrawl Search rejected this IP for key-free access. Add a Firecrawl API "
            "key in Settings or choose another Web Search provider."
        )
    return f"Firecrawl search failed: {error}"


def _url_encode(value: str) -> str:
    """Rust ``url_encode``: unreserved characters stay, space becomes ``+``."""
    out: list[str] = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        if char.isascii() and (char.isalnum() or char in "-_.~"):
            out.append(char)
        elif byte == 0x20:
            out.append("+")
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def _status_text(response: httpx.Response) -> str:
    """reqwest renders ``404 Not Found``; keep the same user-facing shape."""
    phrase = response.reason_phrase or ""
    return f"{response.status_code} {phrase}".strip()


def _parse_json(text: str, label: str) -> Any:
    """``serde_json::from_str::<Value>`` — any JSON value is accepted."""
    try:
        return json.loads(text)
    except ValueError as err:
        raise ToolError(
            f"{label} returned invalid JSON: {_trim_text(text, ERROR_TEXT_PREVIEW_CHARS)}"
        ) from err


# ---------------------------------------------------------------------------
# anytxt.search
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _AnyTxtItem:
    fid: str
    title: str
    path: str
    snippet: str


async def run_anytxt_search(
    query: str,
    config: AnyTxtConfig | None,
    top_k: int,
) -> list[dict[str, Any]]:
    trimmed = query.strip()
    if not trimmed:
        return []
    cfg = config if config is not None else AnyTxtConfig()
    if cfg.enabled is False:
        return []
    endpoint = _non_empty(cfg.endpoint) or DEFAULT_ANYTXT_ENDPOINT
    endpoint = _normalize_anytxt_endpoint(endpoint.strip().rstrip("/"))
    limit = max(1, min(top_k, 100))
    configured_limit = cfg.limit if cfg.limit is not None else DEFAULT_ANYTXT_LIMIT
    limit = min(limit, max(1, min(configured_limit, 100)))
    # AnyTXT has its own query syntax. The caller may already have rewritten
    # natural language into keyword form, so do not run the source-search
    # tokenizer here; pass the pattern through unchanged.
    pattern = trimmed
    filter_dir = cfg.filter_dir or ""
    filter_ext = _non_empty(cfg.filter_ext) or "*"
    params: dict[str, Any] = {
        "pattern": pattern,
        "filterExt": filter_ext,
        "lastModifyBegin": 0,
        "lastModifyEnd": ANYTXT_LAST_MODIFY_END,
        "limit": str(limit),
        "offset": 0,
        "order": 0,
    }
    if filter_dir.strip():
        params["filterDir"] = filter_dir

    async with _http_client(WEB_SEARCH_TIMEOUT_SECS) as client:
        try:
            response = await client.post(
                endpoint,
                headers={"Accept": "application/json"},
                json={
                    "id": 1,
                    "jsonrpc": "2.0",
                    "method": "ATRpcServer.Searcher.V1.GetResult",
                    "params": {"input": params},
                },
            )
            text = response.text
        except httpx.HTTPError as err:
            raise ToolError(
                "AnyTXT search failed. Check that ATGUI.exe or the AnyTXT service is "
                f"running at {endpoint}: {err}"
            ) from err

        if not response.is_success:
            raise ToolError(
                f"AnyTXT HTTP {_status_text(response)}: "
                f"{_trim_text(text, ERROR_TEXT_PREVIEW_CHARS)}"
            )
        value = _parse_json(text, "AnyTXT")
        if isinstance(value, Mapping) and "error" in value:
            raise ToolError(
                f"AnyTXT error: {_trim_text(json.dumps(value['error']), ERROR_TEXT_PREVIEW_CHARS)}"
            )

        references: list[dict[str, Any]] = []
        for item in _extract_anytxt_items(value)[:limit]:
            fragment = ""
            if item.fid.strip():
                try:
                    fragment = await _get_anytxt_fragment(client, endpoint, item.fid, pattern)
                except ToolError:
                    fragment = ""
            snippet_source = fragment if fragment.strip() else item.snippet
            references.append(
                reference(
                    item.title,
                    _file_url_for_path(item.path),
                    "anytxt",
                    snippet=_or_none(_trim_text(snippet_source, ANYTXT_SNIPPET_CHARS)),
                )
            )
        return references


async def _get_anytxt_fragment(
    client: httpx.AsyncClient,
    endpoint: str,
    fid: str,
    pattern: str,
) -> str:
    try:
        response = await client.post(
            endpoint,
            headers={"Accept": "application/json"},
            json={
                "id": 2,
                "jsonrpc": "2.0",
                "method": "ATRpcServer.Searcher.V1.GetFragment",
                "params": {"input": {"fid": fid, "pattern": pattern}},
            },
        )
        text = response.text
    except httpx.HTTPError as err:
        raise ToolError(f"AnyTXT fragment failed: {err}") from err
    if not response.is_success:
        raise ToolError(
            f"AnyTXT fragment HTTP {_status_text(response)}: "
            f"{_trim_text(text, ERROR_TEXT_PREVIEW_CHARS)}"
        )
    value = _parse_json(text, "AnyTXT fragment")
    if isinstance(value, Mapping) and "error" in value:
        raise ToolError(
            "AnyTXT fragment error: "
            f"{_trim_text(json.dumps(value['error']), ERROR_TEXT_PREVIEW_CHARS)}"
        )
    return _extract_anytxt_fragment_text(value.get("result"))


def _extract_anytxt_fragment_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_extract_anytxt_fragment_text(item) for item in value]
        return "\n\n".join(part for part in parts if part.strip())
    if not isinstance(value, Mapping):
        return ""
    for key in ("text", "fragment", "content", "snippet", "html"):
        text = value.get(key)
        if isinstance(text, str):
            return text
    for key in ("output", "result", "data", "fragments", "items", "list"):
        if key in value:
            text = _extract_anytxt_fragment_text(value[key])
            if text.strip():
                return text
    return ""


_ANYTXT_ARRAY_PATHS: tuple[tuple[str, ...], ...] = (
    (),
    ("items",),
    ("files",),
    ("results",),
    ("list",),
    ("value",),
    ("data",),
    ("output",),
    ("output", "items"),
    ("output", "files"),
    ("output", "results"),
    ("output", "list"),
    ("output", "value"),
    ("output", "data"),
    ("data", "items"),
    ("data", "files"),
    ("data", "results"),
    ("data", "list"),
    ("data", "value"),
    ("data", "output"),
    ("data", "output", "items"),
    ("data", "output", "files"),
    ("data", "output", "results"),
    ("data", "output", "list"),
    ("data", "output", "value"),
)
_ANYTXT_FIELD_PATHS: tuple[tuple[str, ...], ...] = (
    ("field",),
    ("fields",),
    ("output", "field"),
    ("output", "fields"),
    ("data", "field"),
    ("data", "fields"),
    ("data", "output", "field"),
    ("data", "output", "fields"),
)


def _extract_anytxt_items(value: Any) -> list[_AnyTxtItem]:
    # Rust: ``value.get("result").unwrap_or(value)`` — a non-object "result"
    # makes every path probe fail instead of falling back to the envelope.
    if isinstance(value, Mapping) and "result" in value:
        root: Any = value["result"]
    else:
        root = value
    candidates = _first_anytxt_array(root, _ANYTXT_ARRAY_PATHS)
    fields = _first_anytxt_fields(root, _ANYTXT_FIELD_PATHS)
    items: list[_AnyTxtItem] = []
    for candidate in candidates:
        record = _normalize_anytxt_record(candidate, fields)
        fid = _string_field(record, ("fid", "id", "fileId", "file_id"))
        raw_path = _string_field(
            record,
            (
                "path",
                "file",
                "filePath",
                "file_path",
                "fullPath",
                "full_path",
                "filename",
                "fileName",
                "name",
            ),
        )
        path = f"anytxt://{fid}" if not raw_path and fid else raw_path
        title = _string_field(record, ("title", "name", "fileName", "filename")).strip()
        if not title:
            file_name = _path_file_name(path)
            title = file_name.strip() if file_name and file_name.strip() else "AnyTXT result"
        snippet = _string_field(
            record,
            (
                "snippet",
                "fragment",
                "content",
                "contents",
                "text",
                "summary",
                "highlight",
                "hitText",
                "hit_text",
            ),
        )
        if not path and not snippet:
            continue
        items.append(_AnyTxtItem(fid=fid, title=title, path=path, snippet=snippet))
    return items


def _first_anytxt_array(
    value: Any,
    paths: Sequence[tuple[str, ...]],
) -> list[Any]:
    for path in paths:
        candidate = _value_at_path(value, path)
        if isinstance(candidate, list):
            return candidate
    return []


def _first_anytxt_fields(
    value: Any,
    paths: Sequence[tuple[str, ...]],
) -> list[str]:
    for path in paths:
        candidate = _value_at_path(value, path)
        if not isinstance(candidate, list):
            continue
        fields = [item for item in candidate if isinstance(item, str)]
        if fields:
            return fields
    return []


def _value_at_path(value: Any, path: Sequence[str]) -> Any:
    current: Any = value
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _normalize_anytxt_record(item: Any, fields: Sequence[str]) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    if isinstance(item, list) and fields:
        return {key: item[index] for index, key in enumerate(fields) if index < len(item)}
    return {"text": item}


def _string_field(record: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        if key not in record:
            continue
        value = record[key]
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    return ""


def _normalize_anytxt_endpoint(value: str) -> str:
    if value.startswith(("http://", "https://")):
        return value
    return f"http://{value}"


def _file_url_for_path(path: str) -> str:
    """``external_search::file_url_for_path`` — local paths become ``file://``."""
    normalized = path.replace("\\", "/")
    if not normalized or "://" in normalized:
        return normalized
    if normalized.startswith("//"):
        return f"file:{normalized}"
    if (
        len(normalized) >= 3
        and normalized[1] == ":"
        and normalized[2] == "/"
        and normalized[0].isascii()
        and normalized[0].isalpha()
    ):
        return f"file:///{_encode_file_url_path(normalized)}"
    if normalized.startswith("/"):
        return f"file://{_encode_file_url_path(normalized)}"
    return normalized


def _encode_file_url_path(path: str) -> str:
    return "/".join(_percent_encode_file_segment(segment) for segment in path.split("/"))


def _percent_encode_file_segment(segment: str) -> str:
    out: list[str] = []
    for byte in segment.encode("utf-8"):
        char = chr(byte)
        if char.isascii() and (char.isalnum() or char in "-._~:"):
            out.append(char)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


# ---------------------------------------------------------------------------
# Filesystem helpers (Rust path-safety primitives)
# ---------------------------------------------------------------------------


def _walk_files(root: Path) -> Iterator[Path]:
    """``WalkDir::new(root)`` for files only, skipping unreadable entries."""
    for current_root, _dirs, files in os.walk(root, onerror=lambda _err: None):
        base = Path(current_root)
        for name in files:
            path = base / name
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            yield path


def _normalize_rel_path(path: str) -> str:
    return path.strip().replace("\\", "/").lstrip("/")


def _forward_relative(base: Path, path: Path) -> str | None:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return None


def _relative_to_project(project_path: str, path: Path) -> str:
    try:
        return path.relative_to(project_path).as_posix().lstrip("/")
    except ValueError:
        return str(path).replace("\\", "/").lstrip("/")


def _path_file_name(path: str) -> str:
    normalized = path.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1]


def _is_hidden_rel(rel: str) -> bool:
    return any(segment.startswith(".") for segment in _normalize_rel_path(rel).split("/"))


def _is_public_read_rel(rel: str) -> bool:
    lower = rel.lower()
    if any(segment.startswith(".") for segment in lower.split("/")):
        return False
    return (
        lower == "purpose.md"
        or lower == "schema.md"
        or lower.startswith("wiki/")
        or lower.startswith("raw/sources/")
    )


def _is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return False


def _safe_project_join(project_path: str, rel: str) -> Path:
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ToolError("path must be project-relative")
    joined = Path(project_path) / rel_path
    if joined.exists():
        try:
            root_canon = Path(project_path).resolve(strict=True)
        except OSError as err:
            raise ToolError(f"Failed to resolve project path: {err}") from err
        try:
            joined_canon = joined.resolve(strict=True)
        except OSError as err:
            raise ToolError(f"Failed to resolve requested path: {err}") from err
        if not joined_canon.is_relative_to(root_canon):
            raise ToolError("path escapes project directory")
    return joined


def _ensure_existing_ancestor_bound(project_path: str, path: Path) -> None:
    """Check the deepest existing ancestor before creating directories.

    If a project already contains a symlink under ``wiki/``, this prevents even
    empty intermediate directories from being created outside the project.
    """
    cursor = path
    while not cursor.exists():
        parent = cursor.parent
        if parent == cursor:
            raise ToolError("path must have an existing project ancestor")
        cursor = parent
    _ensure_project_bound_path(project_path, cursor)


def _ensure_project_bound_path(project_path: str, path: Path) -> None:
    try:
        root_canon = Path(project_path).resolve(strict=True)
    except OSError as err:
        raise ToolError(f"Failed to resolve project path: {err}") from err
    try:
        path_canon = path.resolve(strict=True)
    except OSError as err:
        raise ToolError(f"Failed to resolve requested path: {err}") from err
    if not path_canon.is_relative_to(root_canon):
        raise ToolError("path escapes project directory")


def _normalize_wiki_write_path(path: str) -> str:
    trimmed = path.strip()
    if trimmed.startswith(("/", "\\")):
        raise ToolError("wiki.write_page path must stay inside the project")
    rel = _normalize_rel_path(path)
    lower = rel.lower()
    if not lower.startswith("wiki/") or not lower.endswith(".md"):
        raise ToolError("wiki.write_page path must be a Markdown file under wiki/")
    if any(segment.startswith(".") for segment in lower.split("/")):
        raise ToolError("wiki.write_page cannot write hidden paths")
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ToolError("wiki.write_page path must stay inside the project")
    for segment in rel.split("/"):
        _validate_portable_path_segment(segment)
    return rel


def _normalize_workspace_write_path(path: str, tool_name: str = "workspace.write_file") -> str:
    rel = _normalize_rel_path(path)
    lower = rel.lower()
    if (
        not rel
        or lower.startswith("wiki/")
        or lower.startswith("raw/")
        or any(segment.startswith(".") for segment in lower.split("/"))
    ):
        raise ToolError(
            f"{tool_name} path must be a relative file under agent-workspace"
        )
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ToolError(f"{tool_name} path must stay inside agent-workspace")
    for segment in rel.split("/"):
        _validate_workspace_path_segment(segment, tool_name)
    return rel


def _validate_workspace_path_segment(segment: str, tool_name: str) -> None:
    try:
        _validate_portable_path_segment(segment)
    except ToolError as err:
        raise ToolError(str(err).replace("wiki.write_page", tool_name)) from err


def _validate_portable_path_segment(segment: str) -> None:
    if not segment:
        raise ToolError("wiki.write_page path contains an empty segment")
    if segment.endswith((" ", ".")):
        raise ToolError(
            "wiki.write_page path contains a segment ending with a space or dot, "
            "which is not portable to Windows"
        )
    if any(ch in _INVALID_SEGMENT_CHARS or ord(ch) <= 0x1F for ch in segment):
        raise ToolError(
            "wiki.write_page path contains characters that are invalid on Windows"
        )
    stem = segment.split(".", 1)[0].strip().upper()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise ToolError("wiki.write_page path uses a Windows reserved device name")


def _non_empty(value: str | None) -> str | None:
    if value is None:
        return None
    return value if value.strip() else None
