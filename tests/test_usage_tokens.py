"""Unit tests for usage token parsing + estimation fallback."""

from __future__ import annotations

from llm_wiki_server.usage import tokens


def test_extract_usage_openai_anthropic_google() -> None:
    assert tokens.extract_usage_from_payload(
        {"usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    ) == (10, 5)
    assert tokens.extract_usage_from_payload(
        {"usage": {"input_tokens": 12, "output_tokens": 7}}
    ) == (12, 7)
    # Anthropic cache tokens count toward input.
    assert tokens.extract_usage_from_payload(
        {
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 2,
                "cache_read_input_tokens": 3,
                "output_tokens": 4,
            }
        }
    ) == (15, 4)
    assert tokens.extract_usage_from_payload(
        {
            "usageMetadata": {
                "promptTokenCount": 9,
                "candidatesTokenCount": 4,
                "thoughtsTokenCount": 2,
            }
        }
    ) == (9, 6)
    assert tokens.extract_usage_from_payload({}) == (None, None)
    assert tokens.extract_usage_from_payload("nope") == (None, None)


def test_sse_collector_openai() -> None:
    collector = tokens.SseUsageCollector()
    lines = [
        b'data: {"choices":[{"delta":{"content":"Hel"}}]}',
        b'data: {"choices":[{"delta":{"content":"lo"}}]}',
        b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}',
        b"data: [DONE]",
    ]
    for line in lines:
        collector.feed(line)
    assert collector.usage() == (10, 2)
    assert collector.text() == "Hello"


def test_sse_collector_anthropic() -> None:
    collector = tokens.SseUsageCollector()
    collector.feed_text(
        "\n".join(
            [
                'data: {"type":"message_start","message":{"usage":{"input_tokens":10,'
                '"cache_read_input_tokens":5,"output_tokens":1}}}',
                'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi"}}',
                'data: {"type":"message_delta","usage":{"output_tokens":7}}',
            ]
        )
    )
    assert collector.usage() == (15, 7)
    assert collector.text() == "Hi"


def test_sse_collector_google() -> None:
    collector = tokens.SseUsageCollector()
    collector.feed_text(
        'data: {"candidates":[{"content":{"parts":[{"text":"A"}]}}]}\n'
        'data: {"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2}}\n'
    )
    assert collector.usage() == (3, 2)
    assert collector.text() == "A"


def test_resolve_usage_prefers_api_then_mixed_then_estimated() -> None:
    body = {"messages": [{"role": "user", "content": "hello world"}]}

    assert tokens.resolve_usage(
        "openai", body, usage_hint=(11, 4), model="gpt-4o"
    ) == (11, 4, "api")

    mixed_input, mixed_output, mixed_source = tokens.resolve_usage(
        "openai", body, usage_hint=(11, None), model="gpt-4o", response_text="some answer"
    )
    assert mixed_input == 11
    assert mixed_output is not None and mixed_output > 0
    assert mixed_source == "mixed"

    est_input, est_output, est_source = tokens.resolve_usage(
        "openai", body, model="gpt-4o", response_text="hello there"
    )
    assert est_input and est_input > 0
    assert est_output and est_output > 0
    assert est_source == "estimated"

    assert tokens.resolve_usage("openai", None, model="gpt-4o") == (None, None, "none")


def test_embedding_output_is_zero() -> None:
    inp, out, source = tokens.resolve_usage(
        "openai",
        {"model": "text-embedding-3-small", "input": ["hello"]},
        model="text-embedding-3-small",
        request_kind="embedding",
    )
    assert inp and inp > 0
    assert out == 0
    assert source == "estimated"


def test_request_image_counted_at_fixed_rate_not_base64() -> None:
    image_body = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + "A" * 5000},
                    },
                ],
            }
        ]
    }
    plain_body = {"messages": [{"role": "user", "content": "describe"}]}
    assert tokens.count_request_images(image_body) == 1
    with_image = tokens.estimate_request_tokens(image_body, "gpt-4o")
    without_image = tokens.estimate_request_tokens(plain_body, "gpt-4o")
    assert with_image is not None and without_image is not None
    added = with_image - without_image
    # Roughly IMAGE_TOKEN_ESTIMATE; base64 must not inflate the estimate.
    assert tokens.IMAGE_TOKEN_ESTIMATE - 20 <= added <= tokens.IMAGE_TOKEN_ESTIMATE + 40


def test_analyze_response_text_handles_json_and_sse() -> None:
    usage, text = tokens.analyze_response_text(
        '{"choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":4,"completion_tokens":2}}'
    )
    assert usage == (4, 2)
    assert text == "answer"
    usage2, text2 = tokens.analyze_response_text(
        'data: {"choices":[{"delta":{"content":"A"}}]}\n'
        'data: {"usage":{"prompt_tokens":5,"completion_tokens":1}}\n'
    )
    assert usage2 == (5, 1)
    assert text2 == "A"
