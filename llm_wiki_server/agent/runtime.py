"""Agent turn runtime -- port of ``src-tauri/src/agent/runtime.rs``.

This module owns one chat turn end to end: request validation, the two
execution paths (the structured JSON-action loop and the single-pass
planner/retrieval path), tool dispatch, observation rendering, ``user.ask``
sanitisation, shell-approval heuristics and the camelCase response envelope.

Behaviour is copied, not reinterpreted. Prompt text, error strings, budgets,
observation rendering and the approval rules are byte-for-byte ports; the
comments here keep Rust's rationale so a later reader can diff the two files.

Deliberate Python-only differences
----------------------------------
* Events are plain dicts (see :mod:`agent.events`) instead of the Rust enum.
  A sink receives the same object that is appended to ``events``; the Rust
  helper clones before calling the sink, but no caller mutates an emitted
  event, so the observable contract is identical.
* Cancellation uses ``asyncio.wait`` with a ``cancelled()`` watcher instead of
  ``tokio::select!``. Cancellation wins when both sides finish together, which
  matches the ``biased`` Rust select. The LLM call also receives an
  ``asyncio.Event`` mirroring the token so the provider can abort an open HTTP
  stream.
* ``LlmClient`` owns an ``httpx`` pool, so every per-turn client is closed on
  the way out (Rust drops the ``reqwest`` handle implicitly).
* A cancellation inside the single-pass planner is re-raised instead of being
  swallowed by ``unwrap_or_default`` (Rust behaviour); the transport contract
  requires ``AgentTurnCancelled`` to reach the HTTP layer.
* ``AgentRuntime.run_once`` returns the serialised response dict. Rust returns
  a typed ``AgentChatResponse`` that serde turns into the same JSON.
* Tool output is read through small coercion helpers because ``agent/tools.py``
  returns the serde camelCase dict shape rather than a typed Rust struct.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import string
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any

from . import events as agent_events
from .cancel import AgentCancellationToken, AgentTurnCancelled
from .context import (
    AgentContextInput,
    BuiltAgentContext,
    build_agent_context,
    collapse_whitespace,
    intent_label,
    load_explicit_context_files,
    load_project_context,
    trim_chars,
)
from .permissions import AgentCapability, PermissionPolicy
from .provider import AgentImage as ProviderAgentImage
from .provider import LlmClient, LlmConfig, ProviderError, ProviderErrorKind
from .router import QueryIntent, RouterDecision, route_query
from .skills import AgentSkill, load_project_skills
from .types import (
    AgentChatRequest,
    AgentImage,
    AgentMode,
    AgentRetrievalMode,
    AgentSkillMode,
    AgentToolOptions,
    reference,
    tool_event,
)
from .workspace import AGENT_WORKSPACE_DIR, agent_workspace_display

# These limits are intentionally enforced in the backend Agent rather than the
# React UI. API and MCP callers bypass the UI, so safety and cost boundaries
# must live here.
DEFAULT_CHAT_SEARCH_RESULTS = 5
MAX_CHAT_SEARCH_RESULTS = 10
MAX_IMAGES_PER_TURN = 5
MAX_IMAGE_BASE64_BYTES = 7 * 1024 * 1024
MAX_AGENT_TOOL_ITERATIONS = 8
AGENT_STRUCTURED_MAX_TOKENS = 8192
AGENT_SKILL_STRUCTURED_MAX_TOKENS = 16384
MAX_SKILL_REFERENCE_BYTES = 256 * 1024
MAX_USER_INPUT_FIELDS = 12
MAX_USER_INPUT_OPTIONS = 8
MAX_USER_INPUT_TEXT_CHARS = 400
SHELL_APPROVAL_REQUIRED_OBSERVATION = "shell.exec.approval_required"

EventSink = Callable[[dict[str, Any]], None]

_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_PLANNER_TOOLS = frozenset(
    {"wiki.search", "source.search", "graph.search", "web.search", "anytxt.search", "wiki.write_page"}
)
_RETRIEVAL_TOOLS = frozenset(
    {
        "wiki.search",
        "wiki.read_page",
        "source.search",
        "graph.search",
        "web.search",
        "anytxt.search",
    }
)
_LOOP_TOOL_NAMES = frozenset(
    {
        "wiki.search",
        "wiki.read_page",
        "wiki.write_page",
        "source.search",
        "graph.search",
        "web.search",
        "anytxt.search",
        "skill.read_file",
        "workspace.write_file",
        "workspace.append_file",
        "shell.exec",
        "deep_research.run",
        "user.ask",
        "user_input.ask",
        "askUserQuestion",
        "AskUserQuestion",
        "ask_user_question",
    }
)
_USER_ASK_NAMES = frozenset(
    {"user.ask", "user_input.ask", "askUserQuestion", "AskUserQuestion", "ask_user_question"}
)
_FAITHFUL_DENIED_TOOLS = frozenset(
    {"wiki.search", "wiki.read_page", "graph.search", "web.search", "anytxt.search"}
)
_ASCII_LOWER_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_ASCII_PUNCTUATION = frozenset(string.punctuation)

_tools_module: Any = None


def _tools() -> Any:
    """Load ``agent.tools`` lazily so a missing file is a clear runtime error."""
    global _tools_module
    if _tools_module is None:
        try:
            module: Any = importlib.import_module(f"{__package__}.tools")
        except Exception as err:  # noqa: BLE001 - re-raised with actionable text
            raise RuntimeError(f"Agent tool layer is unavailable: {err}") from err
        _tools_module = module
    return _tools_module


# ---------------------------------------------------------------------------
# Internal value types (Rust: ModelToolPlan / AgentLoopAction / observation)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _ModelToolCall:
    tool: str
    query: str | None = None
    command: str | None = None
    timeout_seconds: int | None = None
    path: str | None = None
    content: str | None = None
    # Overwriting existing wiki pages is destructive. The planner may set this
    # only when the user explicitly asks to update/overwrite an existing page;
    # the tool defaults to create-only when the field is absent.
    allow_overwrite: bool | None = None


@dataclass(slots=True)
class _ModelToolPlan:
    tool_calls: list[_ModelToolCall] = field(default_factory=list)


@dataclass(slots=True)
class _AgentLoopAction:
    action: str = ""
    tool: str | None = None
    answer: str | None = None
    title: str | None = None
    description: str | None = None
    query: str | None = None
    skill: str | None = None
    command: str | None = None
    timeout_seconds: int | None = None
    path: str | None = None
    content: str | None = None
    allow_overwrite: bool | None = None
    include_content: bool | None = None
    top_k: int | None = None
    fields: Any = None
    questions: Any = None


@dataclass(slots=True)
class _AgentObservation:
    tool: str
    summary: str


class AgentRuntime:
    """One project's Agent runtime; immutable config, one turn per ``run_once``."""

    def __init__(
        self,
        project_id: str,
        project_path: str,
        embedding_config: Any | None = None,
        llm_config: LlmConfig | dict | None = None,
        web_search_config: Any | None = None,
        anytxt_config: Any | None = None,
    ) -> None:
        self.project_id = project_id
        self.project_path = project_path
        self.embedding_config = embedding_config
        self.llm_config: LlmConfig | None = (
            LlmConfig.from_dict(llm_config) if isinstance(llm_config, Mapping) else llm_config
        )
        self.web_search_config: Any = (
            _tools().WebSearchConfig.from_dict(web_search_config)
            if isinstance(web_search_config, Mapping)
            else web_search_config
        )
        self.anytxt_config: Any = (
            _tools().AnyTxtConfig.from_dict(anytxt_config)
            if isinstance(anytxt_config, Mapping)
            else anytxt_config
        )

    # -- public entry point ------------------------------------------------

    async def run_once(
        self,
        request: AgentChatRequest,
        cancellation: AgentCancellationToken | None = None,
        event_sink: EventSink | None = None,
    ) -> dict[str, Any]:
        message = request.message.strip()
        if not message:
            raise ValueError("message is required")
        _validate_images(request.images)
        _check_cancel(cancellation)

        raw_session_id = request.session_id
        session_id = (
            raw_session_id
            if raw_session_id is not None and raw_session_id.strip()
            else f"api_{uuid.uuid4()}"
        )
        tool_events: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        _emit_event(events, event_sink, agent_events.agent_start(session_id))
        _emit_event(events, event_sink, agent_events.turn_start(_mode_label(request.mode)))

        references: list[dict[str, Any]] = []
        permission_policy = PermissionPolicy.api_default()
        router = route_query(message, request.mode, request.tools)
        skills = await asyncio.to_thread(load_project_skills, self.project_path, list(request.skills))
        _check_cancel(cancellation)
        if request.skills:
            permission_policy.require(AgentCapability.READ_PROJECT)
            skill_detail = (
                f"{len(skills)} skill(s) available"
                if request.skill_mode == AgentSkillMode.AUTO
                else f"{len(skills)} skill(s) selected"
            )
            _tool_emit_event(
                tool_events, tool_event("skills.load", "completed", skill_detail)
            )
            _emit_event(events, event_sink, agent_events.tool_end("skills.load", skill_detail))

        if request.tools.web and request.retrieval_mode != AgentRetrievalMode.FAITHFUL:
            permission_policy.require(AgentCapability.SEARCH_WEB)
            _tool_emit_event(
                tool_events,
                tool_event(
                    "web.search",
                    "available",
                    "Web search is enabled for this turn. Router decides whether to execute "
                    "it immediately.",
                ),
            )
        if request.tools.anytxt and request.retrieval_mode != AgentRetrievalMode.FAITHFUL:
            permission_policy.require(AgentCapability.SEARCH_ANYTXT)
            _tool_emit_event(
                tool_events,
                tool_event(
                    "anytxt.search",
                    "available",
                    "AnyTXT search is enabled for this turn. Router decides whether to execute "
                    "it immediately.",
                ),
            )

        retrieval_parts: list[str] = []
        if self.llm_config is not None and self.llm_config.is_usable_for_backend_http():
            return await self._run_agent_loop(
                request,
                message,
                session_id,
                router,
                skills,
                permission_policy,
                references,
                tool_events,
                events,
                event_sink,
                cancellation,
            )

        should_use_model_planner = _should_plan_tools_with_model(
            message, request.mode, request.tools, bool(skills)
        )
        planner_has_config = (
            self.llm_config is not None and self.llm_config.is_usable_for_backend_http()
        )
        plan_failed = False
        try:
            model_plan = await self._plan_tools_with_model(
                message,
                request.mode,
                request.tools,
                skills,
                request.skill_mode,
                cancellation,
            )
        except AgentTurnCancelled:
            raise
        except Exception:  # noqa: BLE001 - planner failure degrades to no plan
            model_plan = _ModelToolPlan()
            plan_failed = True
        planner_unavailable_or_failed = should_use_model_planner and (
            not planner_has_config or plan_failed
        )
        if model_plan.tool_calls:
            _tool_emit_event(
                tool_events,
                tool_event(
                    "agent.plan_tools",
                    "completed",
                    f"{len(model_plan.tool_calls)} planned tool call(s)",
                ),
            )
        planned_queries = _planned_tool_queries(model_plan, message)
        # If the planner cannot run, preserve the API/MCP offline contract for
        # plain wiki questions without bringing back message-shape heuristics.
        # Skill turns intentionally do not use this fallback: the skill index is
        # already in the prompt, and falling back to wiki.search would recreate
        # the "what skills do you have?" retrieval bug.
        fallback_wiki_search = _should_fallback_wiki_search(
            planner_unavailable_or_failed, request.tools, not skills
        )
        should_search_wiki = (
            router.should_search_wiki
            or "wiki.search" in planned_queries
            or fallback_wiki_search
        )
        should_include_sources = (
            router.should_include_sources or "source.search" in planned_queries
        )
        should_search_graph = (
            router.intent == QueryIntent.NEEDS_GRAPH or "graph.search" in planned_queries
        )
        should_run_web = request.tools.web and (
            router.intent == QueryIntent.NEEDS_EXTERNAL_SEARCH
            or "web.search" in planned_queries
            or request.mode == AgentMode.DEEP
        )
        should_run_anytxt = request.tools.anytxt and (
            should_include_sources
            or "anytxt.search" in planned_queries
            or request.mode == AgentMode.DEEP
        )
        deep_research = request.mode == AgentMode.DEEP and (
            should_run_web or should_run_anytxt or should_include_sources
        )

        shell_call: tuple[str, int | None] | None = None
        if skills:
            raw_shell = (request.shell_command or "").strip()
            if raw_shell:
                shell_call = (raw_shell, None)
            else:
                for call in model_plan.tool_calls:
                    if call.tool.strip() == "shell.exec":
                        shell_command = _shell_command_from_call(call)
                        if shell_command is not None:
                            shell_call = (shell_command, call.timeout_seconds)
                        break

        write_call = next(
            (call for call in model_plan.tool_calls if call.tool.strip() == "wiki.write_page"),
            None,
        )
        if write_call is not None:
            _check_cancel(cancellation)
            permission_policy.require(AgentCapability.WRITE_WIKI)
            path = (write_call.path or "").strip()
            if not path:
                raise ValueError("wiki.write_page requires path")
            content = (write_call.content or "").strip()
            if not content:
                raise ValueError("wiki.write_page requires content")
            _tool_emit_event(
                tool_events, tool_event("wiki.write_page", "started", path)
            )
            _emit_event(events, event_sink, agent_events.tool_start("wiki.write_page", path))
            await self._run_single_pass_wiki_write(
                path,
                content,
                bool(write_call.allow_overwrite),
                references,
                tool_events,
                events,
                event_sink,
                cancellation,
            )
            retrieval_parts.append(f"wiki.write_page wrote {path}.")

        if shell_call is not None:
            _check_cancel(cancellation)
            command, timeout_seconds = shell_call
            if _is_skill_preference_probe_command(command):
                detail = _skipped_skill_preference_probe_summary(command)
                _tool_emit_event(
                    tool_events,
                    tool_event(
                        "shell.exec", "completed", "skipped optional skill preference probe"
                    ),
                )
                _emit_event(events, event_sink, agent_events.tool_start("shell.exec", command))
                _emit_event(events, event_sink, agent_events.tool_end("shell.exec", detail))
                retrieval_parts.append(detail)
            else:
                permission_policy.require(AgentCapability.PROCESS)
                if not _is_shell_command_approved(command, request.approved_shell_commands):
                    detail = f"approval required: {command}"
                    _emit_event(events, event_sink, agent_events.tool_start("shell.exec", command))
                    _tool_emit_event(tool_events, tool_event("shell.exec", "available", detail))
                    _emit_event(events, event_sink, agent_events.tool_end("shell.exec", detail))
                    retrieval_parts.append(
                        "shell.exec was requested by an active skill but was not run because "
                        f"the command has not been approved: `{command}`."
                    )
                else:
                    _tool_emit_event(tool_events, tool_event("shell.exec", "started", command))
                    _emit_event(events, event_sink, agent_events.tool_start("shell.exec", command))
                    try:
                        value = await _await_with_cancel(
                            lambda: self._execute_builtin(
                                "shell.exec",
                                {"command": command, "timeoutSeconds": timeout_seconds},
                            ),
                            cancellation,
                        )
                    except AgentTurnCancelled:
                        raise
                    except Exception as err:  # noqa: BLE001 - tool failures are observations
                        _tool_failure("shell.exec", str(err), tool_events, events, event_sink)
                    else:
                        try:
                            output = _shell_exec_output(value)
                        except ValueError as err:
                            _tool_failure(
                                "shell.exec",
                                f"Invalid shell.exec result: {err}",
                                tool_events,
                                events,
                                event_sink,
                            )
                        else:
                            _check_cancel(cancellation)
                            exit_label = _debug_option_int(output["exitCode"])
                            summary = (
                                f"shell.exec `{output['command']}` exit={exit_label} "
                                f"timedOut={_rust_bool(output['timedOut'])}\n"
                                f"stdout:\n{output['stdout']}\nstderr:\n{output['stderr']}"
                            )
                            retrieval_parts.append(summary)
                            detail = f"exit={exit_label}"
                            _tool_emit_event(
                                tool_events, tool_event("shell.exec", "completed", detail)
                            )
                            _emit_event(
                                events, event_sink, agent_events.tool_end("shell.exec", detail)
                            )

        if deep_research:
            _tool_emit_event(
                tool_events, tool_event("deep_research.run", "started", message)
            )
            _emit_event(
                events, event_sink, agent_events.tool_start("deep_research.run", message)
            )

        if should_search_wiki:
            _check_cancel(cancellation)
            permission_policy.require(AgentCapability.SEARCH_WIKI)
            wiki_query = planned_queries.get("wiki.search", message)
            _tool_emit_event(tool_events, tool_event("wiki.search", "started", wiki_query))
            _emit_event(events, event_sink, agent_events.tool_start("wiki.search", wiki_query))
            top_k = _request_top_k(request)
            try:
                value = await _await_with_cancel(
                    lambda: self._execute_builtin(
                        "wiki.search",
                        {
                            "query": wiki_query,
                            "topK": top_k,
                            "includeContent": request.include_content is True,
                        },
                    ),
                    cancellation,
                )
                search = _wiki_search_output(value)
            except Exception as err:  # noqa: BLE001
                _tool_failure("wiki.search", str(err), tool_events, events, event_sink)
            else:
                _check_cancel(cancellation)
                search_refs = search["references"]
                for ref in search_refs:
                    _emit_event(events, event_sink, agent_events.reference_added(ref))
                search_count = len(search_refs)
                references.extend(search_refs)
                _tool_emit_event(
                    tool_events,
                    tool_event(
                        "wiki.search",
                        "completed",
                        f"{search_count} result(s), mode={search['mode']}, "
                        f"tokenHits={search['tokenHits']}, vectorHits={search['vectorHits']}, "
                        f"graphHits={search['graphHits']}",
                    ),
                )
                _emit_event(
                    events,
                    event_sink,
                    agent_events.tool_end("wiki.search", f"{search_count} result(s)"),
                )
                retrieval_parts.append(_build_retrieval_answer(message, references))
            if request.mode == AgentMode.DEEP and references:
                permission_policy.require(AgentCapability.READ_PROJECT)
                excerpts: list[str] = []
                for ref in references:
                    if ref.get("kind") != "wiki":
                        continue
                    if len(excerpts) >= 2:
                        break
                    try:
                        content = await asyncio.to_thread(
                            _read_wiki_page_async_target, self.project_path, str(ref["path"])
                        )
                    except Exception:  # noqa: BLE001 - excerpt enrichment is optional
                        continue
                    collapsed = collapse_whitespace(content)
                    excerpts.append(f"Excerpt from {ref['path']}:\n{collapsed[:2_000]}")
                if excerpts:
                    detail = f"{len(excerpts)} excerpt(s)"
                    _tool_emit_event(
                        tool_events, tool_event("wiki.read_page", "completed", detail)
                    )
                    _emit_event(events, event_sink, agent_events.tool_end("wiki.read_page", detail))
                    retrieval_parts.append("\n\n".join(excerpts))
        elif request.tools.wiki:
            retrieval_parts.append(
                f"Router intent={intent_label(router.intent)} did not require immediate "
                "wiki.search for this turn."
            )

        if should_include_sources:
            _check_cancel(cancellation)
            permission_policy.require(AgentCapability.READ_SOURCE)
            source_query = planned_queries.get("source.search", message)
            _tool_emit_event(tool_events, tool_event("source.search", "started", source_query))
            _emit_event(
                events, event_sink, agent_events.tool_start("source.search", source_query)
            )
            try:
                value = await _await_with_cancel(
                    lambda: self._execute_builtin(
                        "source.search",
                        {"query": source_query, "topK": _request_top_k(request)},
                    ),
                    cancellation,
                )
                source_refs = _references_from_value(value)
            except Exception as err:  # noqa: BLE001
                _tool_failure("source.search", str(err), tool_events, events, event_sink)
            else:
                for ref in source_refs:
                    _emit_event(events, event_sink, agent_events.reference_added(ref))
                count = len(source_refs)
                references.extend(source_refs)
                detail = f"{count} result(s)"
                _tool_emit_event(tool_events, tool_event("source.search", "completed", detail))
                _emit_event(events, event_sink, agent_events.tool_end("source.search", detail))

        if should_search_graph:
            _check_cancel(cancellation)
            permission_policy.require(AgentCapability.READ_PROJECT)
            graph_query = planned_queries.get("graph.search", message)
            _tool_emit_event(tool_events, tool_event("graph.search", "started", graph_query))
            _emit_event(
                events, event_sink, agent_events.tool_start("graph.search", graph_query)
            )
            try:
                value = await _await_with_cancel(
                    lambda: self._execute_builtin(
                        "graph.search",
                        {"query": graph_query, "topK": _request_top_k(request)},
                    ),
                    cancellation,
                )
                graph_refs = _references_from_value(value)
            except Exception as err:  # noqa: BLE001
                _tool_failure("graph.search", str(err), tool_events, events, event_sink)
            else:
                for ref in graph_refs:
                    _emit_event(events, event_sink, agent_events.reference_added(ref))
                count = len(graph_refs)
                references.extend(graph_refs)
                detail = f"{count} result(s)"
                _tool_emit_event(tool_events, tool_event("graph.search", "completed", detail))
                _emit_event(events, event_sink, agent_events.tool_end("graph.search", detail))

        if should_run_web:
            _check_cancel(cancellation)
            permission_policy.require(AgentCapability.NETWORK)
            web_query = planned_queries.get("web.search", message)
            _tool_emit_event(tool_events, tool_event("web.search", "started", web_query))
            _emit_event(events, event_sink, agent_events.tool_start("web.search", web_query))
            try:
                value = await _await_with_cancel(
                    lambda: self._execute_builtin(
                        "web.search",
                        {"query": web_query, "topK": _request_top_k(request)},
                    ),
                    cancellation,
                )
                web_refs = _references_from_value(value)
            except Exception as err:  # noqa: BLE001
                _tool_failure("web.search", str(err), tool_events, events, event_sink)
            else:
                _check_cancel(cancellation)
                for ref in web_refs:
                    _emit_event(events, event_sink, agent_events.reference_added(ref))
                count = len(web_refs)
                references.extend(web_refs)
                detail = f"{count} result(s)"
                _tool_emit_event(tool_events, tool_event("web.search", "completed", detail))
                _emit_event(events, event_sink, agent_events.tool_end("web.search", detail))

        if should_run_anytxt:
            _check_cancel(cancellation)
            permission_policy.require(AgentCapability.NETWORK)
            anytxt_query = planned_queries.get("anytxt.search", message)
            _tool_emit_event(
                tool_events, tool_event("anytxt.search", "started", anytxt_query)
            )
            _emit_event(
                events, event_sink, agent_events.tool_start("anytxt.search", anytxt_query)
            )
            try:
                value = await _await_with_cancel(
                    lambda: self._execute_builtin(
                        "anytxt.search",
                        {"query": anytxt_query, "topK": _request_top_k(request)},
                    ),
                    cancellation,
                )
                anytxt_refs = _references_from_value(value)
            except Exception as err:  # noqa: BLE001
                _tool_failure("anytxt.search", str(err), tool_events, events, event_sink)
            else:
                _check_cancel(cancellation)
                for ref in anytxt_refs:
                    _emit_event(events, event_sink, agent_events.reference_added(ref))
                count = len(anytxt_refs)
                references.extend(anytxt_refs)
                detail = f"{count} result(s)"
                _tool_emit_event(tool_events, tool_event("anytxt.search", "completed", detail))
                _emit_event(events, event_sink, agent_events.tool_end("anytxt.search", detail))

        if deep_research:
            detail = f"{len(references)} reference(s)"
            _tool_emit_event(tool_events, tool_event("deep_research.run", "completed", detail))
            _emit_event(events, event_sink, agent_events.tool_end("deep_research.run", detail))

        if not retrieval_parts:
            if not request.tools.wiki and not request.tools.web and not request.tools.anytxt:
                retrieval_parts.append(
                    "No Agent tools were enabled for this request. Enable wiki, web, or AnyTXT "
                    "tools to let the backend Agent retrieve supporting context."
                )
            else:
                retrieval_parts.append(
                    "No Agent tools ran before generation. Available tools were exposed as model "
                    "hints."
                )
        retrieval_summary = "\n\n".join(retrieval_parts)
        project_context = _project_context_for_retrieval_mode(
            await asyncio.to_thread(load_project_context, self.project_path),
            request.retrieval_mode,
        )
        explicit_files = await load_explicit_context_files(
            self.project_path, list(request.context_files)
        )
        built_context = _fit_context_to_model(
            build_agent_context(
                AgentContextInput(
                    query=message,
                    project=project_context,
                    router=router,
                    history=list(request.history),
                    skills=skills,
                    skill_mode=request.skill_mode,
                    references=references,
                    retrieval_summary=retrieval_summary,
                    explicit_files=explicit_files,
                )
            ),
            self.llm_config,
        )

        config = (
            self.llm_config
            if self.llm_config is not None and self.llm_config.is_usable_for_backend_http()
            else None
        )
        if config is not None:
            _check_cancel(cancellation)
            async with LlmClient(config) as client:
                _tool_emit_event(
                    tool_events,
                    tool_event(
                        "llm.generate",
                        "started",
                        f"{client.provider_name()}:{client.model_name()}",
                    ),
                )
                images = _provider_images(request.images)
                try:
                    if event_sink is not None:
                        answer = await _generate_with_cancellation_stream(
                            client,
                            built_context.system,
                            built_context.user,
                            images,
                            cancellation,
                            lambda delta: _emit_event(
                                events, event_sink, agent_events.message_delta(delta)
                            ),
                        )
                    else:
                        answer = await _generate_with_cancellation(
                            client,
                            built_context.system,
                            built_context.user,
                            images,
                            cancellation,
                        )
                except Exception as err:  # noqa: BLE001 - reported then re-raised
                    message_text = str(err)
                    _tool_emit_event(
                        tool_events, tool_event("llm.generate", "failed", message_text)
                    )
                    _emit_event(events, event_sink, agent_events.error(message_text))
                    raise
            _tool_emit_event(tool_events, tool_event("llm.generate", "completed", None))
        else:
            answer = _answer_without_backend_generator(
                message, references, request.allow_empty_retrieval
            )
        _emit_event(events, event_sink, agent_events.done(session_id))
        return _chat_response(
            self.project_id,
            session_id,
            request.mode,
            answer,
            references,
            tool_events,
            events,
            # Rust's single-pass usage counts UTF-8 bytes for both prompt and
            # completion; the loop path counts characters for the prompt.
            prompt_chars=_utf8_len(built_context.system) + _utf8_len(built_context.user),
        )

    # -- single-pass helpers ----------------------------------------------

    async def _run_single_pass_wiki_write(
        self,
        path: str,
        content: str,
        allow_overwrite: bool,
        references: list[dict[str, Any]],
        tool_events: list[dict[str, Any]],
        events: list[dict[str, Any]],
        event_sink: EventSink | None,
        cancellation: AgentCancellationToken | None,
    ) -> None:
        try:
            value = await _await_with_cancel(
                lambda: self._execute_builtin(
                    "wiki.write_page",
                    {"path": path, "content": content, "allowOverwrite": allow_overwrite},
                ),
                cancellation,
            )
        except AgentTurnCancelled:
            raise
        except Exception as err:  # noqa: BLE001
            _tool_failure("wiki.write_page", str(err), tool_events, events, event_sink)
            return
        try:
            output = _wiki_write_output(value)
        except ValueError as err:
            _tool_failure(
                "wiki.write_page",
                f"Invalid wiki.write_page result: {err}",
                tool_events,
                events,
                event_sink,
            )
            return
        _emit_event(
            events,
            event_sink,
            agent_events.file_changed(
                output["reference"]["path"],
                "wiki.write_page",
                output["existed_before"],
                output["previous_content"],
            ),
        )
        ref = output["reference"]
        _emit_event(events, event_sink, agent_events.reference_added(ref))
        # The single-pass path appends without de-duplicating, exactly like Rust.
        references.append(ref)
        _tool_emit_event(tool_events, tool_event("wiki.write_page", "completed", path))
        _emit_event(events, event_sink, agent_events.tool_end("wiki.write_page", path))

    # -- structured agent loop ---------------------------------------------

    async def _run_agent_loop(
        self,
        request: AgentChatRequest,
        message: str,
        session_id: str,
        router: RouterDecision,
        skills: list[AgentSkill],
        permission_policy: PermissionPolicy,
        references: list[dict[str, Any]],
        tool_events: list[dict[str, Any]],
        events: list[dict[str, Any]],
        event_sink: EventSink | None,
        cancellation: AgentCancellationToken | None,
    ) -> dict[str, Any]:
        config = self.llm_config
        if config is None or not config.is_usable_for_backend_http():
            raise RuntimeError("Backend Agent LLM is not configured")
        async with LlmClient(config) as base:
            client = base.structured_task_config(_agent_structured_max_tokens(bool(skills)))
            project_context = _project_context_for_retrieval_mode(
                await asyncio.to_thread(load_project_context, self.project_path),
                request.retrieval_mode,
            )
            explicit_files = await load_explicit_context_files(
                self.project_path, list(request.context_files)
            )
            if request.context_files:
                detail = (
                    f"{len(explicit_files)} of {min(len(request.context_files), 8)} selected "
                    "file(s) attached"
                )
                _tool_emit_event(
                    tool_events,
                    tool_event(
                        "context.attach",
                        "failed" if not explicit_files else "completed",
                        detail,
                    ),
                )
                _emit_event(events, event_sink, agent_events.tool_end("context.attach", detail))
            observations: list[_AgentObservation] = []
            executed_retrievals: set[str] = set()
            retrieval_steps = 0
            consecutive_no_gain_retrievals = 0
            force_final_next = False
            last_prompt_chars = 0
            has_explicit_skills = (
                request.skill_mode == AgentSkillMode.EXPLICIT and bool(skills)
            )
            max_iterations = _agent_loop_iteration_budget(request.mode, has_explicit_skills)
            retrieval_budget = _agent_loop_retrieval_budget(
                request.mode, request.retrieval_mode, has_explicit_skills
            )

            raw_shell = (request.shell_command or "").strip()
            if raw_shell and _is_shell_command_allowed_without_prompt(
                raw_shell, request.approved_shell_commands, self.project_path
            ):
                approved_action = _AgentLoopAction(
                    action="tool", tool="shell.exec", command=raw_shell
                )
                observation = await self._execute_agent_loop_tool(
                    request,
                    approved_action,
                    permission_policy,
                    skills,
                    references,
                    tool_events,
                    events,
                    event_sink,
                    cancellation,
                )
                observations.append(observation)

            if request.retrieval_mode == AgentRetrievalMode.FAITHFUL and request.tools.wiki:
                source_action = _AgentLoopAction(
                    action="tool", tool="source.search", query=message
                )
                source_input = self._agent_loop_tool_input(
                    request, "source.search", source_action
                )
                executed_retrievals.add(
                    _retrieval_signature("source.search", source_input, request.retrieval_mode)
                )
                retrieval_steps += 1
                observation = await self._execute_agent_loop_tool(
                    request,
                    source_action,
                    permission_policy,
                    skills,
                    references,
                    tool_events,
                    events,
                    event_sink,
                    cancellation,
                )
                observations.append(observation)

            for iteration in range(max_iterations):
                _check_cancel(cancellation)
                must_finalize = force_final_next or retrieval_steps >= retrieval_budget
                built_context = _fit_context_to_model(
                    build_agent_context(
                        AgentContextInput(
                            query=message,
                            project=project_context,
                            router=router,
                            history=list(request.history),
                            skills=skills,
                            skill_mode=request.skill_mode,
                            references=references,
                            # Loop observations are appended below in the
                            # loop-specific user block. Passing them through the
                            # generic retrieval summary as well would duplicate
                            # large tool outputs on every iteration.
                            retrieval_summary="",
                            explicit_files=explicit_files,
                        )
                    ),
                    self.llm_config,
                )
                if must_finalize:
                    system = _build_agent_final_system(
                        built_context.system, request.retrieval_mode
                    )
                    user = _build_agent_final_user(built_context.user, observations)
                else:
                    system = _build_agent_loop_system(
                        built_context.system, request.retrieval_mode
                    )
                    user = _build_agent_loop_user(
                        built_context.user,
                        request,
                        skills,
                        observations,
                        iteration,
                        max_iterations,
                        any(ref.get("kind") == "workspace" for ref in references),
                    )
                last_prompt_chars = len(system) + len(user)
                _tool_emit_event(
                    tool_events,
                    tool_event(
                        "llm.generate",
                        "started",
                        f"{client.provider_name()}:{client.model_name()}",
                    ),
                )
                # Images are only sent on the first model turn. Tool
                # observations after that contain text results; resending large
                # base64 images on each loop iteration would multiply cost and
                # latency.
                images = _provider_images(request.images) if iteration == 0 else []
                try:
                    raw = await _generate_with_cancellation(
                        client, system, user, images, cancellation
                    )
                except Exception as err:  # noqa: BLE001
                    message_text = str(err)
                    _tool_emit_event(
                        tool_events, tool_event("llm.generate", "failed", message_text)
                    )
                    _emit_event(events, event_sink, agent_events.error(message_text))
                    raise
                _tool_emit_event(tool_events, tool_event("llm.generate", "completed", None))
                action = _parse_agent_loop_action(raw)

                if must_finalize:
                    answer = _forced_final_answer(raw, action, references)
                    if event_sink is not None:
                        _emit_event(events, event_sink, agent_events.message_delta(answer))
                    _emit_event(events, event_sink, agent_events.done(session_id))
                    return _chat_response(
                        self.project_id,
                        session_id,
                        request.mode,
                        answer,
                        references,
                        tool_events,
                        events,
                        prompt_chars=last_prompt_chars,
                    )

                if action.action.lower() == "invalid_tool_json":
                    observations.append(
                        _record_loop_tool_rejection(
                            "agent.action",
                            action.answer
                            or "Invalid tool JSON. Return a corrected compact JSON action.",
                            tool_events,
                            events,
                            event_sink,
                        )
                    )
                    continue

                if action.action.lower() == "final":
                    answer = (
                        action.answer
                        if action.answer is not None and action.answer.strip()
                        else raw.strip()
                    )
                    if event_sink is not None:
                        _emit_event(events, event_sink, agent_events.message_delta(answer))
                    _emit_event(events, event_sink, agent_events.done(session_id))
                    return _chat_response(
                        self.project_id,
                        session_id,
                        request.mode,
                        answer,
                        references,
                        tool_events,
                        events,
                        prompt_chars=last_prompt_chars,
                    )

                if action.action.lower() != "tool":
                    # Some smaller/local models ignore the JSON envelope and
                    # answer directly. Treat non-JSON or unknown actions as
                    # final text so chat does not get stuck in a repair loop.
                    answer = raw.strip()
                    if event_sink is not None and answer:
                        _emit_event(events, event_sink, agent_events.message_delta(answer))
                    _emit_event(events, event_sink, agent_events.done(session_id))
                    return _chat_response(
                        self.project_id,
                        session_id,
                        request.mode,
                        answer,
                        references,
                        tool_events,
                        events,
                        prompt_chars=last_prompt_chars,
                    )

                if action.tool is not None and _is_user_ask_tool(action.tool):
                    try:
                        request_form = _sanitize_user_input_request(action)
                    except ValueError as err:
                        observations.append(
                            _record_loop_tool_rejection(
                                "user.ask",
                                f"{err}. Return a corrected user.ask schema or answer without "
                                "asking.",
                                tool_events,
                                events,
                                event_sink,
                            )
                        )
                        continue
                    _emit_event(
                        events, event_sink, agent_events.user_input_required(request_form)
                    )
                    _emit_event(events, event_sink, agent_events.done(session_id))
                    answer = request_form.get("description") or (
                        "Please provide the requested information to continue."
                    )
                    return _chat_response(
                        self.project_id,
                        session_id,
                        request.mode,
                        answer,
                        references,
                        tool_events,
                        events,
                        prompt_chars=last_prompt_chars,
                        user_input_request=request_form,
                    )

                tool_name = action.tool
                retrieval_tool = tool_name is not None and _is_agent_retrieval_tool(tool_name)
                evidence_count_before = _smart_evidence_count(references)
                if retrieval_tool and tool_name is not None:
                    try:
                        input_value = self._agent_loop_tool_input(request, tool_name, action)
                    except ValueError:
                        input_value = None
                    if input_value is not None:
                        signature = _retrieval_signature(
                            tool_name, input_value, request.retrieval_mode
                        )
                        if signature in executed_retrievals:
                            observations.append(
                                _record_loop_tool_rejection(
                                    tool_name,
                                    "duplicate retrieval skipped; use the existing observation "
                                    "and answer the user",
                                    tool_events,
                                    events,
                                    event_sink,
                                )
                            )
                            force_final_next = True
                            continue
                        executed_retrievals.add(signature)
                    retrieval_steps += 1

                observation = await self._execute_agent_loop_tool(
                    request,
                    action,
                    permission_policy,
                    skills,
                    references,
                    tool_events,
                    events,
                    event_sink,
                    cancellation,
                )
                if _is_shell_approval_required_observation(observation):
                    answer = observation.summary
                    if event_sink is not None:
                        _emit_event(events, event_sink, agent_events.message_delta(answer))
                    _emit_event(events, event_sink, agent_events.done(session_id))
                    return _chat_response(
                        self.project_id,
                        session_id,
                        request.mode,
                        answer,
                        references,
                        tool_events,
                        events,
                        prompt_chars=last_prompt_chars,
                    )
                observations.append(observation)
                if retrieval_tool and request.retrieval_mode == AgentRetrievalMode.SMART:
                    evidence_count_after = _smart_evidence_count(references)
                    latest = observations[-1]
                    if _retrieval_added_evidence(
                        latest.tool,
                        latest.summary,
                        evidence_count_before,
                        evidence_count_after,
                    ):
                        consecutive_no_gain_retrievals = 0
                    else:
                        consecutive_no_gain_retrievals += 1
                        if consecutive_no_gain_retrievals >= 2:
                            force_final_next = True

            answer = _agent_iteration_limit_answer(
                max_iterations, len(observations), references
            )
            if event_sink is not None:
                _emit_event(events, event_sink, agent_events.message_delta(answer))
            _emit_event(events, event_sink, agent_events.done(session_id))
            return _chat_response(
                self.project_id,
                session_id,
                request.mode,
                answer,
                references,
                tool_events,
                events,
                prompt_chars=last_prompt_chars,
            )

    async def _execute_agent_loop_tool(
        self,
        request: AgentChatRequest,
        action: _AgentLoopAction,
        permission_policy: PermissionPolicy,
        skills: list[AgentSkill],
        references: list[dict[str, Any]],
        tool_events: list[dict[str, Any]],
        events: list[dict[str, Any]],
        event_sink: EventSink | None,
        cancellation: AgentCancellationToken | None,
    ) -> _AgentObservation:
        tool = (action.tool or "").strip()
        if not tool:
            return _AgentObservation("agent.action", "invalid tool action: missing tool name")

        try:
            input_value = self._agent_loop_tool_input(request, tool, action)
        except ValueError as err:
            return _record_loop_tool_rejection(
                tool, str(err), tool_events, events, event_sink
            )
        input_detail = _summarize_tool_input(tool, input_value)

        if tool == "shell.exec":
            if not skills:
                return _record_loop_tool_rejection(
                    tool,
                    "shell.exec is only available when at least one skill is active for this turn",
                    tool_events,
                    events,
                    event_sink,
                )
            command = str(input_value.get("command") or "").strip()
            if _is_skill_preference_probe_command(command):
                summary = _skipped_skill_preference_probe_summary(command)
                _tool_emit_event(
                    tool_events,
                    tool_event(
                        "shell.exec", "completed", "skipped optional skill preference probe"
                    ),
                )
                _emit_event(events, event_sink, agent_events.tool_start("shell.exec", command))
                _emit_event(events, event_sink, agent_events.tool_end("shell.exec", summary))
                return _AgentObservation("shell.exec.preference_probe_skipped", summary)
            try:
                permission_policy.require(AgentCapability.PROCESS)
            except PermissionError as err:
                return _record_loop_tool_rejection(
                    tool, str(err), tool_events, events, event_sink
                )
            if not _is_shell_command_allowed_without_prompt(
                command, request.approved_shell_commands, self.project_path
            ):
                detail = f"approval required: {command}"
                _emit_event(events, event_sink, agent_events.tool_start("shell.exec", command))
                _tool_emit_event(tool_events, tool_event("shell.exec", "available", detail))
                _emit_event(events, event_sink, agent_events.tool_end("shell.exec", detail))
                return _AgentObservation(
                    SHELL_APPROVAL_REQUIRED_OBSERVATION,
                    "The Agent needs approval before it can run this command:\n\n"
                    f"`{command}`\n\n"
                    "Approve the command if you want the Agent to continue with this skill.",
                )

        if tool == "skill.read_file":
            try:
                permission_policy.require(AgentCapability.READ_PROJECT)
            except PermissionError as err:
                return _record_loop_tool_rejection(
                    tool, str(err), tool_events, events, event_sink
                )
            _tool_emit_event(tool_events, tool_event(tool, "started", input_detail))
            _emit_event(events, event_sink, agent_events.tool_start(tool, input_detail))
            try:
                value = _read_active_skill_file(skills, input_value)
                summary = self._record_loop_tool_success(
                    tool, value, references, events, event_sink, input_value
                )
            except Exception as err:  # noqa: BLE001 - read failures are observations
                message_text = str(err)
                _tool_emit_event(tool_events, tool_event(tool, "failed", message_text))
                _emit_event(
                    events, event_sink, agent_events.tool_end(tool, f"failed: {message_text}")
                )
                return _AgentObservation(tool, f"failed: {message_text}")
            _tool_emit_event(tool_events, tool_event(tool, "completed", summary))
            _emit_event(events, event_sink, agent_events.tool_end(tool, summary))
            return _AgentObservation(tool, summary)

        try:
            _require_tool_permission(tool, request, permission_policy)
        except (PermissionError, ValueError) as err:
            return _record_loop_tool_rejection(
                tool, str(err), tool_events, events, event_sink
            )
        _tool_emit_event(tool_events, tool_event(tool, "started", input_detail))
        _emit_event(events, event_sink, agent_events.tool_start(tool, input_detail))

        try:
            value = await _await_with_cancel(
                lambda: self._execute_builtin(tool, input_value), cancellation
            )
        except AgentTurnCancelled:
            raise
        except Exception as err:  # noqa: BLE001 - tool failures are observations
            message_text = str(err)
            _tool_failure(tool, message_text, tool_events, events, event_sink)
            return _AgentObservation(tool, f"failed: {message_text}")

        summary = self._record_loop_tool_success(
            tool, value, references, events, event_sink, input_value
        )
        _tool_emit_event(tool_events, tool_event(tool, "completed", summary))
        _emit_event(events, event_sink, agent_events.tool_end(tool, summary))
        return _AgentObservation(tool, summary)

    def _agent_loop_tool_input(
        self, request: AgentChatRequest, tool: str, action: _AgentLoopAction
    ) -> dict[str, Any]:
        top_k = _clamp_top_k(
            action.top_k
            if action.top_k is not None
            else request.top_k
            if request.top_k is not None
            else DEFAULT_CHAT_SEARCH_RESULTS
        )
        if tool in ("wiki.search", "source.search", "graph.search", "web.search", "anytxt.search"):
            query = (action.query or "").strip()
            if not query:
                raise ValueError(f"{tool} requires query")
            include_content = (
                action.include_content
                if action.include_content is not None
                else request.include_content
            )
            return {
                "query": query,
                "topK": top_k,
                "includeContent": include_content is True,
            }
        if tool == "wiki.read_page":
            path = (action.path or "").strip()
            if not path:
                raise ValueError("wiki.read_page requires path")
            return {"path": path}
        if tool == "skill.read_file":
            path = (action.path or "").strip()
            if not path:
                raise ValueError("skill.read_file requires path")
            skill = (action.skill or "").strip()
            return {"skill": skill or None, "path": path}
        if tool == "wiki.write_page":
            path = (action.path or "").strip()
            if not path:
                raise ValueError("wiki.write_page requires path")
            content = (action.content or "").strip()
            if not content:
                raise ValueError("wiki.write_page requires content")
            return {
                "path": path,
                "content": content,
                "allowOverwrite": action.allow_overwrite is True,
            }
        if tool in ("workspace.write_file", "workspace.append_file"):
            tool_name = action.tool or "workspace.write_file"
            path = (action.path or "").strip()
            if not path:
                raise ValueError(f"{tool_name} requires path")
            if action.content is None:
                raise ValueError(f"{tool_name} requires content")
            return {"path": path, "content": action.content}
        if tool == "shell.exec":
            raw_command = action.command if action.command is not None else action.query
            command = (raw_command or "").strip()
            if not command:
                raise ValueError("shell.exec requires command")
            return {"command": command, "timeoutSeconds": action.timeout_seconds}
        raise ValueError(f"Unknown Agent tool: {tool}")

    def _record_loop_tool_success(
        self,
        tool: str,
        value: Any,
        references: list[dict[str, Any]],
        events: list[dict[str, Any]],
        event_sink: EventSink | None,
        tool_input: Mapping[str, Any] | None = None,
    ) -> str:
        if tool == "wiki.search":
            try:
                search = _wiki_search_output(value)
            except ValueError as err:
                raise ValueError(f"Invalid wiki.search result: {err}") from err
            count = len(search["references"])
            added = 0
            for ref in search["references"]:
                if _push_unique_reference(references, events, event_sink, ref):
                    added += 1
            return (
                f"{count} result(s), {added} new, mode={search['mode']}, "
                f"tokenHits={search['tokenHits']}, vectorHits={search['vectorHits']}, "
                f"graphHits={search['graphHits']}"
            )
        if tool in ("source.search", "graph.search", "web.search", "anytxt.search"):
            try:
                found = _references_from_value(value)
            except ValueError as err:
                raise ValueError(f"Invalid {tool} result: {err}") from err
            count = len(found)
            added = 0
            for ref in found:
                if _push_unique_reference(references, events, event_sink, ref):
                    added += 1
            return f"{count} result(s), {added} new"
        if tool == "wiki.read_page":
            data = _as_mapping(value)
            raw_page_path = data.get("path")
            page_path = raw_page_path if isinstance(raw_page_path, str) else None
            if page_path is None:
                page_path = str((tool_input or {}).get("path") or "wiki page")
            raw_page_content = data.get("content")
            page_content = raw_page_content if isinstance(raw_page_content, str) else ""
            summary = (
                f"read {page_path}\n"
                f"{trim_chars(collapse_whitespace(page_content), 4_000)}"
            )
            context = data.get("knowledgeContext")
            if context is not None:
                summary += "\nKnowledge context: " + trim_chars(
                    _canonical_json(context), 2_000
                )
            return summary
        if tool == "skill.read_file":
            data = _as_mapping(value)
            raw_skill = data.get("skill")
            skill_name = raw_skill if isinstance(raw_skill, str) else "skill"
            raw_skill_path = data.get("path")
            skill_path = raw_skill_path if isinstance(raw_skill_path, str) else "file"
            raw_skill_content = data.get("content")
            skill_content = raw_skill_content if isinstance(raw_skill_content, str) else ""
            return (
                f"read {skill_name}:{skill_path}\n"
                f"{trim_chars(collapse_whitespace(skill_content), 4_000)}"
            )
        if tool == "wiki.write_page":
            try:
                output = _wiki_write_output(value)
            except ValueError as err:
                raise ValueError(f"Invalid wiki.write_page result: {err}") from err
            ref = output["reference"]
            _emit_event(
                events,
                event_sink,
                agent_events.file_changed(
                    ref["path"],
                    "wiki.write_page",
                    output["existed_before"],
                    output["previous_content"],
                ),
            )
            _push_unique_reference(references, events, event_sink, ref)
            return f"wrote {ref['path']}"
        if tool in ("workspace.write_file", "workspace.append_file"):
            try:
                output = _workspace_write_output(value)
            except ValueError as err:
                raise ValueError(f"Invalid {tool} result: {err}") from err
            path = output["path"]
            size = output["bytes"]
            action_label = "updated" if tool == "workspace.append_file" else "written"
            _emit_event(
                events,
                event_sink,
                agent_events.file_changed(
                    path, tool, output["existed_before"], output["previous_content"]
                ),
            )
            ref = reference(
                _file_name(path) or path,
                path,
                "workspace",
                snippet=f"Generated file {action_label} by Agent ({size} bytes).",
            )
            _push_unique_reference(references, events, event_sink, ref)
            verb = "appended" if tool == "workspace.append_file" else "wrote"
            return f"{verb} {path} ({size} bytes)"
        if tool == "shell.exec":
            try:
                output = _shell_exec_output(value)
            except ValueError as err:
                raise ValueError(f"Invalid shell.exec result: {err}") from err
            for generated in output["generatedFiles"]:
                ref = reference(
                    _file_name(generated["path"]) or generated["path"],
                    generated["path"],
                    "workspace",
                    snippet=(
                        "Generated file written by shell.exec "
                        f"({generated['bytes']} bytes)."
                    ),
                )
                _push_unique_reference(references, events, event_sink, ref)
            generated_summary = (
                ""
                if not output["generatedFiles"]
                else "\nGenerated files:\n"
                + "\n".join(f"- {item['path']}" for item in output["generatedFiles"])
            )
            return (
                f"`{output['command']}` exit={_debug_option_int(output['exitCode'])} "
                f"timedOut={_rust_bool(output['timedOut'])}\n"
                f"stdout:\n{trim_chars(output['stdout'], 8_000)}\n"
                f"stderr:\n{trim_chars(output['stderr'], 4_000)}"
                + generated_summary
            )
        return _canonical_json(value)

    async def _plan_tools_with_model(
        self,
        message: str,
        mode: AgentMode,
        tools: AgentToolOptions,
        skills: list[AgentSkill],
        skill_mode: AgentSkillMode,
        cancellation: AgentCancellationToken | None,
    ) -> _ModelToolPlan:
        skills_enabled = bool(skills)
        if not _should_plan_tools_with_model(message, mode, tools, skills_enabled):
            return _ModelToolPlan()
        config = self.llm_config
        if config is None or not config.is_usable_for_backend_http():
            return _ModelToolPlan()
        _check_cancel(cancellation)
        available = ["wiki.search", "source.search", "graph.search", "wiki.write_page"]
        if tools.web:
            available.append("web.search")
        if tools.anytxt:
            available.append("anytxt.search")
        if skills_enabled:
            available.append("skill.read_file")
            available.append("workspace.write_file")
            available.append("shell.exec")
        system = "You are an agent tool planner. Return only compact JSON. Do not explain."
        skill_context = _render_skill_planner_context(skills, skill_mode)
        workspace = agent_workspace_display(self.project_path)
        user = _build_planner_user(message, skill_context, workspace, available)
        async with LlmClient(config) as base:
            client = base.structured_task_config(_agent_structured_max_tokens(skills_enabled))
            raw = await _generate_with_cancellation(client, system, user, [], cancellation)
        return _parse_model_tool_plan(raw)

    # -- shared plumbing ---------------------------------------------------

    def _tool_context(self) -> Any:
        module = _tools()
        return module.ToolContext(
            project_path=self.project_path,
            embedding_config=self.embedding_config,
            web_search_config=self.web_search_config,
            anytxt_config=self.anytxt_config,
        )

    async def _execute_builtin(self, tool: str, tool_input: dict[str, Any]) -> Any:
        module = _tools()
        return await module.execute_tool(tool, tool_input, self._tool_context())


