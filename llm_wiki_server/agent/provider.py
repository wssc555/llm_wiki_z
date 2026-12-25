"""LLM provider adapters — Python port of ``src-tauri/src/agent/provider.rs``.

The Rust file is narrower than the name suggests: it is a *text* transport
(system + user + optional images -> one assistant string). It has no tool
calling, no multi-turn message array, no usage accounting and no
``finish_reason`` handling; the agent turn loop lives in ``runtime.rs`` and calls
:class:`LlmClient` once per turn. The port therefore reproduces exactly that
surface instead of inventing a richer chat protocol.

Aligned with Rust (behaviour is copied, not reinterpreted):

* Provider routing table: ``openai`` / ``azure`` / ``ollama`` / ``anthropic`` /
  ``minimax`` / ``google`` / ``custom`` (``custom`` + ``apiMode ==
  "anthropic_messages"`` switches the wire format to Anthropic Messages).
* Request bodies: OpenAI Chat Completions (system as ``messages[0]``),
  Anthropic Messages (system hoisted to the top-level ``system`` block with
  ephemeral cache control), Google ``generateContent``.
* Multimodal blocks: ``image_url`` + ``data:<mime>;base64,<data>`` for OpenAI,
  ``{"type": "image", "source": {"type": "base64", ...}}`` for Anthropic,
  ``inlineData`` for Google.
* SSE handling: ``data:`` prefix, ``[DONE]`` / empty payload skipped, one
  delta per line, byte buffering + per-line UTF-8 lossy decode (so a multibyte
  character split across TCP chunks survives), trailing line without ``\\n``
  flushed, empty completion rejected with the Rust wording.
* Incremental accumulation: deltas are concatenated and the final string is
  ``strip()``-ed, exactly like the Rust collector.
* URL builders: ``build_ollama_url`` / ``build_custom_openai_url`` /
  ``build_azure_url`` (deployment = model, ``api-version`` query) /
  ``build_anthropic_url`` (``/v1`` and ``/v1/messages`` normalisation, MiniMax
  bare-host rewrite) / RFC 3986 path-segment encoding.
* Auth headers: ``Authorization: Bearer`` vs Azure ``api-key`` vs Anthropic
  ``x-api-key`` (+ ``anthropic-version: 2023-06-01``) vs Google
  ``x-goog-api-key``; the Anthropic bearer allow-list
  (MiniMax / DashScope / XiaomiMiMo / Kimi / Moonshot) is host-limited.
* ``custom_headers`` validation (RFC 7230 token name, visible-ASCII value, no
  CR/LF injection), and the rule that a configured ``api_key`` overwrites a
  custom ``authorization`` / ``x-api-key`` header while an empty key leaves it
  untouched.
* Reasoning fields: DeepSeek ``thinking: disabled``, Ollama
  ``reasoning_effort``, OpenAI/Azure ``reasoning_effort`` (only for reasoning
  models, ``max_completion_tokens`` swap for gpt-5+/o-series), Anthropic
  adaptive thinking for Claude 4.6+, Gemini ``thinkingBudget`` /
  ``thinkingLevel``; ``structured_task_config`` forces reasoning off.
* Error text: byte-identical strings (``LLM HTTP <code> <reason>: ...``,
  ``LLM request failed: ...``, ``LLM response did not contain assistant
  content``, the MiniMax image rejection, ...), and the 800-character
  UTF-8-safe error-body truncation.

Not aligned / absent on purpose:

* **No tool calling, ``tool_choice``, ``usage``, ``finish_reason`` /
  ``stop_reason`` mapping, and no retry/backoff** — ``provider.rs`` has none of
  them either. ``ChatDelta`` deliberately carries text only.
* **Rust has no error taxonomy.** Every failure is ``Result<_, String>``; here
  the same string is carried by :class:`ProviderError` and an extra
  ``.kind`` is derived from the HTTP status. The mapping is a Python-side
  convenience, and the ``context_length`` detection is a body-text heuristic.
* **Timeout semantics differ.** reqwest applies one 180 s budget to the whole
  request; httpx applies per-stage timeouts. A long but healthy stream that
  exceeds 180 s will fail in Rust and succeed here.
* **HTTP/2 is off.** reqwest negotiates h2 over TLS by default, httpx defaults
  to HTTP/1.1 (enabling it needs the optional ``h2`` package).
* **``proxy.rs`` plumbing is not ported.** ``danger_accept_invalid_certs`` has
  no Python switch; proxy support is whatever ``httpx(trust_env=True)`` reads
  from ``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``NO_PROXY`` at request time, which
  is close to (but not identical with) reqwest's ``NO_PROXY`` parsing.
* **Cancellation lives one layer up in Rust** (``tokio::select!`` in
  ``runtime.rs``). Here it is a cooperative ``asyncio.Event`` checked before
  the request and after every chunk, raising ``"Agent turn cancelled"`` while
  the open stream context closes the upstream connection.
* **Config parsing is lenient where Rust is strict.** serde accepts camelCase
  only; :meth:`LlmConfig.from_dict` also accepts the snake_case field names and
  treats an explicit ``null`` as a missing field. Unknown keys are ignored in
  both, ``provider`` is required in both.
* ``max_context_size`` is parsed and kept for forward compatibility, but it is
  a character budget for the TypeScript layer and is never sent on the wire --
  same as Rust.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..usage import (
    UsageEvent,
    begin_inflight_request,
    end_inflight_request,
    record_event,
)
from ..usage import tokens as usage_tokens
from ..usage.redact import TRUNCATION_MARKER

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECS = 180
DEFAULT_MAX_TOKENS = 2048
MIN_OUTPUT_TOKENS = 256
MAX_OUTPUT_TOKENS = 32_768
ANTHROPIC_VERSION = "2023-06-01"
AZURE_OPENAI_API_VERSION = "2024-10-21"
ERROR_BODY_MAX_CHARS = 800

CANCELLED_MESSAGE = "Agent turn cancelled"
EMPTY_CONTENT_MESSAGE = "LLM response did not contain assistant content"
MINIMAX_IMAGE_MESSAGE = (
    "MiniMax official Anthropic-compatible endpoint does not support image input. "
    "Use a vision-capable provider for image chat."
)

OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
MINIMAX_ANTHROPIC_BASE = "https://api.minimax.io/anthropic"
GOOGLE_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

#: Keys a ``custom`` config may not smuggle into the OpenAI body.
RESERVED_REQUEST_BODY_KEYS = frozenset(
    {"messages", "model", "stream", "stream_options", "__proto__", "constructor", "prototype"}
)

_ANTHROPIC_BEARER_HOSTS = frozenset({"api.minimax.io", "api.minimaxi.com"})
_ANTHROPIC_BEARER_MOONSHOT_HOSTS = frozenset({"api.moonshot.ai", "api.moonshot.cn"})
_MINIMAX_HOSTS = _ANTHROPIC_BEARER_HOSTS
_HEADER_NAME_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
)


class Provider(StrEnum):
    """Provider identifiers as they appear in ``app-state.json``.

    Rust keeps ``LlmConfig.provider`` as a bare ``String`` and matches on
    literals; the enum exists only so callers do not retype magic strings. All
    comparisons in this module still go through the raw string, so an unknown
    provider reaches the same "not supported" error as in Rust.
    """

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    AZURE = "azure"
    MINIMAX = "minimax"
    OLLAMA = "ollama"
    CUSTOM = "custom"
    CLAUDE_CODE = "claude-code"
    CODEX_CLI = "codex-cli"


KEY_REQUIRED_PROVIDERS = frozenset({"openai", "anthropic", "google", "azure", "minimax"})

#: Providers whose OpenAI-compatible body accepts ``stream_options.include_usage``.
#: Only streamed bodies get the field; unknown gateways may reject it and the
#: stream retries once without it (see :meth:`LlmClient._iter_sse`).
STREAM_USAGE_PROVIDERS = frozenset(
    {Provider.OPENAI.value, Provider.AZURE.value, Provider.OLLAMA.value, Provider.CUSTOM.value}
)

#: Upper bound of raw SSE bytes captured for the usage log detail view.
RAW_SSE_CAPTURE_LIMIT = 256 * 1024

#: 4xx statuses gateways use to reject an unknown request field. Only these
#: trigger the "retry without ``stream_options``" fallback; auth (401/403) or
#: rate-limit (429) errors must not re-send the request.
STREAM_USAGE_RETRY_STATUSES = frozenset({400, 404, 422})


def _without_stream_usage(body: Mapping[str, Any]) -> dict[str, Any]:
    """Copy of ``body`` with our injected ``stream_options.include_usage`` removed."""
    copied = dict(body)
    options = copied.get("stream_options")
    if isinstance(options, dict):
        remaining = {key: value for key, value in options.items() if key != "include_usage"}
        if remaining:
            copied["stream_options"] = remaining
        else:
            copied.pop("stream_options", None)
    return copied


class ProviderErrorKind(StrEnum):
    """Failure classes. Python-side addition: Rust returns plain strings."""

    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    CONTEXT_LENGTH = "context_length"
    PROVIDER = "provider"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    CONFIG = "config"


class ProviderError(Exception):
    """LLM transport failure carrying the Rust message plus a derived kind.

    ``message`` is byte-identical to what ``provider.rs`` would have returned;
    ``kind`` never changes the text, only how callers may react to it.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: ProviderErrorKind = ProviderErrorKind.PROVIDER,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status = status

    def __str__(self) -> str:
        return self.message


