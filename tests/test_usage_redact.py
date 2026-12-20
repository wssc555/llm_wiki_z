"""Unit tests for usage log redaction + truncation."""

from __future__ import annotations

from llm_wiki_server.usage import redact


def test_redact_value_strips_secret_keys_but_keeps_token_counts() -> None:
    payload = {
        "headers": {
            "Authorization": "Bearer sk-secret",
            "x-api-key": "abc",
            "Content-Type": "application/json",
        },
        "api_key": "k",
        "password": "p",
        "secret": "s",
        "nested": {"access_token": "t"},
        "max_tokens": 2048,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "input_tokens": 7,
        "output_tokens": 3,
        "messages": [{"role": "user", "content": "hi"}],
    }
    out = redact.redact_value(payload)
    assert out["headers"]["Authorization"] == redact.REDACTED
    assert out["headers"]["x-api-key"] == redact.REDACTED
    assert out["headers"]["Content-Type"] == "application/json"
    assert out["api_key"] == redact.REDACTED
    assert out["password"] == redact.REDACTED
    assert out["secret"] == redact.REDACTED
    assert out["nested"]["access_token"] == redact.REDACTED
    assert out["max_tokens"] == 2048
    assert out["prompt_tokens"] == 10
    assert out["completion_tokens"] == 5
    assert out["input_tokens"] == 7
    assert out["output_tokens"] == 3
    assert out["messages"][0]["content"] == "hi"


def test_redact_value_strips_image_data_uris() -> None:
    data_uri = "data:image/png;base64," + "A" * 200
    payload = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "image", "source": {"type": "base64", "data": "B" * 100}},
                ],
            }
        ],
        "contents": [
            {"parts": [{"text": "hi"}, {"inlineData": {"mimeType": "image/png", "data": "C" * 100}}]}
        ],
    }
    out = redact.redact_value(payload)
    text = str(out)
    assert "data:image/png" not in text
    assert "A" * 50 not in text
    assert "B" * 50 not in text
    assert "C" * 50 not in text
    assert redact.IMAGE_OMITTED in text
    assert out["messages"][0]["content"][0]["text"] == "look"


def test_truncate_text_respects_byte_limit_and_multibyte() -> None:
    text = "中" * 1000 + "abc"
    limited = redact.truncate_text(text, 64)
    assert limited.endswith(redact.TRUNCATION_MARKER)
    assert len(limited.encode("utf-8")) <= 64
    # Untouched when small enough.
    assert redact.truncate_text("short", 64) == "short"


def test_redact_request_body_serializes_and_limits() -> None:
    body = {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "x" * 200_000}],
        "apiKey": "secret",
    }
    stored = redact.redact_request_body(body)
    assert stored is not None
    assert "secret" not in stored
    assert stored.endswith(redact.TRUNCATION_MARKER)
    assert len(stored.encode("utf-8")) <= redact.MAX_REQUEST_BYTES


def test_redact_response_body_limits() -> None:
    stored = redact.redact_response_body("y" * 300_000)
    assert stored is not None
    assert stored.endswith(redact.TRUNCATION_MARKER)
    assert len(stored.encode("utf-8")) <= redact.MAX_RESPONSE_BYTES


def test_redact_error_masks_credentials() -> None:
    err = "upstream failed Authorization: Bearer sk-123456 agent token=abc"
    redacted = redact.redact_error(err)
    assert redacted is not None
    assert "sk-123456" not in redacted
    assert "abc" not in redacted