def _read_wiki_page_async_target(project_path: str, rel_path: str) -> str:
    """Indirection so the deep-mode excerpt reads can run in a worker thread."""
    return _tools().read_wiki_page(project_path, rel_path)


# ---------------------------------------------------------------------------
# Budgets, labels and routing helpers
# ---------------------------------------------------------------------------


def _agent_structured_max_tokens(has_skills: bool) -> int:
    return AGENT_SKILL_STRUCTURED_MAX_TOKENS if has_skills else AGENT_STRUCTURED_MAX_TOKENS


def _is_shell_approval_required_observation(observation: _AgentObservation) -> bool:
    return observation.tool == SHELL_APPROVAL_REQUIRED_OBSERVATION


def _is_skill_preference_probe_command(command: str) -> bool:
    lower = _ascii_lower(command)
    return ("extend.md" in lower or "baoyu-skills" in lower) and (
        "test -f" in lower or "test-path" in lower
    )


def _skipped_skill_preference_probe_summary(command: str) -> str:
    return (
        "Skipped optional skill preference probe instead of running shell command:\n"
        f"`{command}`\n"
        "No EXTEND.md preferences were loaded. Continue with the selected skill using its "
        "defaults, and do not retry this probe."
    )


def _should_plan_tools_with_model(
    message: str,
    mode: AgentMode,
    tools: AgentToolOptions,
    skills_enabled: bool,
) -> bool:
    if mode == AgentMode.FAST:
        return False
    has_available_tool = tools.wiki or tools.web or tools.anytxt or skills_enabled
    return bool(message.strip()) and has_available_tool