# ---------------------------------------------------------------------------
# Config model
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class LlmReasoningConfig:
    """``LlmReasoningConfig`` from Rust (``camelCase`` on the wire)."""

    mode: str | None = None
    budget_tokens: int | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LlmReasoningConfig:
        return cls(
            mode=_opt_str(data, "mode"),
            budget_tokens=_opt_int(data, "budgetTokens", "budget_tokens"),
        )


@dataclass(slots=True)
class LlmConfig:
    """Mirror of the Rust ``LlmConfig`` serde shape.

    Field order and defaults match the struct so ``dataclasses.replace`` and
    ``structured_task_config`` behave like the Rust ``Clone``.
    """

    provider: str
    api_key: str = ""
    model: str = ""
    ollama_url: str = ""
    custom_endpoint: str = ""
    azure_api_version: str | None = None
    azure_model_family: str | None = None
    api_mode: str | None = None
    reasoning: LlmReasoningConfig | None = None
    max_tokens: int | None = None
    #: Character budget from the app settings; never sent on the wire.
    max_context_size: int | None = None
    custom_headers: dict[str, str] = field(default_factory=dict)
    extra_request_body: dict[str, Any] = field(default_factory=dict)
    streaming_enabled: bool | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LlmConfig:
        """Deserialise an app-state config object.

        Accepts the Rust ``camelCase`` keys first, then the Python snake_case
        spelling. ``provider`` is required; everything else defaults like the
        serde ``#[serde(default)]`` attributes.
        """
        if not isinstance(data, Mapping):
            raise ValueError("invalid type: expected an object for LlmConfig")
        raw_provider = data.get("provider")
        if raw_provider is None:
            raise ValueError("missing field `provider`")
        if not isinstance(raw_provider, str):
            raise ValueError("invalid type for field `provider`: expected a string")

        raw_reasoning = data.get("reasoning")
        if raw_reasoning is None:
            reasoning = None
        elif isinstance(raw_reasoning, Mapping):
            reasoning = LlmReasoningConfig.from_dict(raw_reasoning)
        else:
            raise ValueError("invalid type for field `reasoning`: expected an object")

        return cls(
            provider=raw_provider,
            api_key=_opt_str(data, "apiKey", "api_key") or "",
            model=_opt_str(data, "model") or "",
            ollama_url=_opt_str(data, "ollamaUrl", "ollama_url") or "",
            custom_endpoint=_opt_str(data, "customEndpoint", "custom_endpoint") or "",
            azure_api_version=_opt_str(data, "azureApiVersion", "azure_api_version"),
            azure_model_family=_opt_str(data, "azureModelFamily", "azure_model_family"),
            api_mode=_opt_str(data, "apiMode", "api_mode"),
            reasoning=reasoning,
            max_tokens=_opt_int(data, "maxTokens", "max_tokens"),
            max_context_size=_opt_int(data, "maxContextSize", "max_context_size"),
            custom_headers=_opt_str_map(data, "customHeaders", "custom_headers"),
            extra_request_body=_opt_any_map(data, "extraRequestBody", "extra_request_body"),
            streaming_enabled=_opt_bool(data, "streamingEnabled", "streaming_enabled"),
        )

    @property
    def is_custom(self) -> bool:
        return self.provider == Provider.CUSTOM.value

    @property
    def uses_anthropic_messages(self) -> bool:
        return self.api_mode == "anthropic_messages"

    def is_usable_for_backend_http(self) -> bool:
        """Port of ``LlmConfig::is_usable_for_backend_http``.

        CLI transports (``claude-code`` / ``codex-cli``) need a subprocess layer
        this HTTP provider does not implement, so they stay unusable here.
        """
        provider = self.provider
        has_model = bool(self.model.strip())
        if provider in KEY_REQUIRED_PROVIDERS:
            return has_model and bool(self.api_key.strip())
        if provider == Provider.OLLAMA.value:
            return has_model and bool(self.ollama_url.strip())
        if provider == Provider.CUSTOM.value:
            return has_model and bool(self.custom_endpoint.strip())
        return False


@dataclass(slots=True)
class AgentImage:
    """``AgentImage`` — base64 payload plus its media type."""

    media_type: str
    data_base64: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentImage:
        media_type = data.get("mediaType", data.get("media_type"))
        payload = data.get("dataBase64", data.get("data_base64"))
        if not isinstance(media_type, str) or not isinstance(payload, str):
            raise ValueError("invalid type for AgentImage: expected mediaType/dataBase64 strings")
        return cls(media_type=media_type, data_base64=payload)


# ---------------------------------------------------------------------------
# Chat-level convenience interface (thin wrappers; Rust has no counterpart)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ChatRequest:
    """One-shot prompt. Rust passes these three values positionally."""

    system: str
    user: str
    images: list[AgentImage] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChatRequest:
        system = data.get("system", "")
        user = data.get("user", "")
        if not isinstance(system, str) or not isinstance(user, str):
            raise ValueError("invalid type for ChatRequest: expected `system`/`user` strings")
        raw_images = data.get("images") or []
        if not isinstance(raw_images, list):
            raise ValueError("invalid type for ChatRequest.images: expected an array")
        images = [
            item if isinstance(item, AgentImage) else AgentImage.from_dict(item)
            for item in raw_images
            if isinstance(item, (Mapping, AgentImage))
        ]
        return cls(system=system, user=user, images=images)


