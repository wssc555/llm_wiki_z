"""Token parsing / estimation helpers for the usage log.

API-reported usage always wins; when a provider omits it (or omits one side)
we fall back to a local estimate. ``tiktoken`` is used when it can be loaded
without network access; otherwise a deterministic character heuristic keeps
the estimate path working offline (CJK is counted roughly per character,
ASCII at ~4 chars/token).
"""

from __future__ import annotations

import json
import logging
import math
import threading
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

#: Fixed per-image estimate used when the provider does not report tokens.
IMAGE_TOKEN_ESTIMATE = 853

_DEFAULT_ENCODING = "o200k_base"

#: Maximum wait for loading an encoding (file or first-run download). On a
#: cold offline install tiktoken would otherwise block on HTTP retries; past
#: this point we permanently fall back to the character heuristic.
ENCODER_LOAD_TIMEOUT = 1.0

_O200K_PREFIXES = ("gpt-4o", "gpt-4.1", "gpt-5", "chatgpt-4o", "o1", "o3", "o4")
_CL100K_PREFIXES = (
    "gpt-3.5",
    "gpt-35",
    "gpt-4",
    "text-embedding-ada",
    "text-embedding-3",
    "davinci",
    "curie",
)

_encoder_failed: set[str] = set()


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    return None


def _first_int(mapping: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = _as_int(mapping.get(key))
        if value is not None:
            return value
    return None


# ── API usage extraction ────────────────────────────────────────────────


def extract_usage_from_payload(payload: Any) -> tuple[int | None, int | None]:
    """Extract ``(input_tokens, output_tokens)`` from a provider JSON payload.

    Handles OpenAI (``usage.prompt_tokens`` / ``completion_tokens``),
    Anthropic (``usage.input_tokens`` / ``output_tokens``, including
    ``message.usage``), and Google (``usageMetadata``).
    """
    input_tokens: int | None = None
    output_tokens: int | None = None
    if not isinstance(payload, dict):
        return input_tokens, output_tokens

    meta = payload.get("usageMetadata")
    if isinstance(meta, dict):
        prompt = _as_int(meta.get("promptTokenCount"))
        candidates = _as_int(meta.get("candidatesTokenCount"))
        thoughts = _as_int(meta.get("thoughtsTokenCount"))
        if prompt is not None:
            input_tokens = prompt
        if candidates is not None or thoughts is not None:
            output_tokens = (candidates or 0) + (thoughts or 0)

    usage: Any = payload.get("usage")
    if not isinstance(usage, dict):
        message = payload.get("message")
        if isinstance(message, dict):
            usage = message.get("usage")
    if isinstance(usage, dict):
        prompt = _first_int(usage, "prompt_tokens", "input_tokens", "promptTokens", "inputTokens")
        completion = _first_int(
            usage, "completion_tokens", "output_tokens", "completionTokens", "outputTokens"
        )
        cache_creation = _as_int(usage.get("cache_creation_input_tokens"))
        cache_read = _as_int(usage.get("cache_read_input_tokens"))
        if prompt is not None:
            input_tokens = prompt + (cache_creation or 0) + (cache_read or 0)
        elif cache_creation is not None or cache_read is not None:
            input_tokens = (cache_creation or 0) + (cache_read or 0)
        if completion is not None:
            output_tokens = completion

        # OpenAI's nested ``prompt_tokens_details``/``completion_tokens_details``
        # are already covered by the totals above; nothing else to add.

    return input_tokens, output_tokens


def extract_assistant_text(payload: Any) -> str | None:
    """Best-effort assistant text from a non-streaming provider payload."""
    if not isinstance(payload, dict):
        return None
    parts: list[str] = []

    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and isinstance(block.get("text"), str):
                            parts.append(block["text"])
            text = choice.get("text")
            if isinstance(text, str):
                parts.append(text)

    content = payload.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)

    candidates = payload.get("candidates")
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            inner = candidate.get("content")
            parts_nodes = inner.get("parts") if isinstance(inner, dict) else None
            if isinstance(parts_nodes, list):
                for part in parts_nodes:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        parts.append(part["text"])

    joined = "".join(parts)
    return joined if joined else None


def _extract_delta_text(payload: dict[str, Any]) -> str:
    """Pull incremental assistant text out of one SSE JSON frame."""
    parts: list[str] = []
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str):
                    parts.append(content)
            text = choice.get("text")
            if isinstance(text, str):
                parts.append(text)
            message = choice.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                parts.append(message["content"])
    delta = payload.get("delta")
    if isinstance(delta, dict):
        text = delta.get("text")
        if isinstance(text, str):
            parts.append(text)
    candidates = payload.get("candidates")
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            inner = candidate.get("content")
            nodes = inner.get("parts") if isinstance(inner, dict) else None
            if isinstance(nodes, list):
                for node in nodes:
                    if isinstance(node, dict) and isinstance(node.get("text"), str):
                        parts.append(node["text"])
    content = payload.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "".join(parts)