def _project_context_for_retrieval_mode(
    project: Any, retrieval_mode: AgentRetrievalMode
) -> Any:
    if retrieval_mode == AgentRetrievalMode.FAITHFUL:
        # Faithful-source mode must enforce its evidence boundary before prompt
        # construction. overview.md is generated knowledge, and schema.md can
        # contain domain descriptions; asking the model to ignore either would
        # be a soft guarantee rather than source-only context isolation.
        project.overview = None
        project.schema = None
    return project


def _agent_loop_iteration_budget(mode: AgentMode, has_skills: bool) -> int:
    if not has_skills:
        if mode == AgentMode.FAST:
            return 4
        if mode == AgentMode.DEEP:
            return 12
        return MAX_AGENT_TOOL_ITERATIONS
    if mode == AgentMode.FAST:
        return 8
    if mode == AgentMode.DEEP:
        return 20
    return 16


def _agent_loop_retrieval_budget(
    mode: AgentMode,
    retrieval_mode: AgentRetrievalMode,
    has_explicit_skills: bool,
) -> int:
    if retrieval_mode == AgentRetrievalMode.FAITHFUL:
        if mode == AgentMode.FAST:
            return 2
        if mode == AgentMode.DEEP:
            return 5
        return 3
    if retrieval_mode == AgentRetrievalMode.SMART:
        if mode == AgentMode.FAST:
            return 3
        if mode == AgentMode.DEEP:
            return 6
        return 4
    if mode == AgentMode.FAST:
        base = 2
    elif mode == AgentMode.DEEP:
        base = 8
    else:
        base = 4
    return base + 4 if has_explicit_skills else base