@dataclass(slots=True)
class ChatDelta:
    """Incremental text chunk.

    The Rust SSE parsers only ever yield assistant text: there is no
    ``finish_reason``, ``stop_reason`` or usage payload to forward.
    """

    text: str


@dataclass(slots=True)
class ChatResult:
    """Completed assistant text."""

    text: str


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class LlmClient:
    """Port of ``LlmClient``: one provider config, one shared HTTP client."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = REQUEST_TIMEOUT_SECS,
    ) -> None:
        self.config = config
        if client is None:
            try:
                # ``trust_env=True`` is what makes HTTP_PROXY / HTTPS_PROXY /
                # NO_PROXY work, matching reqwest's env handling.
                client = httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout),
                    follow_redirects=True,
                    trust_env=True,
                )
            except Exception as err:  # pragma: no cover - construction only
                raise ProviderError(
                    f"Failed to build LLM HTTP client: {err}",
                    kind=ProviderErrorKind.CONFIG,
                ) from err
            self._owns_client = True
        else:
            self._owns_client = False
        self._client = client

    # -- lifecycle ---------------------------------------------------------

    async def aclose(self) -> None:
        """Close the upstream pool; only for clients this object created."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> LlmClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # -- configuration -----------------------------------------------------

    def provider_name(self) -> str:
        return self.config.provider

    def model_name(self) -> str:
        return self.config.model

    def structured_task_config(self, max_tokens: int) -> LlmClient:
        """Copy of the client with reasoning disabled and a Raised output budget.

        The Rust comment applies verbatim: provider adapters translate ``off``
        only where a wire-level control exists, generic gateways get nothing.
        """
        config = replace(
            self.config,
            reasoning=LlmReasoningConfig(mode="off", budget_tokens=None),
            max_tokens=max_tokens,
        )
        return LlmClient(config, client=self._client)

    def max_output_tokens(self) -> int:
        configured = self.config.max_tokens
        if configured is None:
            return DEFAULT_MAX_TOKENS
        return max(MIN_OUTPUT_TOKENS, min(MAX_OUTPUT_TOKENS, configured))

    # -- non-streaming -----------------------------------------------------

    async def generate_text(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage] = (),
        *,
        cancel: asyncio.Event | None = None,
    ) -> str:
        """Port of ``generate_text``; returns the trimmed assistant text."""
        provider = self.config.provider
        _raise_if_cancelled(cancel)
        if provider == Provider.OPENAI.value:
            return await self._generate_openai_like(
                OPENAI_CHAT_COMPLETIONS_URL, system, user, images, include_model=True, cancel=cancel
            )
        if provider == Provider.AZURE.value:
            url = build_azure_url(self.config)
            return await self._generate_openai_like(
                url, system, user, images, include_model=False, cancel=cancel
            )
        if provider == Provider.OLLAMA.value:
            url = build_ollama_url(self.config.ollama_url)
            return await self._generate_openai_like(
                url, system, user, images, include_model=True, cancel=cancel
            )
        if provider == Provider.CUSTOM.value and self.config.uses_anthropic_messages:
            url = build_anthropic_url(self.config.custom_endpoint)
            return await self._generate_anthropic_like(url, system, user, images, cancel=cancel)
        if provider == Provider.CUSTOM.value:
            url = build_custom_openai_url(self.config)
            return await self._generate_openai_like(
                url,
                system,
                user,
                images,
                include_model=not is_azure_endpoint(url),
                cancel=cancel,
            )
        if provider == Provider.ANTHROPIC.value:
            return await self._generate_anthropic_like(
                ANTHROPIC_MESSAGES_URL, system, user, images, cancel=cancel
            )
        if provider == Provider.MINIMAX.value:
            if images:
                raise ProviderError(MINIMAX_IMAGE_MESSAGE, kind=ProviderErrorKind.CONFIG)
            url = build_anthropic_url(_minimax_base(self.config))
            return await self._generate_anthropic_like(url, system, user, images, cancel=cancel)
        if provider == Provider.GOOGLE.value:
            return await self._generate_google(system, user, images, cancel=cancel)
        raise ProviderError(
            f"Provider '{provider}' is not supported by the backend HTTP Agent yet",
            kind=ProviderErrorKind.CONFIG,
        )

    # -- streaming ---------------------------------------------------------

    async def generate_text_stream(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage] = (),
        *,
        on_delta: Callable[[str], None] | None = None,
        cancel: asyncio.Event | None = None,
    ) -> str:
        """Port of ``generate_text_stream``: callback per delta, trimmed text back.

        ``streaming_enabled == Some(false)`` degrades to one non-stream call and
        emits the whole answer as a single delta, exactly like Rust.
        """
        if self.config.streaming_enabled is False:
            text = await self.generate_text(system, user, images, cancel=cancel)
            if on_delta is not None:
                on_delta(text)
            return text

        chunks: list[str] = []
        stream = self.iter_text_stream(system, user, images, cancel=cancel)
        async with contextlib.aclosing(stream):
            async for delta in stream:
                chunks.append(delta)
                if on_delta is not None:
                    on_delta(delta)
        return "".join(chunks).strip()

    async def iter_text_stream(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage] = (),
        *,
        cancel: asyncio.Event | None = None,
    ) -> AsyncGenerator[str, None]:
        """Yield raw deltas (not trimmed), raising if nothing was produced."""
        provider = self.config.provider
        _raise_if_cancelled(cancel)
        if provider == Provider.OPENAI.value:
            stream = self._stream_openai_like(
                OPENAI_CHAT_COMPLETIONS_URL, system, user, images, include_model=True, cancel=cancel
            )
        elif provider == Provider.AZURE.value:
            url = build_azure_url(self.config)
            stream = self._stream_openai_like(
                url, system, user, images, include_model=False, cancel=cancel
            )
        elif provider == Provider.OLLAMA.value:
            url = build_ollama_url(self.config.ollama_url)
            stream = self._stream_openai_like(
                url, system, user, images, include_model=True, cancel=cancel
            )
        elif provider == Provider.CUSTOM.value and self.config.uses_anthropic_messages:
            url = build_anthropic_url(self.config.custom_endpoint)
            stream = self._stream_anthropic_like(url, system, user, images, cancel=cancel)
        elif provider == Provider.CUSTOM.value:
            url = build_custom_openai_url(self.config)
            stream = self._stream_openai_like(
                url,
                system,
                user,
                images,
                include_model=not is_azure_endpoint(url),
                cancel=cancel,
            )
        elif provider == Provider.ANTHROPIC.value:
            stream = self._stream_anthropic_like(
                ANTHROPIC_MESSAGES_URL, system, user, images, cancel=cancel
            )
        elif provider == Provider.MINIMAX.value:
            if images:
                raise ProviderError(MINIMAX_IMAGE_MESSAGE, kind=ProviderErrorKind.CONFIG)
            url = build_anthropic_url(_minimax_base(self.config))
            stream = self._stream_anthropic_like(url, system, user, images, cancel=cancel)
        elif provider == Provider.GOOGLE.value:
            stream = self._stream_google(system, user, images, cancel=cancel)
        else:
            # Rust falls back to the non-streaming path for unknown providers,
            # which then reports the "not supported" error.
            text = await self.generate_text(system, user, images, cancel=cancel)
            yield text
            return

        produced = False
        async with contextlib.aclosing(stream):
            async for delta in stream:
                produced = True
                yield delta
        if not produced:
            raise ProviderError(EMPTY_CONTENT_MESSAGE, kind=ProviderErrorKind.PROVIDER)

    # -- request bodies ----------------------------------------------------

    def openai_like_body(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        include_model: bool,
        stream: bool,
    ) -> dict[str, Any]:
        """Port of ``openai_like_body`` (system first, then the user turn)."""
        body: dict[str, Any] = {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": openai_user_content(user, images)},
            ],
            "stream": stream,
            "max_tokens": self.max_output_tokens(),
        }
        if include_model:
            body["model"] = self.config.model
        if self.config.is_custom and not self.config.uses_anthropic_messages:
            for key, value in self.config.extra_request_body.items():
                if key not in RESERVED_REQUEST_BODY_KEYS:
                    body[key] = value
        if stream and self.config.provider in STREAM_USAGE_PROVIDERS:
            body["stream_options"] = {"include_usage": True}
        adapt_openai_strict_completion_body(body, self.config)
        apply_openai_reasoning(body, self.config)
        return body

    def anthropic_like_body(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        stream: bool,
    ) -> dict[str, Any]:
        """Port of ``anthropic_like_body`` (system hoisted to the top level)."""
        body: dict[str, Any] = {
            "model": self.config.model,
            "system": [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [
                {"role": "user", "content": anthropic_user_content(user, images)},
            ],
            "max_tokens": self.max_output_tokens(),
        }
        if stream:
            body["stream"] = True
        apply_anthropic_reasoning(body, self.config)
        return body

    def google_body(
        self, system: str, user: str, images: Sequence[AgentImage]
    ) -> dict[str, Any]:
        """Port of ``google_body``."""
        parts: list[dict[str, Any]] = [{"text": user}]
        for image in images:
            parts.append(
                {
                    "inlineData": {
                        "mimeType": image.media_type,
                        "data": image.data_base64,
                    }
                }
            )
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"maxOutputTokens": self.max_output_tokens()},
        }
        apply_google_reasoning(body, self.config)
        return body

    # -- provider calls ----------------------------------------------------

    def _record_usage(
        self,
        *,
        body: Mapping[str, Any],
        response_text: str | None,
        started_at_ms: int,
        t0: float,
        status: str,
        error: str | None,
        stream: bool,
        first_token_ms: int | None,
        usage: tuple[int | None, int | None] | None,
        completion_text: str | None,
    ) -> None:
        """Emit one agent usage event; never raises into the request path."""
        try:
            raw_model = body.get("model") if isinstance(body, Mapping) else None
            model = raw_model if isinstance(raw_model, str) and raw_model else self.config.model
            usage_input, usage_output = usage if usage is not None else (None, None)
            record_event(
                UsageEvent(
                    source="agent",
                    provider=self.config.provider,
                    model=model,
                    started_at_ms=started_at_ms,
                    request_kind="chat",
                    stream=stream,
                    status=status,
                    duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                    first_token_ms=first_token_ms,
                    request_body=body,
                    response_body=response_text,
                    usage_input=usage_input,
                    usage_output=usage_output,
                    completion_text=completion_text,
                    error=error,
                )
            )
        except Exception:  # noqa: BLE001 - usage logging must never break calls
            logger.debug("[usage] failed to record agent event", exc_info=True)

    async def _post_json(
        self, url: str, headers: Mapping[str, str], body: dict[str, Any]
    ) -> str:
        """POST, then return the body text; HTTP errors become ProviderError."""
        started_at_ms = int(time.time() * 1000)
        t0 = time.monotonic()
        status = "ok"
        error_text: str | None = None
        text: str | None = None
        payload: Any = None
        completion_text: str | None = None
        begin_inflight_request()
        try:
            try:
                response = await self._client.post(url, headers=headers, json=body)
            except httpx.RequestError as err:
                status = "error"
                error_text = str(err)
                raise ProviderError(f"LLM request failed: {err}") from err
            try:
                text = response.text
            except Exception as err:  # pragma: no cover - httpx decodes leniently
                status = "error"
                error_text = str(err)
                raise ProviderError(f"Failed to read LLM response: {err}") from err
            if not _is_success(response.status_code):
                status = "error"
                error_text = f"HTTP {response.status_code}"
                raise _http_error(response.status_code, text)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                completion_text = usage_tokens.extract_assistant_text(payload)
            return text
        except ProviderError as err:
            if status == "ok":
                status = "error"
            if error_text is None:
                error_text = str(err)
            raise
        except Exception as err:
            status = "error"
            error_text = str(err)
            raise
        finally:
            end_inflight_request()
            usage: tuple[int | None, int | None] | None = None
            if payload is not None:
                extracted = usage_tokens.extract_usage_from_payload(payload)
                if extracted != (None, None):
                    usage = extracted
            self._record_usage(
                body=body,
                response_text=text,
                started_at_ms=started_at_ms,
                t0=t0,
                status=status,
                error=error_text,
                stream=False,
                first_token_ms=None,
                usage=usage,
                completion_text=completion_text,
            )

    async def _generate_openai_like(
        self,
        url: str,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        include_model: bool,
        *,
        cancel: asyncio.Event | None = None,
    ) -> str:
        body = self.openai_like_body(system, user, images, include_model, False)
        headers = openai_headers(self.config, url)
        text = await self._post_json(url, headers, body)
        content = _openai_completion_text(text)
        if not content.strip():
            raise ProviderError(EMPTY_CONTENT_MESSAGE)
        return content.strip()

    async def _generate_anthropic_like(
        self,
        url: str,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        *,
        cancel: asyncio.Event | None = None,
    ) -> str:
        body = self.anthropic_like_body(system, user, images, False)
        headers = anthropic_headers(self.config, url)
        text = await self._post_json(url, headers, body)
        content = _anthropic_completion_text(text)
        if not content.strip():
            raise ProviderError(EMPTY_CONTENT_MESSAGE)
        return content.strip()

    async def _generate_google(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        *,
        cancel: asyncio.Event | None = None,
    ) -> str:
        encoded_model = url_encode_path_segment(self.config.model)
        url = f"{GOOGLE_API_BASE}/{encoded_model}:generateContent"
        body = self.google_body(system, user, images)
        headers = google_headers(self.config)
        text = await self._post_json(url, headers, body)
        content = _google_completion_text(text)
        if not content.strip():
            raise ProviderError(EMPTY_CONTENT_MESSAGE)
        return content.strip()

    def _stream_openai_like(
        self,
        url: str,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        include_model: bool,
        *,
        cancel: asyncio.Event | None = None,
    ) -> AsyncGenerator[str, None]:
        body = self.openai_like_body(system, user, images, include_model, True)
        headers = openai_headers(self.config, url)
        return self._iter_sse(url, headers, body, parse_openai_delta, cancel)

    def _stream_anthropic_like(
        self,
        url: str,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        *,
        cancel: asyncio.Event | None = None,
    ) -> AsyncGenerator[str, None]:
        body = self.anthropic_like_body(system, user, images, True)
        headers = anthropic_headers(self.config, url)
        return self._iter_sse(url, headers, body, parse_anthropic_delta, cancel)

    def _stream_google(
        self,
        system: str,
        user: str,
        images: Sequence[AgentImage],
        *,
        cancel: asyncio.Event | None = None,
    ) -> AsyncGenerator[str, None]:
        encoded_model = url_encode_path_segment(self.config.model)
        url = f"{GOOGLE_API_BASE}/{encoded_model}:streamGenerateContent?alt=sse"
        body = self.google_body(system, user, images)
        headers = google_headers(self.config)
        return self._iter_sse(url, headers, body, parse_google_delta, cancel)

    async def _iter_sse(
        self,
        url: str,
        headers: Mapping[str, str],
        body: dict[str, Any],
        parse_delta: Callable[[str], str | None],
        cancel: asyncio.Event | None,
    ) -> AsyncGenerator[str, None]:
        """Port of ``collect_sse_text`` as a generator.

        The ``async with`` block guarantees that leaving early (error, cancel,
        consumer ``aclose()``) closes the upstream connection instead of
        leaving it dangling. A side-channel collector captures usage frames
        and raw text for the usage log without touching the delta parsing.
        """
        logger.debug("LLM stream request: provider=%s", self.config.provider)
        started_at_ms = int(time.time() * 1000)
        t0 = time.monotonic()
        status = "ok"
        error_text: str | None = None
        first_token_ms: int | None = None
        collector = usage_tokens.SseUsageCollector()
        raw_capture = bytearray()
        capture_truncated = False
        has_stream_usage_option = isinstance(body.get("stream_options"), dict) and (
            body["stream_options"].get("include_usage") is True
        )
        attempt_body = body
        attempts = 2 if has_stream_usage_option else 1
        begin_inflight_request()
        try:
            for attempt in range(attempts):
                retry_without_option = False
                try:
                    async with self._client.stream(
                        "POST", url, headers=headers, json=attempt_body
                    ) as response:
                        if not _is_success(response.status_code):
                            raw = await response.aread()
                            if (
                                attempt + 1 < attempts
                                and response.status_code in STREAM_USAGE_RETRY_STATUSES
                            ):
                                attempt_body = _without_stream_usage(body)
                                retry_without_option = True
                            else:
                                status = "error"
                                error_text = f"HTTP {response.status_code}"
                                raise _http_error(
                                    response.status_code, raw.decode("utf-8", "replace")
                                )
                        else:
                            buffer = bytearray()
                            async for chunk in response.aiter_bytes():
                                _raise_if_cancelled(cancel)
                                if len(raw_capture) < RAW_SSE_CAPTURE_LIMIT:
                                    room = RAW_SSE_CAPTURE_LIMIT - len(raw_capture)
                                    raw_capture.extend(chunk[:room])
                                    if len(chunk) > room:
                                        capture_truncated = True
                                else:
                                    capture_truncated = True
                                buffer.extend(chunk)
                                while True:
                                    newline = buffer.find(b"\n")
                                    if newline < 0:
                                        break
                                    line = bytes(buffer[:newline])
                                    del buffer[: newline + 1]
                                    collector.feed(line)
                                    delta = _parse_sse_line(line, parse_delta)
                                    if delta is not None:
                                        if first_token_ms is None:
                                            first_token_ms = int(
                                                (time.monotonic() - t0) * 1000
                                            )
                                        yield delta
                            # Rust flushes a trailing line that never got its newline.
                            if buffer.strip():
                                line = bytes(buffer)
                                collector.feed(line)
                                delta = _parse_sse_line(line, parse_delta)
                                if delta is not None:
                                    if first_token_ms is None:
                                        first_token_ms = int((time.monotonic() - t0) * 1000)
                                    yield delta
                except httpx.RequestError as err:
                    status = "error"
                    error_text = str(err)
                    raise ProviderError(f"LLM stream failed: {err}") from err
                if retry_without_option:
                    collector = usage_tokens.SseUsageCollector()
                    raw_capture.clear()
                    capture_truncated = False
                    first_token_ms = None
                    continue
                break
        except ProviderError as err:
            status = "cancelled" if err.kind == ProviderErrorKind.CANCELLED else "error"
            error_text = str(err)
            raise
        except (asyncio.CancelledError, GeneratorExit):
            status = "cancelled"
            raise
        except Exception as err:
            status = "error"
            error_text = str(err)
            raise
        finally:
            end_inflight_request()
            response_text: str | None = None
            if raw_capture:
                response_text = raw_capture.decode("utf-8", "replace")
                if capture_truncated:
                    response_text += f"\n{TRUNCATION_MARKER}"
            usage = collector.usage()
            self._record_usage(
                body=body,
                response_text=response_text,
                started_at_ms=started_at_ms,
                t0=t0,
                status=status,
                error=error_text,
                stream=True,
                first_token_ms=first_token_ms,
                usage=usage if usage != (None, None) else None,
                completion_text=collector.text() or None,
            )


