"""Agent chat over REST + SSE — port of ``api_server.rs`` chat handlers.

Two transport shapes share one prepared turn:

* ``POST /projects/{id}/chat`` answers JSON when ``stream`` is false/absent and
  the caller does not accept ``text/event-stream``;
* otherwise the same turn is streamed as SSE frames ``meta`` → ``agent``* →
  one terminal ``done`` / ``error`` / ``cancelled``, with a ``: keepalive``
  comment every 10 s so proxies keep the connection open.

Streaming is bounded to 8 concurrent turns (Rust
``MAX_IN_FLIGHT_CHAT_STREAMS``); beyond that the API answers 503 instead of
queueing unbounded LLM work. Chat stays token-protected even when
``allowUnauthenticated`` relaxes ordinary reads.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .. import config, projects
from ..errors import ApiError
from ..events import (
    SSE_HEARTBEAT_INTERVAL,
    SSE_QUEUE_CAPACITY,
    SSE_SHUTDOWN,
    SSE_TIMEOUT,
    app_shutdown_event,
    format_sse,
    wait_sse_item,
)
from . import security
from .body import read_body_limited

MAX_IN_FLIGHT_CHAT_STREAMS = 8

_slots_in_use = 0
_slot_lock = asyncio.Lock()


# ── app-scoped registries ────────────────────────────────────────────────


def session_store(app: Any) -> Any:
    store = getattr(app.state, "agent_sessions", None)
    if store is None:
        from ..agent.session import AgentSessionStore

        store = AgentSessionStore()
        app.state.agent_sessions = store
    return store


def cancel_registry(app: Any) -> Any:
    registry = getattr(app.state, "agent_cancel", None)
    if registry is None:
        from ..agent.cancel import AgentCancellationRegistry

        registry = AgentCancellationRegistry()
        app.state.agent_cancel = registry
    return registry


@dataclass(slots=True)
class _PreparedChat:
    project: dict
    request: Any
    runtime: Any
    user_message: str
    persist_session: bool
    session_id: str
    run_id: str
    cancellation: Any = None


# ── request planning ─────────────────────────────────────────────────────


def wants_streaming(body: dict[str, Any], request: Request) -> bool:
    if isinstance(body.get("stream"), bool):
        return bool(body["stream"])
    accept = request.headers.get("accept", "")
    return any(
        part.split(";")[0].strip().lower() == "text/event-stream" for part in accept.split(",")
    )


def prepare_chat(app: Any, settings: config.Settings, project_id: str, body: dict) -> _PreparedChat:
    from ..agent import runtime as agent_runtime
    from ..agent.types import AgentChatRequest

    try:
        project = projects.resolve_project(settings, project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err

    # Two accepted shapes:
    #   {"request": {...}, "llmConfig": {...}}  — WebUI transport (keeps the
    #                                            unsaved per-turn LLM override)
    #   { ...AgentChatRequest fields }          — plain API / MCP clients
    nested = body.get("request")
    raw_request: dict[str, Any] = nested if isinstance(nested, dict) else body
    request_llm_config = body.get("llmConfig")
    # serde rejected present-but-invalid fields with 400 (unknown variant /
    # wrong type); keep that behaviour instead of silently defaulting.
    try:
        req = AgentChatRequest.from_dict(raw_request)
    except ValueError as err:
        raise ApiError(400, f"Invalid chat request: {err}") from err
    # This is an internal preflight escape hatch for CLI-backed chat. The public
    # API must keep its actionable generator-configuration error.
    req.allow_empty_retrieval = False
    if not req.message.strip():
        raise ApiError(400, "message is required")
    if not (req.session_id or "").strip():
        req.session_id = f"api_{uuid.uuid4()}"
    if not (req.run_id or "").strip():
        req.run_id = f"run_{uuid.uuid4()}"

    store = session_store(app)
    if req.session_id and not req.history and not req.history_explicit:
        from ..agent.types import AgentConversationMessage

        req.history = [
            AgentConversationMessage(role=message.role, content=message.content)
            for message in store.recent_messages(project["path"], req.session_id, 12)
        ]

    runtime_config = load_agent_runtime_config(settings, project["id"])
    llm_config = runtime_config["llm"]
    if isinstance(request_llm_config, dict):
        from ..agent.provider import LlmConfig

        llm_config = LlmConfig.from_dict(request_llm_config) or llm_config
    runtime = agent_runtime.AgentRuntime(
        project["id"],
        project["path"],
        runtime_config["embedding"],
        llm_config,
        runtime_config["web_search"],
        runtime_config["anytxt"],
    )
    session_id = req.session_id or ""
    run_id = req.run_id or ""
    cancellation = cancel_registry(app).start(project["id"], session_id, run_id)
    return _PreparedChat(
        project=project,
        request=req,
        runtime=runtime,
        user_message=req.message,
        persist_session=req.persist_session,
        session_id=session_id,
        run_id=run_id,
        cancellation=cancellation,
    )


def load_agent_runtime_config(settings: config.Settings, project_id: str | None) -> dict[str, Any]:
    from ..agent.tools import AnyTxtConfig, WebSearchConfig

    parsed = config.load_app_state(settings) or {}
    search_config = parsed.get("searchApiConfig")
    anytxt_raw = None
    if isinstance(search_config, dict):
        anytxt_raw = search_config.get("anyTxt")
    return {
        "embedding": parsed.get("embeddingConfig"),
        "llm": _project_llm_config(parsed, project_id) or _llm_dict(parsed.get("llmConfig")),
        "web_search": WebSearchConfig.from_dict(search_config)
        if isinstance(search_config, dict)
        else None,
        "anytxt": AnyTxtConfig.from_dict(anytxt_raw) if isinstance(anytxt_raw, dict) else None,
    }


def _llm_dict(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return None
    from ..agent.provider import LlmConfig

    return LlmConfig.from_dict(raw)


def _project_llm_config(parsed: dict[str, Any], project_id: str | None) -> Any:
    """Resolve a project's LLM profile, mirroring ``project_llm_config``.

    The frontend persists a resolved, non-secret profile; the current provider
    override is merged here so credential rotation and endpoint edits apply to
    native API calls without duplicating API keys in every project record.
    """
    global_config = _llm_dict(parsed.get("llmConfig"))
    if not project_id:
        return global_config
    override = parsed.get("projectLlmOverrides")
    project = override.get(project_id) if isinstance(override, dict) else None
    if not isinstance(project, dict) or project.get("enabled") is not True:
        return global_config
    profile = project.get("profile")
    preset_id = project.get("presetId")
    if not isinstance(profile, dict) or not isinstance(preset_id, str):
        return global_config

    # ``customLlmPresets`` is authoritative: a stale ``providerConfigs`` entry
    # may survive an interrupted multi-key settings save, so credentials alone
    # must not resurrect a deleted custom preset.
    presets = parsed.get("customLlmPresets")
    custom_preset_exists = isinstance(presets, list) and any(
        isinstance(preset, dict) and preset.get("id") == preset_id for preset in presets
    )
    if preset_id.startswith("custom-") and not custom_preset_exists:
        return global_config

    merged = dict(profile)
    provider_configs = parsed.get("providerConfigs")
    provider = (
        provider_configs.get(preset_id) if isinstance(provider_configs, dict) else None
    )
    if isinstance(provider, dict):
        for key in (
            "apiKey",
            "apiMode",
            "azureApiVersion",
            "maxContextSize",
            "reasoning",
            "streamingEnabled",
            "customHeaders",
            "extraRequestBody",
        ):
            if key in provider:
                merged[key] = provider[key]
        if not str(project.get("model") or "").strip() and "model" in provider:
            merged["model"] = provider["model"]
        if "baseUrl" in provider:
            endpoint_key = "ollamaUrl" if merged.get("provider") == "ollama" else "customEndpoint"
            merged[endpoint_key] = provider["baseUrl"]
    return _llm_dict(merged)


# ── responses ────────────────────────────────────────────────────────────


def external_chat_response(response: dict[str, Any]) -> dict[str, Any]:
    """Redact desktop-only fields and reshape into the public envelope."""
    from ..agent.events import redact_for_external_api

    events = [redact_for_external_api(dict(event)) for event in response.get("events") or []]
    payload: dict[str, Any] = {
        "ok": True,
        "projectId": response.get("projectId"),
        "sessionId": response.get("sessionId"),
        "mode": response.get("mode"),
        "message": {"role": "assistant", "content": response.get("message", "")},
        "references": response.get("references") or [],
        "toolEvents": response.get("toolEvents") or [],
        "events": events,
        "usage": response.get("usage"),
    }
    return payload


def persist_chat_response(app: Any, prepared: _PreparedChat, response: dict[str, Any]) -> None:
    if not prepared.persist_session:
        return
    session_store(app).append_turn(
        prepared.project["path"],
        prepared.project["id"],
        response.get("sessionId") or prepared.session_id,
        prepared.user_message,
        response.get("message", ""),
    )


async def run_turn(
    app: Any, prepared: _PreparedChat, queue: asyncio.Queue | None
) -> dict[str, Any]:
    """Run one turn; the returned dict describes the terminal SSE frame."""
    sink: Callable[[dict[str, Any]], None] | None = None
    if queue is not None:
        from ..agent.events import redact_for_external_api

        def _sink(event: dict[str, Any]) -> None:
            payload = redact_for_external_api(dict(event))
            # Intermediate events may be dropped for a temporarily slow client;
            # the terminal frame still carries the whole response.
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(("agent", payload))

        sink = _sink

    try:
        response = await prepared.runtime.run_once(
            prepared.request, prepared.cancellation, sink
        )
    except Exception as err:  # noqa: BLE001 - mapped to a terminal frame below
        from ..agent.cancel import AgentTurnCancelled

        event = "cancelled" if isinstance(err, AgentTurnCancelled) else "error"
        return {"event": event, "data": {"ok": False, "error": str(err)}}
    await asyncio.to_thread(persist_chat_response, app, prepared, response)
    return {"event": "done", "data": external_chat_response(response)}


async def chat(request: Request, project_id: str) -> Response:
    settings: config.Settings = request.app.state.settings
    if not config.api_enabled(settings):
        raise ApiError(503, "API server is disabled in Settings → API Server")
    # Agent chat remains token-protected even when read-oriented endpoints are
    # configured for unauthenticated local access.
    if not security.is_token_authorized(settings, request):
        raise ApiError(401, "Unauthorized")

    body = await _read_body(request)
    streaming = wants_streaming(body, request)
    # Lazy app-state init must stay on the loop so concurrent requests cannot
    # each create their own session store / cancellation registry.
    session_store(request.app)
    cancel_registry(request.app)
    prepared = await asyncio.to_thread(prepare_chat, request.app, settings, project_id, body)
    app = request.app

    def finish() -> None:
        cancel_registry(app).finish(
            prepared.project["id"], prepared.session_id, prepared.run_id
        )

    if not streaming:
        try:
            response = await prepared.runtime.run_once(prepared.request, prepared.cancellation)
        except Exception as err:  # noqa: BLE001
            finish()
            from ..agent.cancel import AgentTurnCancelled

            if isinstance(err, AgentTurnCancelled):
                raise ApiError(499, str(err)) from err
            raise ApiError(502, str(err)) from err
        finish()
        await asyncio.to_thread(persist_chat_response, app, prepared, response)
        return JSONResponse(external_chat_response(response))

    if not await _acquire_slot():
        finish()
        raise ApiError(503, "Too many concurrent Agent chat streams")

    meta = {
        "projectId": prepared.project["id"],
        "sessionId": prepared.session_id,
        "runId": prepared.run_id,
    }
    queue: asyncio.Queue = asyncio.Queue(maxsize=SSE_QUEUE_CAPACITY)

    async def stream():
        yield format_sse("meta", meta)
        task = asyncio.create_task(run_turn(app, prepared, queue))
        shutdown = app_shutdown_event(app)
        stopping = False
        try:
            while True:
                item = await wait_sse_item(queue, SSE_HEARTBEAT_INTERVAL, shutdown)
                if item is SSE_SHUTDOWN:
                    stopping = True
                    break
                if item is SSE_TIMEOUT:
                    if task.done() and queue.empty():
                        break
                    yield ": keepalive\n\n"
                    continue
                name, payload = item
                yield format_sse(name, payload)
                if task.done() and queue.empty():
                    break
            if stopping:
                cancel_registry(app).cancel(
                    prepared.project["id"], prepared.session_id, prepared.run_id
                )
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                yield format_sse("cancelled", {"message": "Server shutting down"})
            else:
                terminal = await task
                yield format_sse(terminal["event"], terminal["data"])
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            finish()
            if prepared.cancellation is not None:
                prepared.cancellation.close()
            await _release_slot()

    headers = {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    }
    # SSE keeps its own Content-Type: ``api_cors_headers`` always injects
    # ``application/json`` (Rust's ``respond_json`` policy) and would relabel
    # the event stream.
    headers.update(security.static_cors_headers(security.request_origin(request)))
    return StreamingResponse(stream(), status_code=200, headers=headers)


async def cancel_chat(request: Request, project_id: str, session_id: str) -> JSONResponse:
    settings: config.Settings = request.app.state.settings
    if not security.is_token_authorized(settings, request):
        raise ApiError(401, "Unauthorized")
    try:
        project = projects.resolve_project(settings, project_id)
    except LookupError as err:
        raise ApiError(404, str(err)) from err
    cancelled = cancel_registry(request.app).cancel(project["id"], session_id)
    return JSONResponse({"ok": True, "cancelled": cancelled, "sessionId": session_id})


async def _read_body(request: Request) -> dict[str, Any]:
    raw = await read_body_limited(request)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(400, f"Invalid JSON: {err}") from err
    if not isinstance(parsed, dict):
        raise ApiError(400, "Invalid chat request: expected an object")
    return parsed


async def _acquire_slot() -> bool:
    global _slots_in_use
    async with _slot_lock:
        if _slots_in_use >= MAX_IN_FLIGHT_CHAT_STREAMS:
            return False
        _slots_in_use += 1
        return True


async def _release_slot() -> None:
    global _slots_in_use
    async with _slot_lock:
        if _slots_in_use > 0:
            _slots_in_use -= 1
