"""Redaction + truncation for stored request/response payloads.

Stored detail bodies may contain API keys, auth headers, image data URIs and
multi-megabyte payloads; everything is sanitized before it reaches SQLite.
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 128 * 1024
MAX_ERROR_CHARS = 1000

TRUNCATION_MARKER = "…[truncated]"
REDACTED = "<redacted>"
IMAGE_OMITTED = "<image omitted>"

_DATA_URI_RE = re.compile(
    r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+", re.IGNORECASE
)

_SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "api_key",
        "apikey",
        "x_api_key",
        "x_goog_api_key",
        "x_llm_wiki_token",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "bearer",
    }
)

_SENSITIVE_SUFFIXES = (
    "_secret",
    "_password",
    "_passwd",
    "_api_key",
    "_apikey",
    "_access_token",
    "_refresh_token",
    "_auth_token",
)

#: Loose inline credential scrubber for non-JSON request bodies / errors.
_INLINE_CREDENTIAL_RE = re.compile(
    r"(?i)(authorization|api[_-]?key|x-api-key|token|secret|password)"
    r"([\"']?\s*[:=]\s*[\"']?)([^\"'\s,}]+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/\-]+=*")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}")


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_KEYS:
        return True
    return normalized.endswith(_SENSITIVE_SUFFIXES)


def _is_image_container(node: dict[str, Any]) -> bool:
    node_type = node.get("type")
    if isinstance(node_type, str) and node_type in ("image_url", "image", "input_image"):
        return True
    return "inlineData" in node or "inline_data" in node


def _redact_string(text: str) -> str:
    if "data:image/" in text:
        return _DATA_URI_RE.sub(IMAGE_OMITTED, text)
    return text


def redact_value(value: Any) -> Any:
    """Recursively strip secrets and image data URIs from a JSON-like value."""
    if isinstance(value, dict):
        if _is_image_container(value):
            return IMAGE_OMITTED
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_sensitive_key(key_text):
                out[key_text] = REDACTED
                continue
            if (
                key_text.lower() == "source"
                and isinstance(item, dict)
                and item.get("type") in ("base64", "image")
            ):
                out[key_text] = IMAGE_OMITTED
                continue
            if key_text.lower() in ("data", "b64_json") and isinstance(item, str):
                parent_like = any(
                    k in value for k in ("mimeType", "mime_type", "media_type", "mediaType")
                )
                if parent_like or len(item) > 512:
                    out[key_text] = IMAGE_OMITTED
                    continue
            out[key_text] = redact_value(item)
        return out
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


def truncate_text(text: str, max_bytes: int) -> str:
    """Cut ``text`` to at most ``max_bytes`` UTF-8 bytes + truncation marker."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker_bytes = TRUNCATION_MARKER.encode("utf-8")
    budget = max(0, max_bytes - len(marker_bytes))
    head = encoded[:budget].decode("utf-8", "ignore")
    return head + TRUNCATION_MARKER


def _inline_redact(text: str) -> str:
    redacted = _DATA_URI_RE.sub(IMAGE_OMITTED, text)
    redacted = _BEARER_RE.sub(f"Bearer {REDACTED}", redacted)
    redacted = _SK_TOKEN_RE.sub(REDACTED, redacted)

    def _replace(match: re.Match[str]) -> str:
        return f"{match.group(1)}{match.group(2)}{REDACTED}"

    return _INLINE_CREDENTIAL_RE.sub(_replace, redacted)


def redact_request_body(raw: Any) -> str | None:
    """Serialize a request body for storage: redacted, JSON, ≤ 64 KB."""
    if raw is None:
        return None
    try:
        payload = raw
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8", "replace")
        if isinstance(payload, str):
            stripped = payload.strip()
            if not stripped:
                return None
            if stripped[0] in "{[":
                try:
                    payload = json.loads(stripped)
                except ValueError:
                    return truncate_text(
                        _inline_redact(payload), MAX_REQUEST_BYTES
                    )
            else:
                return truncate_text(_inline_redact(payload), MAX_REQUEST_BYTES)
        sanitized = redact_value(payload)
        serialized = json.dumps(sanitized, ensure_ascii=False, default=str)
        return truncate_text(serialized, MAX_REQUEST_BYTES)
    except Exception:  # noqa: BLE001 - redaction failure must not break storage
        return None


def redact_response_body(raw: Any) -> str | None:
    """Response body for storage: image data URIs stripped, ≤ 128 KB."""
    if raw is None:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        if not isinstance(raw, str):
            raw = json.dumps(raw, ensure_ascii=False, default=str)
        return truncate_text(_redact_string(raw), MAX_RESPONSE_BYTES)
    except Exception:  # noqa: BLE001
        return None


def redact_error(error: Any) -> str | None:
    if error is None:
        return None
    try:
        text = str(error).strip()
    except Exception:  # noqa: BLE001
        return None
    if not text:
        return None
    text = _inline_redact(text)
    if len(text) > MAX_ERROR_CHARS:
        text = text[:MAX_ERROR_CHARS] + TRUNCATION_MARKER
    return text