# ---------------------------------------------------------------------------
# Chat-level helpers
# ---------------------------------------------------------------------------


async def stream_chat(
    config: LlmConfig,
    request: ChatRequest,
    *,
    cancel: asyncio.Event | None = None,
) -> AsyncIterator[ChatDelta]:
    """Stream assistant text deltas for one prompt.

    Convenience wrapper over :meth:`LlmClient.iter_text_stream`; it owns the
    ``httpx.AsyncClient`` for the duration of the stream.
    """
    async with LlmClient(config) as client:
        async for delta in client.iter_text_stream(
            request.system, request.user, request.images, cancel=cancel
        ):
            yield ChatDelta(text=delta)


async def complete_chat(
    config: LlmConfig,
    request: ChatRequest,
    *,
    cancel: asyncio.Event | None = None,
) -> ChatResult:
    """Non-streaming counterpart of :func:`stream_chat`."""
    async with LlmClient(config) as client:
        text = await client.generate_text(
            request.system, request.user, request.images, cancel=cancel
        )
    return ChatResult(text=text)


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


class _HeaderDict(MutableMapping[str, str]):
    """Case-insensitive lookup, original casing preserved for the wire.

    Rust stores headers in a ``HeaderMap`` where ``get("authorization")`` also
    finds ``Authorization``; reproducing that here keeps the port honest for
    callers that inspect the built headers.
    """

    __slots__ = ("_items",)

    def __init__(self, items: Iterable[tuple[str, str]] = ()) -> None:
        self._items: dict[str, tuple[str, str]] = {}
        for name, value in items:
            self[name] = value

    def __getitem__(self, key: str) -> str:
        return self._items[key.lower()][1]

    def __setitem__(self, key: str, value: str) -> None:
        self._items[key.lower()] = (key, value)

    def __delitem__(self, key: str) -> None:
        del self._items[key.lower()]

    def __iter__(self) -> Iterator[str]:
        return (name for name, _value in self._items.values())

    def __len__(self) -> int:
        return len(self._items)