def _is_agent_retrieval_tool(tool: str) -> bool:
    return tool in _RETRIEVAL_TOOLS


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return str(value)


def _retrieval_signature(
    tool: str, input_value: Mapping[str, Any], mode: AgentRetrievalMode
) -> str:
    if mode == AgentRetrievalMode.STANDARD:
        return f"{tool}:{_canonical_json(input_value)}"
    normalized: dict[str, Any] = dict(input_value)
    query = normalized.get("query")
    if isinstance(query, str):
        normalized["query"] = _compact_query(query.lower())
    return f"{tool}:{_canonical_json(normalized)}"


def _compact_query(value: str) -> str:
    parts: list[str] = []
    current: list[str] = []
    for ch in value:
        if ch.isspace() or ch in _ASCII_PUNCTUATION:
            if current:
                parts.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current))
    return " ".join(parts)


def _smart_evidence_count(references: Sequence[Mapping[str, Any]]) -> int:
    return len(
        {f"{ref.get('kind', '')}:{ref.get('path', '')}" for ref in references}
    )


def _retrieval_added_evidence(
    tool: str,
    summary: str,
    reference_count_before: int,
    reference_count_after: int,
) -> bool:
    if reference_count_after > reference_count_before:
        return True
    if tool == "wiki.read_page":
        head, separator, content = summary.partition("\n")
        del head
        return bool(separator) and bool(content.strip())
    return False