class SseUsageCollector:
    """Side-channel parser for SSE frames: captures usage + completion text.

    Frames are fed before the existing delta parser so the text path stays
    untouched. Lines that are not JSON are ignored; parsing failures never
    propagate.
    """

    __slots__ = ("input_tokens", "output_tokens", "_text_parts")

    def __init__(self) -> None:
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self._text_parts: list[str] = []

    def feed(self, line: bytes | str) -> None:
        try:
            text = line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else line
            stripped = text.strip()
            if not stripped:
                return
            if stripped.startswith("data:"):
                data = stripped[len("data:") :].strip()
            elif stripped.startswith("{") or stripped.startswith("["):
                data = stripped
            else:
                return
            if not data or data == "[DONE]":
                return
            payload = json.loads(data)
        except Exception:  # noqa: BLE001 - collector must never break the stream
            return
        self._consume(payload)

    def feed_text(self, text: str) -> None:
        for line in text.splitlines():
            self.feed(line)

    def _consume(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        frame_type = payload.get("type")
        if frame_type == "message_start":
            message = payload.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                prompt = _as_int(usage.get("input_tokens"))
                cache_creation = _as_int(usage.get("cache_creation_input_tokens"))
                cache_read = _as_int(usage.get("cache_read_input_tokens"))
                if prompt is not None or cache_creation is not None or cache_read is not None:
                    self.input_tokens = (
                        (prompt or 0) + (cache_creation or 0) + (cache_read or 0)
                    )
            # message_start carries a placeholder output_tokens (usually 1);
            # the final value arrives in message_delta.
            text = _extract_delta_text(payload)
            if text:
                self._text_parts.append(text)
            return
        if frame_type == "message_delta":
            usage = payload.get("usage")
            if isinstance(usage, dict):
                output = _as_int(usage.get("output_tokens"))
                if output is not None:
                    self.output_tokens = output
            text = _extract_delta_text(payload)
            if text:
                self._text_parts.append(text)
            return

        extracted_input, extracted_output = extract_usage_from_payload(payload)
        if extracted_input is not None:
            self.input_tokens = extracted_input
        if extracted_output is not None:
            self.output_tokens = extracted_output
        text = _extract_delta_text(payload)
        if text:
            self._text_parts.append(text)

    def usage(self) -> tuple[int | None, int | None]:
        return self.input_tokens, self.output_tokens

    def text(self) -> str:
        return "".join(self._text_parts)


def analyze_response_text(raw_text: str) -> tuple[tuple[int | None, int | None] | None, str | None]:
    """Recover ``(usage, completion_text)`` from a raw JSON or SSE response."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, None
    stripped = raw_text.lstrip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            inp, out = extract_usage_from_payload(payload)
            usage = (inp, out) if inp is not None or out is not None else None
            return usage, extract_assistant_text(payload)
    collector = SseUsageCollector()
    collector.feed_text(raw_text)
    inp, out = collector.usage()
    usage = (inp, out) if inp is not None or out is not None else None
    text = collector.text() or None
    return usage, text


# ── Estimation fallback ─────────────────────────────────────────────────


def _encoding_name_for(model: str) -> str:
    name = (model or "").strip().lower()
    if not name:
        return _DEFAULT_ENCODING
    if name.startswith(_O200K_PREFIXES):
        return "o200k_base"
    if name.startswith(_CL100K_PREFIXES):
        return "cl100k_base"
    return _DEFAULT_ENCODING


@lru_cache(maxsize=4)
def _load_encoding(name: str) -> Any:
    """Load a tiktoken encoding without letting an offline download stall."""
    if name in _encoder_failed:
        return None
    try:
        import tiktoken
    except Exception:  # noqa: BLE001 - optional dependency
        _encoder_failed.add(name)
        logger.debug("tiktoken unavailable; using character token estimate")
        return None
    result: dict[str, Any] = {}

    def _load() -> None:
        try:
            result["encoder"] = tiktoken.get_encoding(name)
        except Exception as err:  # noqa: BLE001
            result["error"] = err

    thread = threading.Thread(target=_load, name="tiktoken-loader", daemon=True)
    thread.start()
    thread.join(ENCODER_LOAD_TIMEOUT)
    if thread.is_alive():
        _encoder_failed.add(name)
        logger.debug("tiktoken encoding %s load timed out; using heuristic", name)
        return None
    if "encoder" not in result:
        _encoder_failed.add(name)
        logger.debug("tiktoken encoding %s unavailable: %s", name, result.get("error"))
        return None
    return result["encoder"]


def _encoder_for(model: str) -> Any:
    return _load_encoding(_encoding_name_for(model))


def _heuristic_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    other = len(text) - ascii_chars
    return max(1, math.ceil(ascii_chars / 4 + other))


def estimate_text_tokens(text: Any, model: str = "") -> int | None:
    if text is None:
        return None
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False)
        except (TypeError, ValueError):
            return None
    if not text:
        return 0
    encoder = _encoder_for(model or "")
    if encoder is not None:
        try:
            return len(encoder.encode(text, disallowed_special=()))
        except Exception:  # noqa: BLE001
            logger.debug("tiktoken encode failed; using heuristic", exc_info=True)
    return _heuristic_tokens(text)


def _is_image_node(node: dict[str, Any]) -> bool:
    node_type = node.get("type")
    if isinstance(node_type, str) and node_type in ("image_url", "image", "input_image"):
        return True
    return "inlineData" in node or "inline_data" in node


def count_request_images(node: Any) -> int:
    """Count image parts in a provider request body (before redaction)."""
    if isinstance(node, dict):
        if _is_image_node(node):
            return 1
        return sum(count_request_images(value) for value in node.values())
    if isinstance(node, list):
        return sum(count_request_images(item) for item in node)
    return 0


def _strip_image_nodes(node: Any) -> Any:
    if isinstance(node, dict):
        if _is_image_node(node):
            return ""
        return {key: _strip_image_nodes(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_strip_image_nodes(item) for item in node]
    return node


_REQUEST_TEXT_KEYS = (
    "messages",
    "system",
    "systemInstruction",
    "contents",
    "input",
    "prompt",
    "instances",
)


def estimate_request_tokens(request_body: Any, model: str = "") -> int | None:
    """Estimate input tokens from the *pre-redaction* request body.

    Images are counted once each at :data:`IMAGE_TOKEN_ESTIMATE` after being
    removed from the text serialization (otherwise base64 would explode the
    estimate).
    """
    if request_body is None:
        return None
    payload = request_body
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith("{"):
            try:
                payload = json.loads(stripped)
            except ValueError:
                payload = None
        else:
            payload = None
        if payload is None:
            return estimate_text_tokens(request_body, model) if isinstance(request_body, str) else None

    images = count_request_images(payload)
    if isinstance(payload, dict):
        pieces: list[Any] = [
            payload[key] for key in _REQUEST_TEXT_KEYS if key in payload
        ]
        target: Any = pieces if pieces else payload
    else:
        target = payload
    serialized = json.dumps(_strip_image_nodes(target), ensure_ascii=False, default=str)
    text_tokens = estimate_text_tokens(serialized, model)
    if text_tokens is None:
        return None
    return text_tokens + images * IMAGE_TOKEN_ESTIMATE


def resolve_usage(
    provider: str,
    request_body: Any,
    response_payload: Any = None,
    *,
    model: str = "",
    usage_hint: tuple[int | None, int | None] | None = None,
    completion_text: str | None = None,
    response_text: str | None = None,
    request_kind: str = "chat",
) -> tuple[int | None, int | None, str]:
    """Resolve final token counts: API usage first, then local estimation."""
    api_input: int | None = None
    api_output: int | None = None
    if usage_hint is not None:
        api_input, api_output = usage_hint
    if api_input is None and api_output is None and response_payload is not None:
        api_input, api_output = extract_usage_from_payload(response_payload)

    if request_kind == "embedding":
        if api_input is not None:
            return api_input, 0, "api"
        estimated_input = estimate_request_tokens(request_body, model)
        if estimated_input is None:
            return None, 0, "none"
        return estimated_input, 0, "estimated"

    if api_input is not None and api_output is not None:
        return api_input, api_output, "api"

    # Analyze the raw response for usage / completion text if not supplied.
    if (
        (api_input is None or api_output is None)
        and response_payload is None
        and response_text
        and completion_text is None
    ):
        analyzed_usage, analyzed_text = analyze_response_text(response_text)
        if usage_hint is None and analyzed_usage is not None:
            hint_in, hint_out = analyzed_usage
            if api_input is None:
                api_input = hint_in
            if api_output is None and request_kind != "embedding":
                api_output = hint_out
        if completion_text is None:
            completion_text = analyzed_text
        if api_input is not None and api_output is not None:
            return api_input, api_output, "api"

    estimated_input: int | None = None
    estimated_output: int | None = None
    if api_input is None:
        estimated_input = estimate_request_tokens(request_body, model)
    if api_output is None:
        if request_kind == "embedding":
            estimated_output = 0
        elif completion_text is not None:
            estimated_output = estimate_text_tokens(completion_text, model)
        elif isinstance(response_payload, str):
            estimated_output = estimate_text_tokens(response_payload, model)
        elif response_text:
            # Last resort when no SSE/JSON text could be recovered.
            estimated_output = estimate_text_tokens(response_text, model)

    final_input = api_input if api_input is not None else estimated_input
    final_output = api_output if api_output is not None else estimated_output
    if (estimated_input is None and api_input is None) or (
        estimated_output is None and api_output is None
    ):
        source = "api"
    else:
        source = "mixed"
    if api_input is not None or api_output is not None:
        return final_input, final_output, source
    if final_input is None and final_output is None:
        return None, None, "none"
    return final_input, final_output, "estimated"