class _HeaderMap:
    """Case-insensitive header bag with ``HeaderMap`` insert/remove semantics."""

    __slots__ = ("_items",)

    def __init__(self, items: Iterable[tuple[str, str]] = ()) -> None:
        self._items: dict[str, tuple[str, str]] = {}
        for name, value in items:
            self.insert(name, value)

    def insert(self, name: str, value: str) -> None:
        self._items[name.lower()] = (name, value)

    def remove(self, name: str) -> None:
        self._items.pop(name.lower(), None)

    def as_dict(self) -> _HeaderDict:
        return _HeaderDict(self._items.values())


def openai_headers(config: LlmConfig, url: str) -> _HeaderDict:
    """Port of ``openai_headers`` (Azure swaps Bearer for ``api-key``)."""
    headers = custom_headers(config)
    headers.insert("Content-Type", "application/json")
    key = config.api_key.strip()
    if key:
        if is_azure_endpoint(url):
            headers.insert("api-key", _parse_header_value(key, "Invalid API key header"))
        else:
            headers.insert(
                "Authorization",
                _parse_header_value(f"Bearer {key}", "Invalid authorization header"),
            )
    return headers.as_dict()


def anthropic_headers(config: LlmConfig, url: str) -> _HeaderDict:
    """Port of ``anthropic_headers``.

    Bearer-auth gateways drop any custom ``x-api-key`` first, so a stale key
    from app state cannot leak next to the real credential.
    """
    headers = custom_headers(config)
    headers.insert("Content-Type", "application/json")
    headers.insert("anthropic-version", ANTHROPIC_VERSION)
    key = config.api_key.strip()
    if key:
        if requires_bearer_auth(url):
            headers.remove("x-api-key")
            headers.insert(
                "Authorization",
                _parse_header_value(f"Bearer {key}", "Invalid API key header"),
            )
        else:
            headers.insert(
                "x-api-key", _parse_header_value(key, "Invalid API key header")
            )
    return headers.as_dict()