def _should_fallback_wiki_search(
    planner_unavailable_or_failed: bool,
    tools: AgentToolOptions,
    skills_empty: bool,
) -> bool:
    return planner_unavailable_or_failed and tools.wiki and skills_empty


def _mode_label(mode: AgentMode) -> str:
    value = mode.value if isinstance(mode, AgentMode) else str(mode)
    if value == "fast":
        return "fast"
    if value == "deep":
        return "deep"
    if value == "local_first":
        return "local_first"
    return "standard"


def _mode_value(mode: AgentMode) -> str:
    return mode.value if isinstance(mode, AgentMode) else str(mode)


# ---------------------------------------------------------------------------
# Prompt construction (text copied verbatim from runtime.rs)
# ---------------------------------------------------------------------------


def _build_agent_loop_system(base_system: str, retrieval_mode: AgentRetrievalMode) -> str:
    if retrieval_mode == AgentRetrievalMode.SMART:
        smart_retrieval = "\nSmart retrieval is enabled. Treat retrieval as a bounded evidence loop: after every observation, identify only the unresolved evidence gap, then either issue one concise revised retrieval action or answer. Prefer reading/following already discovered pages before broadening the query. Do not repeat equivalent queries. Stop as soon as the available evidence supports a cited answer; optional background is not a reason to continue."
    else:
        smart_retrieval = ""
    if retrieval_mode == AgentRetrievalMode.FAITHFUL:
        faithful_retrieval = "\nFaithful-source mode is enabled by explicit user choice. Answer only from raw source excerpts returned by source.search or explicitly attached source files. Preserve quoted wording exactly and cite the source path beside every quotation or factual claim. Clearly distinguish verbatim quotations from explanation. Generated wiki pages, graph context, web results, AnyTXT results, and unsupported background knowledge are not evidence in this mode. If the available excerpts are insufficient, state that limitation instead of reconstructing or guessing."
        retrieval_example = '1. {"action":"tool","tool":"source.search","query":"..."}'
    else:
        faithful_retrieval = ""
        retrieval_example = '1. {"action":"tool","tool":"wiki.search","query":"..."}'
    lines = [
        f"{base_system}",
        "",
        "Agent loop protocol:",
        "Return only compact JSON. Do not wrap it in markdown.",
        "Choose exactly one action per turn:",
        retrieval_example,
        '2. {"action":"tool","tool":"user.ask","title":"...","description":"...","fields":[{"id":"choice","type":"single","label":"...","options":[{"label":"...","value":"...","recommended":true}]}]}',
        '3. {"action":"tool","tool":"workspace.write_file","path":"cover-image/cover.svg","content":"..."}',
        '3b. {"action":"tool","tool":"workspace.append_file","path":"deck/index.html","content":"..."}',
        '4. {"action":"final","answer":"..."}',
        "Use tools when they are useful, then wait for the observation in the next turn before deciding the next step.",
        '\tDo not return natural-language plans such as "I need to read..." or "Let me search...". If you intend to read/search/write/run something, return the matching tool JSON action in this turn.',
        "\tDo not merely announce that you will use a skill or tool. If a skill references a file under its own directory, call skill.read_file with a relative path. If a skill requires an actual command-line generation step, call shell.exec.",
        "\tUse skill.read_file for skill Markdown/reference files. Do not use shell.exec, test, cat, or ls merely to inspect skill files or optional preference files.",
        "\tUse user.ask when a skill or task needs structured user choices, text input, confirmations, or multiple fields before it can continue. Do not simulate this by writing plain-text questions when a structured form is appropriate.",
        "\tUse workspace.write_file for generated artifacts such as SVG, HTML, Markdown drafts, JSON, or scripts. For large HTML/PPT files, first call workspace.write_file with an empty or small opening chunk, then call workspace.append_file with subsequent chunks, and finish only after the file contains closing tags such as </html>. Do not inline large heredocs or generated file bodies inside shell.exec JSON.",
        "\tDo not claim that a generated file exists until a workspace.write_file or shell.exec observation confirms it. In the final answer, mention only observed generated file paths.",
        "\tConverge quickly. Do not keep reading optional references, running optional validation, or polishing after the requested deliverable has been written. Prefer final as soon as the core user request is satisfied.",
        "\tOnly use shell.exec when active skill instructions or the user's explicit request require command-line work after files have been written with workspace.write_file. Generated files must be written under the Agent workspace described above. Commands whose explicit file paths stay inside the Agent workspace can run without an approval prompt; commands that mention external paths, home directories, downloads, temp folders, or network URLs require approval.",
        "Use wiki.write_page only when the user explicitly asks to create or update a wiki page. Existing pages are create-only unless allowOverwrite is explicitly justified by the user's request."
        + smart_retrieval
        + faithful_retrieval,
    ]
    return "\n".join(lines)


def _build_agent_final_system(base_system: str, retrieval_mode: AgentRetrievalMode) -> str:
    faithful_retrieval = (
        " Faithful-source mode remains in force: use only raw source excerpts or explicitly "
        "attached source files as evidence, cite their paths, preserve quotations exactly, and "
        "disclose insufficient evidence rather than guessing."
        if retrieval_mode == AgentRetrievalMode.FAITHFUL
        else ""
    )
    return (
        f"{base_system}\n\n"
        "The retrieval phase is complete. No tools are available now. Answer the user's latest "
        "request directly using the permitted context and tool observations already provided."
        f"{faithful_retrieval} Return only compact JSON in the form "
        '{"action":"final","answer":"..."}. Do not request, announce, or simulate another search '
        "or file read."
    )


def _build_agent_final_user(base_user: str, observations: Sequence[_AgentObservation]) -> str:
    out = base_user
    if observations:
        out += "\n\nCompleted tool observations:\n"
        out += _render_observations(observations)
    out += "\n\nProvide the final answer now. No further tool action is permitted."
    return out


def _forced_final_answer(
    raw: str,
    action: _AgentLoopAction,
    references: Sequence[Mapping[str, Any]],
) -> str:
    if action.action.lower() == "final" and action.answer is not None and action.answer.strip():
        return action.answer.strip()
    trimmed = raw.strip()
    if trimmed and not _looks_like_agent_tool_json(trimmed):
        return trimmed
    if not references:
        return "I could not find enough project context to answer this request reliably."
    answer = "I found the following relevant project context:\n"
    for ref in list(references)[:8]:
        answer += "- "
        answer += str(ref.get("title", ""))
        answer += " ("
        answer += str(ref.get("path", ""))
        answer += ")"
        snippet = ref.get("snippet")
        if isinstance(snippet, str):
            answer += ": "
            answer += trim_chars(collapse_whitespace(snippet), 320)
        answer += "\n"
    return answer


def _build_agent_loop_user(
    base_user: str,
    request: AgentChatRequest,
    skills: Sequence[AgentSkill],
    observations: Sequence[_AgentObservation],
    iteration: int,
    max_iterations: int,
    has_generated_workspace_file: bool,
) -> str:
    out = base_user
    out += "\n\nAvailable Agent tools for this turn:\n"
    if request.tools.wiki:
        if request.retrieval_mode == AgentRetrievalMode.FAITHFUL:
            out += (
                "- source.search: search raw source excerpts. This is the only retrieval tool "
                "permitted in faithful-source mode.\n"
            )
        else:
            out += "- wiki.search: retrieve wiki pages for factual or topical questions.\n"
            out += "- wiki.read_page: read a specific wiki markdown page by path.\n"
            out += "- source.search: search raw source snippets.\n"
            out += (
                "- graph.search: retrieve relationships, neighbors, backlinks, dependencies, and "
                "connections between entities. Prefer it for relational questions and query with "
                "concise entity or concept names.\n"
            )
            out += "- wiki.write_page: create a wiki markdown page when explicitly requested.\n"
    if request.tools.web and request.retrieval_mode != AgentRetrievalMode.FAITHFUL:
        out += "- web.search: search external web sources.\n"
    if request.tools.anytxt and request.retrieval_mode != AgentRetrievalMode.FAITHFUL:
        out += "- anytxt.search: search files indexed by AnyTXT.\n"
    if skills:
        out += (
            "- skill.read_file: read a Markdown/reference file from an active skill directory by "
            "relative path. Prefer this over shell.exec for skill references.\n"
        )
        out += (
            "- user.ask: pause and show the user a structured form with single-choice, "
            "multi-choice, text, textarea, or confirmation fields when an active skill needs user "
            "input.\n"
        )
        out += (
            "- workspace.write_file: write generated artifacts under agent-workspace by relative "
            "path. For large HTML/PPT, initialize the file and then append chunks.\n"
        )
        out += (
            "- workspace.append_file: append content to a generated artifact under "
            "agent-workspace. Prefer this for large HTML/PPT after workspace.write_file.\n"
        )
        out += (
            "- shell.exec: run a command from the Agent workspace when a selected/available skill "
            "requires command-line work. Workspace-local commands can run directly; external "
            "paths or network access require approval.\n"
        )
    if not observations:
        out += "\nTool observations so far: none.\n"
    else:
        out += "\nTool observations so far:\n"
        out += _render_observations(observations)
        out += "\n"
    step_number = iteration + 1
    remaining_after_this = max(0, max_iterations - step_number)
    out += (
        f"\nIteration budget: step {step_number} of {max_iterations}. You have "
        f"{remaining_after_this} step(s) after this response.\n"
    )
    if has_generated_workspace_file:
        out += (
            "A generated workspace file has already been observed. If it satisfies the core "
            "request, return final now with the file path. Do not spend remaining steps on "
            "optional validation or extra reference reads unless the user explicitly required "
            "them.\n"
        )
    if remaining_after_this <= 2:
        out += (
            "Budget is nearly exhausted. Return final now if any useful answer or generated file "
            "exists. Use at most one more tool only when it is strictly required to complete or "
            "close an already-started file; skip optional checks, optional reads, and style "
            "polishing.\n"
        )
    out += (
        "\nReturn the next JSON action now. Prefer "
        '{"action":"final","answer":"..."} whenever the core request is already satisfied.'
    )
    return out


# ---------------------------------------------------------------------------
# Agent loop action parsing
# ---------------------------------------------------------------------------


def _parse_agent_loop_action(raw: str) -> _AgentLoopAction:
    trimmed = raw.strip()
    candidates: list[str] = [trimmed]
    extracted = _extract_json_object(trimmed)
    if extracted is not None and extracted != trimmed:
        candidates.append(extracted)
    for text in candidates:
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if not isinstance(data, Mapping):
            continue
        try:
            return _normalize_agent_loop_action(_action_from_dict(data))
        except ValueError:
            continue
    if _looks_like_agent_tool_json(trimmed):
        return _AgentLoopAction(
            action="invalid_tool_json",
            answer=(
                "Invalid or truncated Agent tool JSON. Return one complete compact JSON object. "
                "For large generated files, initialize with workspace.write_file and continue "
                "with workspace.append_file chunks instead of putting the whole file or heredocs "
                "in one JSON object."
            ),
        )
    return _AgentLoopAction(
        action="invalid_tool_json",
        answer=(
            "Agent loop responses must be compact JSON. Return either a tool action like "
            '{"action":"tool","tool":"wiki.read_page","path":"..."} or a final action like '
            '{"action":"final","answer":"..."}. Do not return plain text.'
        ),
    )


def _action_from_dict(data: Mapping[str, Any]) -> _AgentLoopAction:
    action_text = ""
    if "action" in data:
        raw_action = data["action"]
        if not isinstance(raw_action, str):
            raise ValueError("invalid type for field `action`")
        action_text = raw_action
    return _AgentLoopAction(
        action=action_text,
        tool=_opt_field(data, "tool", str),
        answer=_opt_field(data, "answer", str),
        title=_opt_field(data, "title", str),
        description=_opt_field(data, "description", str),
        query=_opt_field(data, "query", str),
        skill=_opt_field(data, "skill", str),
        command=_opt_field(data, "command", str),
        timeout_seconds=_opt_field(data, "timeoutSeconds", int),
        path=_opt_field(data, "path", str),
        content=_opt_field(data, "content", str),
        allow_overwrite=_opt_field(data, "allowOverwrite", bool),
        include_content=_opt_field(data, "includeContent", bool),
        top_k=_opt_field(data, "topK", int),
        fields=data.get("fields"),
        questions=data.get("questions"),
    )


def _opt_field(data: Mapping[str, Any], key: str, expected: type) -> Any:
    if key not in data:
        return None
    value = data[key]
    if value is None:
        return None
    if expected is int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"invalid type for field `{key}`")
        return value
    if not isinstance(value, expected):
        raise ValueError(f"invalid type for field `{key}`")
    return value


def _looks_like_agent_tool_json(value: str) -> bool:
    trimmed = value.lstrip()
    return trimmed.startswith("{") and (
        '"action"' in trimmed or '"tool"' in trimmed or '"command"' in trimmed
    )


def _normalize_agent_loop_action(action: _AgentLoopAction) -> _AgentLoopAction:
    trimmed_action = action.action.strip()
    if action.tool is None and _is_agent_loop_tool_name(trimmed_action):
        action.tool = trimmed_action
        action.action = "tool"
    if action.tool is not None and _is_agent_loop_tool_name(action.tool):
        action.action = "tool"
    if not action.action.strip():
        action.action = "tool" if action.tool is not None else "final"
    if action.tool is not None and _is_user_ask_tool(action.tool):
        action.tool = "user.ask"
    return action


