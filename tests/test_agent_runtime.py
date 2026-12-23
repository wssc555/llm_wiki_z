"""Turn-loop tests with a stubbed LLM client.

The runtime is the one module that cannot be exercised without a provider, so
these tests replace ``LlmClient`` with a scripted client and assert the parts
that are pure protocol: the JSON action envelope, tool observation handoff,
event ordering, cancellation, and the iteration-limit answer.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from llm_wiki_server.agent import runtime as runtime_module
from llm_wiki_server.agent import tools
from llm_wiki_server.agent.cancel import AgentCancellationRegistry, AgentTurnCancelled
from llm_wiki_server.agent.provider import (
    EMPTY_CONTENT_MESSAGE,
    LlmConfig,
    ProviderError,
    ProviderErrorKind,
)
from llm_wiki_server.agent.runtime import AgentRuntime
from llm_wiki_server.agent.types import AgentChatRequest, AgentMode, AgentToolOptions


class ScriptedClient:
    """Minimal ``LlmClient`` stand-in: pops one canned reply per call."""

    def __init__(self, config: LlmConfig, replies: Sequence[str]) -> None:
        self.config = config
        self._replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def __aenter__(self) -> ScriptedClient:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def aclose(self) -> None:
        return None

    def structured_task_config(self, max_tokens: int) -> ScriptedClient:
        return self

    def provider_name(self) -> str:
        return self.config.provider

    def model_name(self) -> str:
        return self.config.model

    def _next(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if not self._replies:
            raise AssertionError("scripted client ran out of replies")
        return self._replies.pop(0)

    async def generate_text(
        self,
        system: str,
        user: str,
        images: Sequence[Any] = (),
        *,
        cancel: Any = None,
    ) -> str:
        return self._next(system, user)

    async def generate_text_stream(
        self,
        system: str,
        user: str,
        images: Sequence[Any] = (),
        *,
        on_delta: Any = None,
        cancel: Any = None,
    ) -> str:
        text = self._next(system, user)
        if on_delta is not None:
            on_delta(text)
        return text


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "wiki" / "concepts").mkdir(parents=True)
    (root / "wiki" / "concepts" / "agent-runtime.md").write_text(
        "# Agent Runtime\n\nRust backend agent substrate with tool calls.\n",
        encoding="utf-8",
    )
    (root / "overview.md").write_text("Project overview text.", encoding="utf-8")
    return root


def ollama_config() -> LlmConfig:
    return LlmConfig(provider="ollama", model="fake-model", ollama_url="http://127.0.0.1:9")


def install_client(monkeypatch: pytest.MonkeyPatch, replies: Sequence[str]) -> list[ScriptedClient]:
    created: list[ScriptedClient] = []

    def factory(config: LlmConfig) -> ScriptedClient:
        client = ScriptedClient(config, replies)
        created.append(client)
        return client

    monkeypatch.setattr(runtime_module, "LlmClient", factory)
    return created


def request(
    message: str = "agent runtime", mode: AgentMode = AgentMode.STANDARD
) -> AgentChatRequest:
    return AgentChatRequest(
        message=message,
        session_id="loop-session",
        mode=mode,
        tools=AgentToolOptions(wiki=True, web=False, anytxt=False),
    )


async def test_agent_loop_final_action_returns_answer(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    install_client(monkeypatch, ['{"action":"final","answer":"answered by the loop"}'])
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)

    response = await runtime.run_once(request())

    assert response["ok"] is True
    assert response["message"] == "answered by the loop"
    assert response["sessionId"] == "loop-session"
    # Rust only streams ``messageDelta`` when a sink exists (see the sink test
    # below), so a non-streamed turn ends with ``done`` right after ``turnStart``.
    assert [event["type"] for event in response["events"]] == [
        "agentStart",
        "turnStart",
        "done",
    ]
    assert any(event["tool"] == "llm.generate" for event in response["toolEvents"])
    assert response["usage"]["completionChars"] == len("answered by the loop")


async def test_agent_loop_executes_tool_then_answers(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    clients = install_client(
        monkeypatch,
        [
            '{"action":"tool","tool":"wiki.search","query":"agent runtime"}',
            '{"action":"final","answer":"The substrate dispatches tool calls."}',
        ],
    )
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)

    response = await runtime.run_once(request())

    assert response["message"] == "The substrate dispatches tool calls."
    assert any(
        reference["path"] == "wiki/concepts/agent-runtime.md"
        for reference in response["references"]
    )
    statuses = [
        (event["tool"], event["status"])
        for event in response["toolEvents"]
        if event["tool"] == "wiki.search"
    ]
    assert ("wiki.search", "started") in statuses
    assert ("wiki.search", "completed") in statuses
    # The observation is fed back into the second model turn.
    assert len(clients) == 1
    second_prompt = clients[0].calls[1][1]
    assert "Tool observations so far:" in second_prompt
    assert "wiki.search" in second_prompt


async def test_agent_loop_repairs_plain_text_with_one_retry(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    # Smaller models ignore the JSON envelope. Rust rejects the reply with an
    # ``invalid_tool_json`` observation and continues instead of ending the turn;
    # one corrective turn is allowed to recover.
    install_client(
        monkeypatch,
        ["just answer in prose", '{"action":"final","answer":"recovered"}'],
    )
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)

    response = await runtime.run_once(request())

    assert response["message"] == "recovered"
    rejected = [
        event for event in response["toolEvents"] if event["tool"] == "agent.action"
    ]
    assert rejected and rejected[0]["status"] == "failed"


async def test_cancellation_before_turn_raises() -> None:
    registry = AgentCancellationRegistry()
    token = registry.start("p1", "s1", "r1")
    registry.cancel("p1", "s1", "r1")
    runtime = AgentRuntime("p1", "/tmp/does-not-matter", None, None, None, None)

    with pytest.raises(AgentTurnCancelled):
        await runtime.run_once(request(), token)


async def test_message_is_required() -> None:
    runtime = AgentRuntime("p1", "/tmp/does-not-matter", None, None, None, None)
    with pytest.raises(ValueError, match="message is required"):
        await runtime.run_once(AgentChatRequest(message="   "))


async def test_events_are_streamed_to_the_sink(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    install_client(monkeypatch, ['{"action":"final","answer":"streamed"}'])
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)
    seen: list[dict[str, Any]] = []

    response = await runtime.run_once(request(), None, seen.append)

    assert [event["type"] for event in seen] == [event["type"] for event in response["events"]]
    assert seen[-1]["type"] == "done"


async def test_iteration_limit_reports_generated_files(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    replies = [
        '{"action":"tool","tool":"workspace.write_file","path":"deck/index.html","content":"<html>"}'
    ] + ['{"action":"tool","tool":"workspace.write_file","path":"deck/index.html","content":"x"}'] * 40
    install_client(monkeypatch, replies)
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)

    response = await runtime.run_once(request())

    assert "Generated files:" in response["message"]
    assert "agent-workspace/deck/index.html" in response["message"]


async def test_tool_failure_becomes_observation_and_loop_continues(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    clients = install_client(
        monkeypatch,
        [
            '{"action":"tool","tool":"wiki.read_page","path":"wiki/missing-page.md"}',
            '{"action":"final","answer":"recovered after tool failure"}',
        ],
    )
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)

    response = await runtime.run_once(request())

    assert response["message"] == "recovered after tool failure"
    failed = [
        event
        for event in response["toolEvents"]
        if event["tool"] == "wiki.read_page" and event["status"] == "failed"
    ]
    assert failed
    assert "Failed to read page metadata" in failed[0]["detail"]
    assert any(
        event["type"] == "toolEnd"
        and event["tool"] == "wiki.read_page"
        and str(event.get("output", "")).startswith("failed:")
        for event in response["events"]
    )
    assert len(clients[0].calls) == 2
    second_prompt = clients[0].calls[1][1]
    assert "Tool observations so far:" in second_prompt
    assert "wiki.read_page" in second_prompt
    assert "failed:" in second_prompt


async def test_tool_failure_terminates_at_configured_iteration_budget(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    failing_action = (
        '{"action":"tool","tool":"workspace.write_file",'
        '"path":"../escape.md","content":"x"}'
    )
    clients = install_client(monkeypatch, [failing_action, failing_action, failing_action, failing_action])
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)

    response = await runtime.run_once(request(mode=AgentMode.FAST))

    assert "tool-iteration limit after 4 step(s)" in response["message"]
    assert "4 tool observation(s)" in response["message"]
    failed = [
        event
        for event in response["toolEvents"]
        if event["tool"] == "workspace.write_file" and event["status"] == "failed"
    ]
    assert len(failed) == 4
    assert len(clients[0].calls) == 4
    assert not (project / "escape.md").exists()


async def test_cancel_during_tool_execution_ends_without_later_tools(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    clients = install_client(
        monkeypatch,
        ['{"action":"tool","tool":"wiki.search","query":"agent runtime"}'],
    )
    started = asyncio.Event()
    aborted = asyncio.Event()

    async def slow_tool(name: str, tool_input: dict[str, Any], context: Any) -> Any:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            aborted.set()

    monkeypatch.setattr(tools, "execute_tool", slow_tool)
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)
    registry = AgentCancellationRegistry()
    token = registry.start("p1", "loop-session", "r1")
    events: list[dict[str, Any]] = []

    task = asyncio.create_task(runtime.run_once(request(), token, events.append))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert registry.cancel("p1", "loop-session", "r1") is True
        with pytest.raises(AgentTurnCancelled):
            await asyncio.wait_for(task, timeout=2)
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

    assert aborted.is_set()
    assert len(clients[0].calls) == 1
    assert not any(
        event["type"] in {"toolEnd", "done", "referenceAdded"} for event in events
    )
    assert [event["type"] for event in events].count("toolStart") == 1


class FailingClient(ScriptedClient):
    """Raises a canned transport error instead of returning a reply."""

    def __init__(self, config: LlmConfig, error: ProviderError) -> None:
        super().__init__(config, [])
        self._error = error

    def _next(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        raise self._error


@pytest.mark.parametrize(
    "message",
    [
        EMPTY_CONTENT_MESSAGE,
        "Invalid LLM JSON: expected a JSON object",
    ],
)
async def test_provider_error_emits_error_event_and_surfaces(
    monkeypatch: pytest.MonkeyPatch,
    project: Path,
    message: str,
) -> None:
    created: list[FailingClient] = []

    def factory(config: LlmConfig) -> FailingClient:
        client = FailingClient(
            config, ProviderError(message, kind=ProviderErrorKind.PROVIDER)
        )
        created.append(client)
        return client

    monkeypatch.setattr(runtime_module, "LlmClient", factory)
    runtime = AgentRuntime("p1", str(project), None, ollama_config(), None, None)
    events: list[dict[str, Any]] = []

    with pytest.raises(ProviderError, match=message):
        await runtime.run_once(request(), None, events.append)

    errors = [event for event in events if event["type"] == "error"]
    assert errors and errors[-1]["message"] == message
    assert not any(event["type"] == "done" for event in events)
    assert len(created) == 1
    assert len(created[0].calls) == 1