def google_headers(config: LlmConfig) -> _HeaderDict:
    """Port of ``google_headers``."""
    headers = custom_headers(config)
    headers.insert("Content-Type", "application/json")
    key = config.api_key.strip()
    if key:
        headers.insert(
            "x-goog-api-key", _parse_header_value(key, "Invalid API key header")
        )
    return headers.as_dict()


def custom_headers(config: LlmConfig) -> _HeaderMap:
    """Port of ``custom_headers``: validate every name/value before use."""
    headers = _HeaderMap()
    for raw_name, raw_value in config.custom_headers.items():
        name = raw_name.strip()
        if not name or any(char not in _HEADER_NAME_CHARS for char in name):
            raise ProviderError(
                f"Invalid custom header name '{name}': invalid header name",
                kind=ProviderErrorKind.CONFIG,
            )
        value = _parse_header_value(
            raw_value.strip(), f"Invalid custom header value for '{name}'"
        )
        headers.insert(name, value)
    return headers


def _parse_header_value(value: str, message: str) -> str:
    """Reject anything ``HeaderValue::from_str`` would reject (CR/LF injection)."""
    if any(not (0x20 <= ord(char) <= 0x7E or char == "\t") for char in value):
        raise ProviderError(
            f"{message}: failed to parse header value", kind=ProviderErrorKind.CONFIG
        )
    return value


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


def openai_user_content(user: str, images: Sequence[AgentImage]) -> Any:
    """Plain string for text-only turns, block list once an image is attached."""
    if not images:
        return user
    blocks: list[dict[str, Any]] = [{"type": "text", "text": user}]
    for image in images:
        blocks.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{image.media_type};base64,{image.data_base64}"
                },
            }
        )
    return blocks


def anthropic_user_content(user: str, images: Sequence[AgentImage]) -> list[dict[str, Any]]:
    """Anthropic always uses a block list, even without images."""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": user}]
    for image in images:
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image.media_type,
                    "data": image.data_base64,
                },
            }
        )
    return blocks


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


def _parse_sse_line(line: bytes, parse_delta: Callable[[str], str | None]) -> str | None:
    """Port of ``collect_sse_line`` for one raw line (newline already removed)."""
    text = line.decode("utf-8", "replace").strip()
    if not text.startswith("data:"):
        return None
    data = text[len("data:") :].strip()
    if not data or data == "[DONE]":
        return None
    delta = parse_delta(data)
    if delta:  # Rust skips empty deltas but still considers the line handled.
        return delta
    return None


def parse_openai_delta(data: str) -> str | None:
    """Port of ``parse_openai_delta`` (``delta`` wins over ``message``)."""
    parsed = _loads(data)
    if not isinstance(parsed, Mapping):
        return None
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return None
    message = choice["delta"] if "delta" in choice else choice.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    return content if isinstance(content, str) else None


def parse_anthropic_delta(data: str) -> str | None:
    """Port of ``parse_anthropic_delta`` (``content_block_delta`` only)."""
    parsed = _loads(data)
    if not isinstance(parsed, Mapping):
        return None
    if parsed.get("type") != "content_block_delta":
        return None
    delta = parsed.get("delta")
    if not isinstance(delta, Mapping):
        return None
    text = delta.get("text")
    return text if isinstance(text, str) else None


def parse_google_delta(data: str) -> str | None:
    """Port of ``parse_google_delta`` (concatenated text parts)."""
    parsed = _loads(data)
    if not isinstance(parsed, Mapping):
        return None
    candidates = parsed.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    candidate = candidates[0]
    if not isinstance(candidate, Mapping):
        return None
    content = candidate.get("content")
    if not isinstance(content, Mapping):
        return None
    parts = content.get("parts")
    if not isinstance(parts, list):
        return None
    joined = "".join(
        part["text"] for part in parts if isinstance(part, Mapping) and isinstance(part.get("text"), str)
    )
    return joined or None