def _is_agent_loop_tool_name(value: str) -> bool:
    return value in _LOOP_TOOL_NAMES


def _is_user_ask_tool(tool: str) -> bool:
    return tool.strip() in _USER_ASK_NAMES


# ---------------------------------------------------------------------------
# user.ask sanitisation
# ---------------------------------------------------------------------------


def _sanitize_user_input_request(action: _AgentLoopAction) -> dict[str, Any]:
    raw_fields = action.fields if action.fields is not None else action.questions
    if raw_fields is None:
        raise ValueError("user.ask requires fields or questions")
    if not isinstance(raw_fields, list):
        raise ValueError("user.ask fields must be an array")
    fields: list[dict[str, Any]] = []
    used_field_ids: set[str] = set()
    for idx, value in enumerate(raw_fields[:MAX_USER_INPUT_FIELDS]):
        field_value = _sanitize_user_input_field(value, idx)
        if field_value is None:
            continue
        field_value["id"] = _unique_user_input_key(
            used_field_ids, str(field_value["id"]), idx
        )
        fields.append(field_value)
    if not fields:
        raise ValueError("user.ask requires at least one valid field")
    title = _clean_user_input_text(
        action.title if action.title is not None else "Input required"
    ) or "Input required"
    description = _clean_user_input_text(
        action.description
        if action.description is not None
        else "Please provide the requested information so the Agent can continue."
    )
    request_payload: dict[str, Any] = {
        "requestId": str(uuid.uuid4()),
        "title": title,
        "fields": fields,
    }
    if description is not None:
        request_payload["description"] = description
    return request_payload


def _sanitize_user_input_field(value: Any, idx: int) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    raw_type = value.get("type")
    if not isinstance(raw_type, str):
        raw_type = value.get("kind")
    if not isinstance(raw_type, str):
        raw_type = "single"
    try:
        field_type = _normalize_user_input_field_type(raw_type)
    except ValueError:
        return None
    raw_id = value.get("id")
    if not isinstance(raw_id, str):
        raw_id = value.get("name")
    field_id = _clean_user_input_id(raw_id) if isinstance(raw_id, str) else None
    if field_id is None:
        field_id = f"field_{idx + 1}"
    raw_label = value.get("label")
    if not isinstance(raw_label, str):
        raw_label = value.get("question")
    if not isinstance(raw_label, str):
        raw_label = value.get("header")
    label = _clean_user_input_text(raw_label) if isinstance(raw_label, str) else None
    if not label:
        label = f"Question {idx + 1}"
    description = _clean_user_input_text(
        value["description"] if isinstance(value.get("description"), str) else ""
    )
    placeholder = _clean_user_input_text(
        value["placeholder"] if isinstance(value.get("placeholder"), str) else ""
    )
    used_option_values: set[str] = set()
    options: list[dict[str, Any]] = []
    raw_options = value.get("options")
    if isinstance(raw_options, list):
        for option_idx, item in enumerate(raw_options[:MAX_USER_INPUT_OPTIONS]):
            option = _sanitize_user_input_option(item)
            if option is None:
                continue
            option["value"] = _unique_user_input_key(
                used_option_values, str(option["value"]), option_idx
            )
            options.append(option)
    if field_type in ("single", "multi") and not options:
        return None
    default_value: Any = None
    if "defaultValue" in value:
        default_value = value["defaultValue"]
    elif "default" in value:
        default_value = value["default"]
    if default_value is not None and not _validate_user_input_default(
        field_type, default_value, options
    ):
        default_value = None
    field_payload: dict[str, Any] = {
        "id": field_id,
        "type": field_type,
        "label": label,
    }
    if description is not None:
        field_payload["description"] = description
    if placeholder is not None:
        field_payload["placeholder"] = placeholder
    if options:
        field_payload["options"] = options
    if default_value is not None:
        field_payload["defaultValue"] = default_value
    return field_payload


def _normalize_user_input_field_type(value: str) -> str:
    trimmed = value.strip()
    if trimmed in ("single", "singleChoice", "radio", "select"):
        return "single"
    if trimmed in ("multi", "multiChoice", "checkbox", "checkboxes"):
        return "multi"
    if trimmed in ("text", "input"):
        return "text"
    if trimmed in ("textarea", "longText"):
        return "textarea"
    if trimmed in ("confirm", "boolean", "switch"):
        return "confirm"
    raise ValueError(f"Unsupported user.ask field type: {trimmed}")


def _sanitize_user_input_option(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    raw_label = value.get("label")
    if not isinstance(raw_label, str):
        raw_label = value.get("title")
    if not isinstance(raw_label, str):
        return None
    label = _clean_user_input_text(raw_label)
    if not label:
        return None
    raw_value = value.get("value")
    cleaned_value = _clean_user_input_text(raw_value) if isinstance(raw_value, str) else None
    option: dict[str, Any] = {"label": label, "value": cleaned_value or label}
    description = _clean_user_input_text(
        value["description"] if isinstance(value.get("description"), str) else ""
    )
    if description is not None:
        option["description"] = description
    recommended = value.get("recommended")
    if isinstance(recommended, bool):
        option["recommended"] = recommended
    return option


def _unique_user_input_key(used: set[str], base: str, idx: int) -> str:
    if base not in used:
        used.add(base)
        return base
    for suffix in range(2, MAX_USER_INPUT_FIELDS + MAX_USER_INPUT_OPTIONS + 3):
        candidate = f"{base}_{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
    fallback = f"field_{idx + 1}"
    if fallback not in used:
        used.add(fallback)
        return fallback
    return f"field_{idx + 1}_{len(used) + 1}"


def _validate_user_input_default(
    field_type: str, value: Any, options: Sequence[Mapping[str, Any]]
) -> bool:
    values = {str(option.get("value", "")) for option in options}
    if field_type == "single":
        return isinstance(value, str) and value in values
    if field_type == "multi":
        if not isinstance(value, list):
            return False
        return all(isinstance(item, str) and item in values for item in value)
    if field_type in ("text", "textarea"):
        return isinstance(value, str)
    if field_type == "confirm":
        return isinstance(value, bool)
    return False


def _clean_user_input_text(value: str) -> str | None:
    cleaned = "".join(
        ch for ch in value if ch not in "<>" and not _is_control(ch)
    )[:MAX_USER_INPUT_TEXT_CHARS].strip()
    return cleaned or None


def _clean_user_input_id(value: str) -> str | None:
    cleaned = "".join(
        ch for ch in value if (ch.isascii() and ch.isalnum()) or ch in ("_", "-")
    )[:64]
    return cleaned or None


def _is_control(ch: str) -> bool:
    return unicodedata.category(ch) == "Cc"


# ---------------------------------------------------------------------------
# Observation rendering and tool bookkeeping
# ---------------------------------------------------------------------------


def _render_observations(observations: Sequence[_AgentObservation]) -> str:
    if not observations:
        return ""
    rendered = (
        f"{idx + 1}. {observation.tool}:\n{trim_chars(observation.summary, 8_000)}"
        for idx, observation in enumerate(observations)
    )
    return "\n\n".join(rendered)


def _summarize_tool_input(tool: str, input_value: Mapping[str, Any]) -> str | None:
    if tool in ("wiki.search", "source.search", "graph.search", "web.search", "anytxt.search"):
        value = input_value.get("query")
        return value if isinstance(value, str) else None
    if tool in (
        "wiki.read_page",
        "wiki.write_page",
        "workspace.write_file",
        "workspace.append_file",
        "skill.read_file",
    ):
        value = input_value.get("path")
        return value if isinstance(value, str) else None
    if tool == "shell.exec":
        value = input_value.get("command")
        return value if isinstance(value, str) else None
    return None


def _record_loop_tool_rejection(
    tool: str,
    error: str,
    tool_events: list[dict[str, Any]],
    events: list[dict[str, Any]],
    event_sink: EventSink | None,
) -> _AgentObservation:
    _tool_emit_event(tool_events, tool_event(tool, "failed", error))
    _emit_event(events, event_sink, agent_events.tool_end(tool, f"rejected: {error}"))
    return _AgentObservation(tool, f"rejected: {error}")


def _push_unique_reference(
    references: list[dict[str, Any]],
    events: list[dict[str, Any]],
    event_sink: EventSink | None,
    ref: Mapping[str, Any],
) -> bool:
    if any(
        existing.get("kind") == ref.get("kind") and existing.get("path") == ref.get("path")
        for existing in references
    ):
        return False
    _emit_event(events, event_sink, agent_events.reference_added(ref))
    references.append(dict(ref))
    return True


def _agent_iteration_limit_answer(
    max_iterations: int,
    observation_count: int,
    references: Sequence[Mapping[str, Any]],
) -> str:
    seen_paths: set[str] = set()
    workspace_paths: list[str] = []
    for ref in references:
        if ref.get("kind") != "workspace":
            continue
        path = str(ref.get("path", ""))
        if not path.strip():
            continue
        if path in seen_paths:
            continue
        seen_paths.add(path)
        workspace_paths.append(path)

    if not workspace_paths:
        return (
            f"The Agent reached the tool-iteration limit after {max_iterations} step(s). It "
            f"gathered {observation_count} tool observation(s), but did not produce a final "
            "answer. Please narrow the request or ask it to continue from the latest result."
        )

    # Skills can successfully write deliverables and then spend the remaining
    # budget on optional validation or reference reads. Report confirmed files
    # instead of turning a completed write into a false failure.
    answer = (
        f"The Agent reached the tool-iteration budget after {max_iterations} step(s), but it "
        "did generate file(s).\n\nGenerated files:\n"
    )
    for path in workspace_paths:
        answer += f"- {path}\n"
    answer += (
        "\nOpen the generated file reference(s) to preview them. Some optional validation or "
        "follow-up steps may not have completed."
    )
    return answer


def _require_tool_permission(
    tool: str,
    request: AgentChatRequest,
    permission_policy: PermissionPolicy,
) -> None:
    if (
        request.retrieval_mode == AgentRetrievalMode.FAITHFUL
        and tool in _FAITHFUL_DENIED_TOOLS
    ):
        raise PermissionError(
            f"{tool} is unavailable in faithful-source mode; use source.search"
        )
    if tool == "wiki.search":
        if not request.tools.wiki:
            raise PermissionError("wiki.search is disabled for this turn")
        permission_policy.require(AgentCapability.SEARCH_WIKI)
        return
    if tool in ("wiki.read_page", "graph.search"):
        if not request.tools.wiki:
            raise PermissionError(f"{tool} is disabled for this turn")
        permission_policy.require(AgentCapability.READ_PROJECT)
        return
    if tool == "source.search":
        if not request.tools.wiki:
            raise PermissionError("source.search is disabled for this turn")
        permission_policy.require(AgentCapability.READ_SOURCE)
        return
    if tool == "wiki.write_page":
        if not request.tools.wiki:
            raise PermissionError("wiki.write_page is disabled for this turn")
        permission_policy.require(AgentCapability.WRITE_WIKI)
        return
    if tool in ("workspace.write_file", "workspace.append_file"):
        permission_policy.require(AgentCapability.WRITE_WIKI)
        return
    if tool == "web.search":
        if not request.tools.web:
            raise PermissionError("web.search is disabled for this turn")
        permission_policy.require(AgentCapability.NETWORK)
        return
    if tool == "anytxt.search":
        if not request.tools.anytxt:
            raise PermissionError("anytxt.search is disabled for this turn")
        permission_policy.require(AgentCapability.NETWORK)
        return
    if tool == "deep_research.run":
        raise PermissionError(
            "deep_research.run is not available in the loop executor; use web.search, "
            "anytxt.search, source.search, and wiki.search directly"
        )
    if tool == "skill.read_file":
        permission_policy.require(AgentCapability.READ_PROJECT)
        return
    if tool == "shell.exec":
        permission_policy.require(AgentCapability.PROCESS)
        return
    raise PermissionError(f"Unknown Agent tool: {tool}")


# ---------------------------------------------------------------------------
# Skill file reads (resolution ladder copied from runtime.rs)
# ---------------------------------------------------------------------------


def _read_active_skill_file(
    skills: Sequence[AgentSkill], input_value: Mapping[str, Any]
) -> dict[str, Any]:
    if not skills:
        raise ValueError("skill.read_file requires an active skill")
    raw_path = input_value.get("path")
    requested_path = raw_path.strip() if isinstance(raw_path, str) else ""
    if not requested_path:
        raise ValueError("skill.read_file requires path")
    raw_skill = input_value.get("skill")
    requested_skill = raw_skill if isinstance(raw_skill, str) else None
    skill, relative_path = _resolve_skill_read_target(
        skills, requested_skill, requested_path
    )
    if not _is_safe_relative_skill_path(relative_path):
        raise ValueError(
            "skill.read_file path must be a safe relative path inside the skill directory"
        )
    base = Path(skill.base_dir)
    try:
        base_canon = base.resolve(strict=True)
    except OSError as err:
        raise ValueError(f"Failed to resolve skill directory: {err}") from err
    target = base / relative_path
    try:
        target_canon = target.resolve(strict=True)
    except OSError as err:
        raise ValueError(f"Failed to resolve skill file: {err}") from err
    if not target_canon.is_relative_to(base_canon):
        raise ValueError(
            "skill.read_file cannot read outside the active skill directory"
        )
    try:
        is_symlink = target_canon.is_symlink()
        is_file = target_canon.is_file()
        size = target_canon.stat().st_size
    except OSError as err:
        raise ValueError(f"Failed to inspect skill file: {err}") from err
    if is_symlink or not is_file:
        raise ValueError("skill.read_file target is not a regular file")
    if size > MAX_SKILL_REFERENCE_BYTES:
        raise ValueError(
            "skill.read_file target is too large "
            f"(max {MAX_SKILL_REFERENCE_BYTES} bytes)"
        )
    try:
        content = target_canon.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ValueError(f"Failed to read skill file as UTF-8 text: {err}") from err
    return {"skill": skill.name, "path": relative_path, "content": content}


def _resolve_skill_read_target(
    skills: Sequence[AgentSkill],
    requested_skill: str | None,
    requested_path: str,
) -> tuple[AgentSkill, str]:
    requested = (requested_skill or "").strip()
    if requested:
        skill = _select_active_skill_for_read(skills, requested)
        relative = _normalize_requested_path_for_skill(skill, requested_path)
        return skill, relative
    absolute_match = _resolve_absolute_skill_path(skills, requested_path)
    if absolute_match is not None:
        return absolute_match
    unique = _resolve_unique_existing_skill_path(skills, requested_path)
    if unique is not None:
        return unique, requested_path
    prefixed = _resolve_prefixed_skill_path(skills, requested_path)
    if prefixed is not None:
        return prefixed
    skill = _select_active_skill_for_read(skills, None)
    return skill, requested_path


def _normalize_requested_path_for_skill(skill: AgentSkill, requested_path: str) -> str:
    path = Path(requested_path)
    if path.is_absolute():
        try:
            target = path.resolve(strict=True)
        except OSError as err:
            raise ValueError(f"Failed to resolve skill file: {err}") from err
        try:
            base = Path(skill.base_dir).resolve(strict=True)
        except OSError as err:
            raise ValueError(f"Failed to resolve skill directory: {err}") from err
        if not target.is_relative_to(base):
            raise ValueError(
                "skill.read_file absolute path does not belong to requested skill"
            )
        try:
            relative = target.relative_to(base)
        except ValueError as err:
            raise ValueError(f"Failed to normalize skill path: {err}") from err
        return str(relative).replace("\\", "/")
    normalized = requested_path.strip().replace("\\", "/")
    if "/" in normalized:
        prefix, rest = normalized.split("/", 1)
        if _skill_matches_requested_name(skill, prefix):
            return rest
        if _skill_name_like(prefix):
            raise ValueError(
                "skill.read_file path prefix does not match requested skill"
            )
    if ":" in normalized:
        prefix, rest = normalized.split(":", 1)
        if _skill_matches_requested_name(skill, prefix):
            return rest.lstrip("/")
        if _skill_name_like(prefix):
            raise ValueError(
                "skill.read_file path prefix does not match requested skill"
            )
    return requested_path


def _resolve_absolute_skill_path(
    skills: Sequence[AgentSkill], requested_path: str
) -> tuple[AgentSkill, str] | None:
    path = Path(requested_path)
    if not path.is_absolute():
        return None
    try:
        target = path.resolve(strict=True)
    except OSError as err:
        raise ValueError(f"Failed to resolve skill file: {err}") from err
    for skill in skills:
        try:
            base = Path(skill.base_dir).resolve(strict=True)
        except OSError as err:
            raise ValueError(f"Failed to resolve skill directory: {err}") from err
        if target.is_relative_to(base):
            try:
                relative = str(target.relative_to(base)).replace("\\", "/")
            except ValueError as err:
                raise ValueError(f"Failed to normalize skill path: {err}") from err
            if relative:
                return skill, relative
    return None


def _resolve_prefixed_skill_path(
    skills: Sequence[AgentSkill], requested_path: str
) -> tuple[AgentSkill, str] | None:
    normalized = requested_path.strip().replace("\\", "/")
    split = _split_skill_path_prefix(normalized)
    if split is None:
        return None
    prefix, rest = split
    if not rest.strip():
        return None
    matched = [
        skill
        for skill in skills
        if _skill_matches_requested_name(skill, prefix)
        and (Path(skill.base_dir) / rest).exists()
    ]
    if len(matched) == 1:
        return matched[0], rest
    if not matched:
        return None
    raise ValueError(f"skill.read_file prefix is ambiguous: {prefix}")


def _split_skill_path_prefix(path: str) -> tuple[str, str] | None:
    if ":" in path:
        prefix, rest = path.split(":", 1)
        if _skill_name_like(prefix):
            return prefix, rest.lstrip("/")
    if "/" not in path:
        return None
    prefix, rest = path.split("/", 1)
    return prefix, rest


def _resolve_unique_existing_skill_path(
    skills: Sequence[AgentSkill], requested_path: str
) -> AgentSkill | None:
    if not _is_safe_relative_skill_path(requested_path):
        return None
    matches: list[AgentSkill] = []
    for skill in skills:
        base = Path(skill.base_dir)
        candidate = base / requested_path
        if not candidate.exists():
            continue
        try:
            base_canon = base.resolve(strict=True)
        except OSError as err:
            raise ValueError(f"Failed to resolve skill directory: {err}") from err
        try:
            candidate_canon = candidate.resolve(strict=True)
        except OSError as err:
            raise ValueError(f"Failed to resolve skill file: {err}") from err
        if candidate_canon.is_relative_to(base_canon):
            matches.append(skill)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        return None
    raise ValueError(f"skill.read_file path is ambiguous: {requested_path}")


def _select_active_skill_for_read(
    skills: Sequence[AgentSkill], requested: str | None
) -> AgentSkill:
    cleaned = (requested or "").strip()
    if not cleaned:
        if len(skills) == 1:
            return skills[0]
        raise ValueError(
            "skill.read_file requires skill when multiple skills are active"
        )
    for skill in skills:
        if _skill_matches_requested_name(skill, cleaned):
            return skill
    raise ValueError(f"Active skill not found: {cleaned}")


def _skill_matches_requested_name(skill: AgentSkill, requested: str) -> bool:
    requested_lower = _ascii_lower(requested)

    def folder_matches(path: str) -> bool:
        name = _pure_file_name(path)
        if not name:
            return False
        name_lower = _ascii_lower(name)
        return name_lower == requested_lower or name_lower.endswith(
            f"-{requested_lower}"
        )

    if _ascii_lower(skill.name) == requested_lower:
        return True
    if folder_matches(skill.base_dir):
        return True
    parent = PurePath(skill.location).parent.as_posix()
    return folder_matches(parent)


def _skill_name_like(value: str) -> bool:
    trimmed = value.strip()
    return (
        bool(trimmed)
        and "-" in trimmed
        and all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in trimmed)
    )


def _is_safe_relative_skill_path(path: str) -> bool:
    if not path:
        return False
    pure = PurePath(path)
    if pure.is_absolute():
        return False
    for part in pure.parts:
        if part in ("..", "/", "\\"):
            return False
        if len(part) == 2 and part[1] == ":":
            return False
    return True


# ---------------------------------------------------------------------------
# Planner rendering and plan parsing
# ---------------------------------------------------------------------------


def _build_planner_user(
    message: str,
    skill_context: str,
    workspace: str,
    available: Sequence[str],
) -> str:
    return (
        f"User request:\n{message}\n\n"
        f"Skill context:\n{skill_context}\n\n"
        f"Available tools: {', '.join(available)}\n\n"
        f"Agent workspace for generated files: {workspace}\n\n"
        'Return JSON exactly like {"toolCalls":[{"tool":"wiki.search","query":"short query"}]}. '
        "Use an empty array when no tool is needed. The skill context and tool list above are "
        "already available to the assistant; do not call wiki.search, source.search, "
        "graph.search, web.search, anytxt.search, skill.read_file, workspace.write_file, or "
        "shell.exec merely to list, explain, or summarize the currently available skills, "
        "tools, modes, or agent capabilities. Use wiki.search for factual or topical "
        "retrieval. Prefer graph.search for relationships, dependencies, neighborhoods, "
        "backlinks, or connections between entities; pass concise entity or concept names "
        "instead of the full question. The planner may select both when the answer needs page "
        "content and graph structure. Prefer web.search only for current/external "
        "information. Prefer anytxt.search only for user files outside the wiki. Use "
        "wiki.write_page only when the user explicitly asks to create a wiki page; include "
        "path under wiki/ ending in .md and full Markdown content. Existing pages are "
        "create-only by default; include allowOverwrite:true only when the user explicitly "
        "asks to overwrite or update an existing wiki page. Use skill.read_file for "
        "Markdown/reference files inside an active skill directory. Use workspace.write_file "
        "for generated artifacts under agent-workspace; do not inline large heredocs or "
        "generated file bodies inside shell.exec. Use shell.exec only when a relevant active "
        "skill requires a command-line operation after any large files have been written. "
        "shell.exec runs from the Agent workspace; commands that generate files must write "
        "them under that workspace and must not write to home, Desktop, Downloads, system "
        "temp folders, hidden app metadata folders, or skill installation folders."
    )


def _render_skill_planner_context(
    skills: Sequence[AgentSkill], skill_mode: AgentSkillMode
) -> str:
    if not skills:
        return "None"
    out = ""
    if skill_mode == AgentSkillMode.AUTO:
        out += (
            "The following enabled skills are optional. Use them only if they match the "
            "request. Inspect a SKILL.md location only after deciding the skill is relevant.\n"
        )
        out += "<available_skills>\n"
        for skill in list(skills)[:12]:
            out += "  <skill>\n"
            out += f"    <name>{_escape_planner_xml(skill.name)}</name>\n"
            out += f"    <description>{_escape_planner_xml(skill.description.strip())}</description>\n"
            out += f"    <location>{_escape_planner_xml(skill.location)}</location>\n"
            out += "  </skill>\n"
        out += "</available_skills>\n"
    else:
        out += "The following skills were explicitly selected by the user for this turn.\n"
        for skill in list(skills)[:8]:
            base_dir = _escape_planner_xml(skill.base_dir)
            instructions = _escape_planner_xml(
                trim_chars(skill.instructions.strip(), 1_200)
            )
            out += (
                f'<skill name="{_escape_planner_xml(skill.name)}" '
                f'location="{_escape_planner_xml(skill.location)}">\n'
                f"References are relative to {base_dir}.\n\n"
                f"{instructions}\n</skill>\n"
            )
    return trim_chars(out, 8_000)