def _openai_completion_text(text: str) -> str:
    parsed = _loads(text)
    if not isinstance(parsed, Mapping):
        raise ProviderError("Invalid LLM JSON: expected a JSON object")
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return ""
    message = choice.get("message")
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _anthropic_completion_text(text: str) -> str:
    parsed = _loads(text)
    if not isinstance(parsed, Mapping):
        raise ProviderError("Invalid LLM JSON: expected a JSON object")
    blocks = parsed.get("content")
    if not isinstance(blocks, list):
        return ""
    return "".join(
        block["text"]
        for block in blocks
        if isinstance(block, Mapping)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def _google_completion_text(text: str) -> str:
    parsed = _loads(text)
    if not isinstance(parsed, Mapping):
        raise ProviderError("Invalid LLM JSON: expected a JSON object")
    candidates = parsed.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    candidate = candidates[0]
    if not isinstance(candidate, Mapping):
        return ""
    content = candidate.get("content")
    if not isinstance(content, Mapping):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return "".join(
        part["text"]
        for part in parts
        if isinstance(part, Mapping) and isinstance(part.get("text"), str)
    )


def _loads(text: str) -> Any:
    """``serde_json::from_str::<Value>`` equivalent that never raises."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------


def build_ollama_url(base: str) -> str:
    """Port of ``build_ollama_url`` (host, ``/v1`` or full path all collapse)."""
    trimmed = base.strip().rstrip("/")
    lowered = trimmed.lower()
    if lowered.endswith("/v1/chat/completions"):
        trimmed = trimmed[: -len("/v1/chat/completions")]
    elif lowered.endswith("/v1"):
        trimmed = trimmed[: -len("/v1")]
    return f"{trimmed}/v1/chat/completions"


def build_custom_openai_url(config: LlmConfig) -> str:
    """Port of ``build_custom_openai_url`` (Azure endpoints win)."""
    base = config.custom_endpoint.strip().rstrip("/")
    if is_azure_endpoint(base):
        try:
            return build_azure_url(config)
        except ProviderError:
            return base
    if base.lower().endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def build_azure_url(config: LlmConfig) -> str:
    """Port of ``build_azure_url`` (deployment name is the model)."""
    endpoint = config.custom_endpoint.strip().rstrip("/")
    if not endpoint:
        raise ProviderError("Azure endpoint is required", kind=ProviderErrorKind.CONFIG)
    configured_version = (config.azure_api_version or "").strip()
    api_version = configured_version or AZURE_OPENAI_API_VERSION
    if "/openai/deployments/" in endpoint.lower():
        separator = "&" if "?" in endpoint else "?"
        return f"{endpoint}{separator}api-version={api_version}"
    return (
        f"{endpoint}/openai/deployments/"
        f"{url_encode_path_segment(config.model)}/chat/completions?api-version={api_version}"
    )


def build_anthropic_url(base: str) -> str:
    """Port of ``build_anthropic_url`` (adds ``/v1`` and ``/messages`` as needed)."""
    normalized = normalize_minimax_anthropic_base(base.strip())
    trimmed = normalized.rstrip("/")
    lowered = trimmed.lower()
    if lowered.endswith("/v1/messages"):
        return trimmed
    if lowered.endswith("/v1"):
        return f"{trimmed}/messages"
    return f"{trimmed}/v1/messages"


def normalize_minimax_anthropic_base(base: str) -> str:
    """Port of ``normalize_minimax_anthropic_base``.

    A bare MiniMax host (or ``/v1`` / ``/v1/messages``) is rewritten to
    ``/anthropic``; any real path is left alone so gateways keep working.
    """
    parts = urlsplit(base)
    host = (parts.hostname or "").lower()
    if not parts.scheme or not host or host not in _MINIMAX_HOSTS:
        return base
    path = parts.path.rstrip("/")
    version: str | None = None
    if path.startswith("/v"):
        version = path[len("/v") :]
        if version.endswith("/messages"):
            version = version[: -len("/messages")]
    is_generic_messages = bool(version) and version.isdigit()
    if not (path in ("", "/") or is_generic_messages):
        return base
    return urlunsplit((parts.scheme, parts.netloc, "/anthropic", "", "")).rstrip("/")


def is_azure_endpoint(url: str) -> bool:
    """Port of ``is_azure_endpoint``."""
    lowered = url.lower()
    return ".openai.azure.com" in lowered or "/openai/deployments/" in lowered


def requires_bearer_auth(url: str) -> bool:
    """Port of ``requires_bearer_auth``.

    Host is matched exactly (a gateway whose *path* contains ``minimax.io``
    keeps ``x-api-key``), and the path prefix is compared after trimming
    trailing slashes, like Rust.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not parts.scheme or not host:
        return False
    path = parts.path.rstrip("/").lower()
    return (
        (host in _ANTHROPIC_BEARER_HOSTS and path.startswith("/anthropic"))
        or (host == "coding.dashscope.aliyuncs.com" and path.startswith("/apps/anthropic"))
        or (host == "token-plan-cn.xiaomimimo.com" and path.startswith("/anthropic"))
        or (host == "api.kimi.com" and path.startswith("/coding"))
        or (host in _ANTHROPIC_BEARER_MOONSHOT_HOSTS and path.startswith("/anthropic"))
    )


def url_encode_path_segment(value: str) -> str:
    """RFC 3986 unreserved characters stay, every other byte becomes ``%XX``."""
    out: list[str] = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        if char.isalnum() and byte < 0x80 or char in "-_.~":
            out.append(char)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def _minimax_base(config: LlmConfig) -> str:
    """MiniMax falls back to its own Anthropic-compatible host."""
    configured = config.custom_endpoint.strip()
    return configured or MINIMAX_ANTHROPIC_BASE


# ---------------------------------------------------------------------------
# Reasoning / token-budget adaptation
# ---------------------------------------------------------------------------


def apply_openai_reasoning(body: dict[str, Any], config: LlmConfig) -> None:
    """Port of ``apply_openai_reasoning``; generic gateways get nothing."""
    reasoning = config.reasoning
    if reasoning is None:
        return
    if is_deepseek_endpoint(config) and supports_deepseek_thinking_param(config):
        if reasoning.mode == "off":
            body["thinking"] = {"type": "disabled"}
        return
    if config.provider == Provider.OLLAMA.value:
        if reasoning.mode == "off":
            body["reasoning_effort"] = "none"
        elif reasoning.mode in ("low", "medium", "high"):
            body["reasoning_effort"] = reasoning.mode
        elif reasoning.mode == "max":
            body["reasoning_effort"] = "high"
        return
    if config.provider not in (Provider.OPENAI.value, Provider.AZURE.value):
        return
    if not is_openai_reasoning_model(config):
        return
    mode = reasoning.mode
    future = is_openai_future_reasoning_model(config)
    if mode == "off":
        if future:
            body["reasoning_effort"] = "none"
    elif mode in ("low", "medium", "high"):
        body["reasoning_effort"] = mode
    elif mode == "max" and future:
        body["reasoning_effort"] = "xhigh"


def adapt_openai_strict_completion_body(body: dict[str, Any], config: LlmConfig) -> None:
    """Port of ``adapt_openai_strict_completion_body`` (``max_completion_tokens``)."""
    custom_azure = config.is_custom and is_azure_endpoint(config.custom_endpoint)
    strict_model = is_openai_reasoning_model(config) or (
        custom_azure and config.azure_model_family == "gpt5"
    )
    if not strict_model:
        return
    if config.provider not in (Provider.OPENAI.value, Provider.AZURE.value) and not custom_azure:
        return
    if "max_tokens" in body:
        body["max_completion_tokens"] = body.pop("max_tokens")


def apply_anthropic_reasoning(body: dict[str, Any], config: LlmConfig) -> None:
    """Port of ``apply_anthropic_reasoning`` (adaptive for Claude 4.6+)."""
    reasoning = config.reasoning
    if reasoning is None or config.provider != Provider.ANTHROPIC.value:
        return
    if reasoning.mode == "off":
        return
    budget = reasoning_budget(reasoning)
    if budget is None:
        return
    if is_claude_46_or_later(config.model):
        effort = {"low": "low", "medium": "medium", "max": "max"}.get(
            reasoning.mode or "", "high"
        )
        body["thinking"] = {"type": "adaptive"}
        body["output_config"] = {"effort": effort}
        return
    body["thinking"] = {"type": "enabled", "budget_tokens": budget}
    # Thinking budget is counted inside max_tokens, so raise the ceiling.
    body["max_tokens"] = max(budget + 1024, DEFAULT_MAX_TOKENS)


def apply_google_reasoning(body: dict[str, Any], config: LlmConfig) -> None:
    """Port of ``apply_google_reasoning``."""
    reasoning = config.reasoning
    if reasoning is None:
        return
    generation_config = body.setdefault("generationConfig", {})
    if reasoning.mode == "off":
        if is_gemini_thinking_required(config.model):
            return
        generation_config["thinkingConfig"] = {"thinkingBudget": 0}
        return
    if is_gemini_3(config.model) and reasoning_budget(reasoning) is not None:
        level = {"low": "low", "medium": "medium"}.get(reasoning.mode or "", "high")
        generation_config["thinkingConfig"] = {"thinkingLevel": level}
        return
    budget = reasoning_budget(reasoning)
    if budget is not None:
        generation_config["thinkingConfig"] = {"thinkingBudget": budget}


def is_claude_46_or_later(model: str) -> bool:
    """Port of ``is_claude_46_or_later`` (only the 4.x families are parsed)."""
    lowered = model.lower()
    for prefix in ("claude-opus-4-", "claude-sonnet-4-", "claude-haiku-4-"):
        if lowered.startswith(prefix):
            tail = lowered[len(prefix) :]
            break
    else:
        return False
    first_token = tail.replace("_", "-").replace(".", "-").split("-")[0]
    if not first_token.isdigit():
        return False
    return int(first_token) >= 6


def is_openai_reasoning_model(config: LlmConfig) -> bool:
    """Port of ``is_openai_reasoning_model`` (gpt-5+ or o-series)."""
    if config.provider == Provider.AZURE.value and config.azure_model_family == "gpt5":
        return True
    lowered = config.model.lower()
    major = openai_gpt_major(lowered)
    if major is not None and major >= 5:
        return True
    if lowered.startswith("o") and len(lowered) > 1:
        return lowered[1].isdigit()
    return False


def is_openai_future_reasoning_model(config: LlmConfig) -> bool:
    """Port of ``is_openai_future_reasoning_model`` (gpt-6+)."""
    major = openai_gpt_major(config.model.lower())
    return major is not None and major >= 6


def openai_gpt_major(model: str) -> int | None:
    """Port of ``openai_gpt_major``; ``gpt-4o`` yields ``None`` by design."""
    if not model.startswith("gpt-"):
        return None
    tail = model[len("gpt-") :]
    digits = ""
    for char in tail:
        if not char.isdigit():
            break
        digits += char
    delimiter = tail[len(digits)] if len(tail) > len(digits) else None
    if not digits or (delimiter is not None and delimiter not in ".-_"):
        return None
    return int(digits)


def is_gemini_3(model: str) -> bool:
    """Port of ``is_gemini_3``."""
    lowered = model.lower()
    return lowered.startswith(("gemini-3-", "gemini-3.", "gemini_3_", "gemini_3."))


def is_gemini_thinking_required(model: str) -> bool:
    """Port of ``is_gemini_thinking_required`` (cannot disable thinking)."""
    lowered = model.lower()
    return lowered.startswith("gemini-2.5-pro") or is_gemini_3(model)


def reasoning_budget(reasoning: LlmReasoningConfig) -> int | None:
    """Port of ``reasoning_budget``."""
    mode = reasoning.mode
    if mode == "custom":
        return reasoning.budget_tokens
    if mode == "low":
        return 1024
    if mode == "medium":
        return 4096
    if mode in ("high", "max"):
        return 8192
    return None


def is_deepseek_endpoint(config: LlmConfig) -> bool:
    """Port of ``is_deepseek_endpoint``."""
    endpoint = config.custom_endpoint.lower()
    return "api.deepseek.com" in endpoint or "api.deepseek.cn" in endpoint


def supports_deepseek_thinking_param(config: LlmConfig) -> bool:
    """Port of ``supports_deepseek_thinking_param``."""
    model = config.model.lower().replace("_", "-")
    return model.startswith(("deepseek-v4", "deepseek-flash"))


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def trim_error_body(text: str) -> str:
    """Port of ``trim_error_body`` (800 characters, UTF-8 safe by construction)."""
    trimmed = text.strip()
    if len(trimmed) <= ERROR_BODY_MAX_CHARS:
        return trimmed
    return f"{trimmed[:ERROR_BODY_MAX_CHARS]}..."


def classify_http_status(status: int, body: str) -> ProviderErrorKind:
    """Derive a failure kind from the HTTP status.

    Python-side only: Rust collapses every failure into a string. The
    ``context_length`` branch is a best-effort body heuristic because no
    provider returns a stable machine-readable code we could rely on.
    """
    if status in (401, 403):
        return ProviderErrorKind.AUTH
    if status == 429:
        return ProviderErrorKind.RATE_LIMIT
    if status in (408, 504):
        return ProviderErrorKind.TIMEOUT
    lowered = body.lower()
    if any(
        marker in lowered
        for marker in (
            "context_length_exceeded",
            "context length",
            "maximum context",
            "prompt is too long",
        )
    ):
        return ProviderErrorKind.CONTEXT_LENGTH
    return ProviderErrorKind.PROVIDER


def _http_error(status: int, text: str) -> ProviderError:
    """Build the Rust-shaped message ``LLM HTTP <code> <reason>: <body>``."""
    reason = http.client.responses.get(status, "")
    label = f"{status} {reason}".strip()
    return ProviderError(
        f"LLM HTTP {label}: {trim_error_body(text)}",
        kind=classify_http_status(status, text),
        status=status,
    )


def _is_success(status: int) -> bool:
    return 200 <= status < 300


def _raise_if_cancelled(cancel: asyncio.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ProviderError(CANCELLED_MESSAGE, kind=ProviderErrorKind.CANCELLED)


# ---------------------------------------------------------------------------
# Config coercion helpers (serde-shaped errors)
# ---------------------------------------------------------------------------


def _opt_str(data: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key in data and data[key] is not None:
            value = data[key]
            if not isinstance(value, str):
                raise ValueError(f"invalid type for field `{key}`: expected a string")
            return value
    return None


def _opt_int(data: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        if key in data and data[key] is not None:
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"invalid type for field `{key}`: expected an integer")
            return value
    return None


def _opt_bool(data: Mapping[str, Any], *keys: str) -> bool | None:
    for key in keys:
        if key in data and data[key] is not None:
            value = data[key]
            if not isinstance(value, bool):
                raise ValueError(f"invalid type for field `{key}`: expected a boolean")
            return value
    return None


def _opt_str_map(data: Mapping[str, Any], *keys: str) -> dict[str, str]:
    for key in keys:
        if key in data and data[key] is not None:
            value = data[key]
            if not isinstance(value, Mapping):
                raise ValueError(f"invalid type for field `{key}`: expected an object")
            result: dict[str, str] = {}
            for name, item in value.items():
                if not isinstance(name, str) or not isinstance(item, str):
                    raise ValueError(
                        f"invalid type for field `{key}`: expected string values"
                    )
                result[name] = item
            return result
    return {}


def _opt_any_map(data: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    for key in keys:
        if key in data and data[key] is not None:
            value = data[key]
            if not isinstance(value, Mapping):
                raise ValueError(f"invalid type for field `{key}`: expected an object")
            return dict(value)
    return {}