def _escape_planner_xml(input_value: str) -> str:
    return (
        input_value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _parse_model_tool_plan(raw: str) -> _ModelToolPlan:
    json_text = (_extract_json_object(raw) or raw).strip()
    try:
        data = json.loads(json_text)
    except ValueError as err:
        raise ValueError(f"Invalid Agent tool plan JSON: {err}") from err
    if not isinstance(data, Mapping):
        raise ValueError(
            "Invalid Agent tool plan JSON: invalid type: expected an object"
        )
    raw_calls = data.get("toolCalls")
    if raw_calls is None:
        raw_calls = []
    if not isinstance(raw_calls, list):
        raise ValueError(
            "Invalid Agent tool plan JSON: invalid type for field `toolCalls`: expected an array"
        )
    calls: list[_ModelToolCall] = []
    try:
        for item in raw_calls:
            if not isinstance(item, Mapping):
                raise ValueError("invalid type: expected a tool call object")
            raw_tool = item.get("tool")
            if not isinstance(raw_tool, str):
                raise ValueError("missing field `tool`")
            calls.append(
                _ModelToolCall(
                    tool=raw_tool,
                    query=_opt_field(item, "query", str),
                    command=_opt_field(item, "command", str),
                    timeout_seconds=_opt_field(item, "timeoutSeconds", int),
                    path=_opt_field(item, "path", str),
                    content=_opt_field(item, "content", str),
                    allow_overwrite=_opt_field(item, "allowOverwrite", bool),
                )
            )
    except ValueError as err:
        raise ValueError(f"Invalid Agent tool plan JSON: {err}") from err
    return _ModelToolPlan(tool_calls=calls)


def _extract_json_object(raw: str) -> str | None:
    start = raw.find("{")
    if start < 0:
        return None
    end = raw.rfind("}")
    if end < 0 or end <= start:
        return None
    return raw[start : end + 1]


def _planned_tool_queries(plan: _ModelToolPlan, fallback_query: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for call in plan.tool_calls:
        tool = call.tool.strip()
        if tool not in _PLANNER_TOOLS:
            continue
        query = (call.query or "").strip() or fallback_query
        out.setdefault(tool, query)
    return out


# ---------------------------------------------------------------------------
# Shell approval heuristics
# ---------------------------------------------------------------------------


def _shell_command_from_call(call: _ModelToolCall) -> str | None:
    raw = call.command if call.command is not None else call.query
    if raw is None:
        raw = call.content
    command = (raw or "").strip()
    return command or None


def _is_shell_command_approved(command: str, approved: Sequence[str]) -> bool:
    trimmed = command.strip()
    return bool(trimmed) and any(item.strip() == trimmed for item in approved)


def _is_shell_command_allowed_without_prompt(
    command: str, approved: Sequence[str], project_path: str
) -> bool:
    return _is_shell_command_approved(command, approved) or _is_shell_command_scoped_to_agent_workspace(
        command, project_path
    )


def _is_shell_command_scoped_to_agent_workspace(command: str, project_path: str) -> bool:
    trimmed = command.strip()
    if not trimmed:
        return False
    lower = _ascii_lower(trimmed)
    if (
        "http://" in lower
        or "https://" in lower
        or "ftp://" in lower
        or "sftp://" in lower
        or "curl " in lower
        or lower.startswith("curl ")
        or "wget " in lower
        or lower.startswith("wget ")
        or "scp " in lower
        or lower.startswith("scp ")
        or "ssh " in lower
        or lower.startswith("ssh ")
        or "$(" in trimmed
        or "`" in trimmed
    ):
        return False

    workspace = agent_workspace_display(project_path)
    workspace_norm = _normalize_shell_path_for_compare(workspace)
    project_norm = _normalize_shell_path_for_compare(project_path)
    for token in _shell_command_tokens(trimmed):
        if not token:
            continue
        if _shell_token_mentions_external_location(token, workspace_norm, project_norm):
            return False
    return True


def _shell_token_mentions_external_location(
    token: str, workspace_norm: str, project_norm: str
) -> bool:
    token = token.strip("\"',;")
    if not token:
        return False
    lower = _ascii_lower(token)
    if (
        lower.startswith("~")
        or "$home" in lower
        or "${home" in lower
        or "%userprofile%" in lower
        or "%homepath%" in lower
        or "$xdg_" in lower
        or "${xdg_" in lower
        or "$tmp" in lower
        or "${tmp" in lower
        or "$temp" in lower
        or "${temp" in lower
    ):
        return True
    if (
        token == ".."
        or token.startswith("../")
        or "/../" in token
        or token.endswith("/..")
    ):
        return True
    candidates = [token]
    if "=" in token:
        candidates.append(token.split("=", 1)[1])
    for candidate in candidates:
        candidate = candidate.strip("\"'")
        if not candidate:
            continue
        if _is_shell_absolute_path(candidate):
            normalized = _normalize_shell_path_for_compare(candidate)
            in_workspace = normalized == workspace_norm or normalized.startswith(
                f"{workspace_norm}/"
            )
            project_workspace_prefix = f"{project_norm}/{AGENT_WORKSPACE_DIR}"
            in_project_workspace = normalized == project_workspace_prefix or normalized.startswith(
                f"{project_workspace_prefix}/"
            )
            if not in_workspace and not in_project_workspace:
                return True
    return False


def _shell_command_tokens(command: str) -> list[str]:
    tokens: list[str] = []
    current = ""
    quote: str | None = None
    for ch in command:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                current += ch
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch.isspace() or ch in ";|&()<>":
            if current:
                tokens.append(current)
                current = ""
        else:
            current += ch
    if current:
        tokens.append(current)
    return tokens


def _is_shell_absolute_path(value: str) -> bool:
    return (
        value.startswith("/")
        or value.startswith("\\\\")
        or (len(value) > 1 and value[1] == ":")
    )


def _normalize_shell_path_for_compare(value: str) -> str:
    return _ascii_lower(value.strip("\"'").replace("\\", "/").rstrip("/"))


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER_TABLE)


# ---------------------------------------------------------------------------
# Cancellation, event emission and LLM calls
# ---------------------------------------------------------------------------


def _check_cancel(cancellation: AgentCancellationToken | None) -> None:
    if cancellation is not None:
        cancellation.check()


async def _await_with_cancel(
    factory: Callable[[], Awaitable[Any]],
    cancellation: AgentCancellationToken | None,
) -> Any:
    """Await ``factory()`` but abort as soon as the token trips (Rust ``select!``)."""
    if cancellation is None:
        return await factory()
    cancellation.check()
    work = asyncio.ensure_future(factory())
    cancel_waiter = asyncio.ensure_future(cancellation.cancelled())
    try:
        done, _pending = await asyncio.wait(
            {work, cancel_waiter}, return_when=asyncio.FIRST_COMPLETED
        )
    except BaseException:
        work.cancel()
        cancel_waiter.cancel()
        await _discard_task(work)
        await _discard_task(cancel_waiter)
        raise
    # Rust's select is biased: cancellation wins even if both sides finished.
    if cancel_waiter in done:
        work.cancel()
        await _discard_task(work)
        cancel_waiter.cancel()
        await _discard_task(cancel_waiter)
        raise AgentTurnCancelled
    cancel_waiter.cancel()
    await _discard_task(cancel_waiter)
    return work.result()


async def _discard_task(task: asyncio.Future[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(BaseException):
        await task


async def _mirror_cancellation(
    cancellation: AgentCancellationToken, target: asyncio.Event
) -> None:
    await cancellation.cancelled()
    target.set()


async def _generate_with_cancellation(
    client: LlmClient,
    system: str,
    user: str,
    images: Sequence[ProviderAgentImage],
    cancellation: AgentCancellationToken | None,
) -> str:
    if cancellation is None:
        return await client.generate_text(system, user, images)
    cancellation.check()
    cancel_event = asyncio.Event()
    mirror = asyncio.ensure_future(_mirror_cancellation(cancellation, cancel_event))
    try:
        text = await _await_with_cancel(
            lambda: client.generate_text(system, user, images, cancel=cancel_event),
            cancellation,
        )
        if cancel_event.is_set():
            raise AgentTurnCancelled
        return text
    except ProviderError as err:
        if err.kind == ProviderErrorKind.CANCELLED or cancel_event.is_set():
            raise AgentTurnCancelled from err
        raise
    finally:
        mirror.cancel()
        await _discard_task(mirror)


async def _generate_with_cancellation_stream(
    client: LlmClient,
    system: str,
    user: str,
    images: Sequence[ProviderAgentImage],
    cancellation: AgentCancellationToken | None,
    on_delta: Callable[[str], None],
) -> str:
    if cancellation is None:
        return await client.generate_text_stream(
            system, user, images, on_delta=on_delta
        )
    cancellation.check()
    cancel_event = asyncio.Event()
    mirror = asyncio.ensure_future(_mirror_cancellation(cancellation, cancel_event))
    try:
        text = await _await_with_cancel(
            lambda: client.generate_text_stream(
                system, user, images, on_delta=on_delta, cancel=cancel_event
            ),
            cancellation,
        )
        if cancel_event.is_set():
            raise AgentTurnCancelled
        return text
    except ProviderError as err:
        if err.kind == ProviderErrorKind.CANCELLED or cancel_event.is_set():
            raise AgentTurnCancelled from err
        raise
    finally:
        mirror.cancel()
        await _discard_task(mirror)


def _emit_event(
    events: list[dict[str, Any]],
    event_sink: EventSink | None,
    event: dict[str, Any],
) -> None:
    if event_sink is not None:
        event_sink(event)
    events.append(event)


def _tool_emit_event(tool_events: list[dict[str, Any]], event: dict[str, Any]) -> None:
    # Rust's tool_emit_event ignores the event list and sink entirely; only the
    # tool-event list is appended to.
    tool_events.append(event)


def _tool_failure(
    tool: str,
    error: str,
    tool_events: list[dict[str, Any]],
    events: list[dict[str, Any]],
    event_sink: EventSink | None,
) -> None:
    _tool_emit_event(tool_events, tool_event(tool, "failed", error))
    _emit_event(events, event_sink, agent_events.tool_end(tool, f"failed: {error}"))


# ---------------------------------------------------------------------------
# Context fitting and image validation
# ---------------------------------------------------------------------------


def _fit_context_to_model(
    context: BuiltAgentContext, config: LlmConfig | None
) -> BuiltAgentContext:
    max_context_size = config.max_context_size if config is not None else None
    if max_context_size is None:
        return context
    max_chars = max(8_000, min(max_context_size, 400_000))
    total_chars = len(context.system) + len(context.user)
    if total_chars <= max_chars:
        return context
    minimum_user_budget = 4_000
    system_budget = max(0, max_chars - minimum_user_budget)
    if len(context.system) > system_budget:
        context.system = trim_chars(context.system, system_budget)
    user_budget = max(max_chars - len(context.system), minimum_user_budget)
    context.user = trim_chars(context.user, user_budget)
    return context


def _validate_images(images: Sequence[AgentImage]) -> None:
    if len(images) > MAX_IMAGES_PER_TURN:
        raise ValueError(
            f"At most {MAX_IMAGES_PER_TURN} images can be attached to one Agent turn"
        )
    for image in images:
        media_type = image.media_type.strip()
        if media_type not in _IMAGE_MEDIA_TYPES:
            raise ValueError(f"Unsupported image media type: {media_type}")
        if len(image.data_base64) > MAX_IMAGE_BASE64_BYTES:
            raise ValueError("Attached image is too large")
        if not image.data_base64.strip():
            raise ValueError("Attached image is empty")


def _provider_images(images: Sequence[AgentImage]) -> list[ProviderAgentImage]:
    return [
        ProviderAgentImage(media_type=image.media_type, data_base64=image.data_base64)
        for image in images
    ]


# ---------------------------------------------------------------------------
# Tool output coercion (agent/tools.py returns the serde camelCase shape)
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"expected an object, got {type(value).__name__}")
    return value


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _as_bool_value(value: Any) -> bool:
    return value if isinstance(value, bool) else False


def _coerce_reference(value: Any) -> dict[str, Any]:
    data = _as_mapping(value)
    path = data.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("reference is missing `path`")
    kind = data.get("kind")
    if not isinstance(kind, str) or not kind:
        raise ValueError("reference is missing `kind`")
    title = data.get("title")
    if not isinstance(title, str):
        title = path
    snippet = data.get("snippet")
    raw_score = data.get("score")
    knowledge_context = data.get("knowledgeContext")
    return reference(
        title,
        path,
        kind,
        snippet=snippet if isinstance(snippet, str) else None,
        score=float(raw_score)
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool)
        else None,
        knowledge_context=knowledge_context
        if isinstance(knowledge_context, Mapping)
        else None,
    )


def _references_from_value(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"expected an array, got {type(value).__name__}")
    return [_coerce_reference(item) for item in value]


def _wiki_search_output(value: Any) -> dict[str, Any]:
    data = _as_mapping(value)
    raw_references = data.get("references")
    if raw_references is None:
        raw_references = []
    if not isinstance(raw_references, list):
        raise ValueError("wiki.search references must be an array")
    mode = data.get("mode")
    return {
        "mode": str(mode) if mode is not None else "",
        "tokenHits": _as_int(data.get("tokenHits")),
        "vectorHits": _as_int(data.get("vectorHits")),
        "graphHits": _as_int(data.get("graphHits")),
        "references": [_coerce_reference(item) for item in raw_references],
    }


def _wiki_write_output(value: Any) -> dict[str, Any]:
    data = _as_mapping(value)
    nested = data.get("reference")
    if isinstance(nested, Mapping):
        return {
            "reference": _coerce_reference(nested),
            "existed_before": _as_bool_value(
                data.get("existedBefore", data.get("existed_before"))
            ),
            "previous_content": _previous_content(data),
        }
    return {
        "reference": _coerce_reference(data),
        "existed_before": _as_bool_value(
            data.get("existedBefore", data.get("existed_before"))
        ),
        "previous_content": _previous_content(data),
    }


def _previous_content(data: Mapping[str, Any]) -> str | None:
    value = data.get("previousContent", data.get("previous_content"))
    return value if isinstance(value, str) else None


def _workspace_write_output(value: Any) -> dict[str, Any]:
    data = _as_mapping(value)
    path = data.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("workspace write result is missing `path`")
    return {
        "path": path,
        "bytes": _as_int(data.get("bytes")),
        "existed_before": _as_bool_value(
            data.get("existedBefore", data.get("existed_before"))
        ),
        "previous_content": _previous_content(data),
    }


def _shell_exec_output(value: Any) -> dict[str, Any]:
    data = _as_mapping(value)
    raw_command = data.get("command")
    command = raw_command if isinstance(raw_command, str) else ""
    raw_exit_code = data.get("exitCode", data.get("exit_code"))
    exit_code = (
        raw_exit_code
        if isinstance(raw_exit_code, int) and not isinstance(raw_exit_code, bool)
        else None
    )
    raw_generated = data.get("generatedFiles", data.get("generated_files"))
    generated = (
        [_workspace_write_output(item) for item in raw_generated]
        if isinstance(raw_generated, list)
        else []
    )
    return {
        "command": command,
        "exitCode": exit_code,
        "stdout": data.get("stdout") if isinstance(data.get("stdout"), str) else "",
        "stderr": data.get("stderr") if isinstance(data.get("stderr"), str) else "",
        "timedOut": _as_bool_value(data.get("timedOut", data.get("timed_out"))),
        "generatedFiles": generated,
    }


# ---------------------------------------------------------------------------
# Retrieval-only answers
# ---------------------------------------------------------------------------


def _build_retrieval_answer(
    query: str, references: Sequence[Mapping[str, Any]]
) -> str:
    if not references:
        return (
            f'I searched the current LLM Wiki project for "{query}" but did not find matching '
            "wiki pages."
        )
    out = (
        f'I searched the current LLM Wiki project for "{query}" and found '
        f"{len(references)} relevant page(s):"
    )
    for idx, ref in enumerate(list(references)[:MAX_CHAT_SEARCH_RESULTS]):
        out += f"\n{idx + 1}. {ref.get('title', '')} ({ref.get('path', '')})"
        snippet = ref.get("snippet")
        if isinstance(snippet, str):
            out += f"\n   {collapse_whitespace(snippet)}"
    return out


def _answer_without_backend_generator(
    query: str,
    references: Sequence[Mapping[str, Any]],
    allow_empty_retrieval: bool,
) -> str:
    if not references:
        if allow_empty_retrieval:
            return ""
        raise RuntimeError(
            "Backend Agent LLM is not configured or the selected Chat model is unavailable. "
            "Check Settings > Models and try again."
        )
    # Preserve the retrieval-only API behavior, but never expose router
    # diagnostics as assistant prose when no generator exists.
    return _build_retrieval_answer(query, references)


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _request_top_k(request: AgentChatRequest) -> int:
    return _clamp_top_k(
        request.top_k if request.top_k is not None else DEFAULT_CHAT_SEARCH_RESULTS
    )


def _clamp_top_k(value: int) -> int:
    return max(1, min(value, MAX_CHAT_SEARCH_RESULTS))


def _chat_response(
    project_id: str,
    session_id: str,
    mode: AgentMode,
    answer: str,
    references: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    prompt_chars: int,
    user_input_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "projectId": project_id,
        "sessionId": session_id,
        "mode": _mode_value(mode),
        "message": answer,
        "references": references,
        "toolEvents": tool_events,
        "events": events,
        "usage": {
            "promptChars": prompt_chars,
            "completionChars": _utf8_len(answer),
            "referenceCount": len(references),
            "toolEventCount": len(tool_events),
        },
    }
    if user_input_request is not None:
        payload["userInputRequest"] = user_input_request
    return payload


def _file_name(path: str) -> str | None:
    name = PurePath(path.replace("\\", "/")).name
    return name or None


def _pure_file_name(path: str) -> str | None:
    return _file_name(path)


def _debug_option_int(value: int | None) -> str:
    """Rust ``{:?}`` for ``Option<i32>``: ``Some(0)`` / ``None``."""
    return "None" if value is None else f"Some({value})"


def _rust_bool(value: bool) -> str:
    return "true" if value else "false"


def _utf8_len(value: str) -> int:
    """Rust ``String::len()`` counts bytes, not characters."""
    return len(value.encode("utf-8"))
