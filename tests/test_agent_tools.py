"""Behavior tests for the ported tool executor (no network providers).

Covers the security-relevant tools: the wiki write is create-only and verified,
workspace writes stay inside ``agent-workspace``, ``shell.exec`` reports changed
files, and retrieval returns camelCase references the Agent runtime can consume.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from llm_wiki_server.agent import runtime as runtime_module
from llm_wiki_server.agent import tools
from llm_wiki_server.agent.skills import AgentSkill


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "wiki" / "concepts").mkdir(parents=True)
    (root / "wiki" / "concepts" / "agent-runtime.md").write_text(
        "---\ntitle: Agent Runtime\ntags: [backend]\n---\n"
        "# Agent Runtime\n\nRust backend agent substrate with tool calls.\n"
        "See [[Tool Registry]] for the executor.\n",
        encoding="utf-8",
    )
    (root / "wiki" / "concepts" / "tool-registry.md").write_text(
        "# Tool Registry\n\nThe registry dispatches every Agent tool.\n",
        encoding="utf-8",
    )
    (root / "raw" / "sources").mkdir(parents=True)
    (root / "raw" / "sources" / "notes.md").write_text(
        "# Notes\n\nThe agent runtime dispatches tool calls in order.\n", encoding="utf-8"
    )
    return root


@pytest.fixture
def context(project: Path) -> tools.ToolContext:
    return tools.ToolContext(project_path=str(project))


def _write_script(project: Path, name: str, code: str) -> str:
    workspace = project / "agent-workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / name).write_text(code, encoding="utf-8")
    return f"python {name}"


def _mock_http(monkeypatch: pytest.MonkeyPatch, handler: object) -> None:
    def factory(timeout_secs: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(tools, "_http_client", factory)


async def test_wiki_write_is_create_only_and_verified(
    context: tools.ToolContext, project: Path
) -> None:
    created = await tools.execute_tool(
        "wiki.write_page",
        {"path": "wiki/queries/new-page.md", "content": "# New Page\n\nbody\n"},
        context,
    )
    assert created["path"] == "wiki/queries/new-page.md"
    assert created["kind"] == "wiki"
    assert created["title"] == "New Page"
    assert created["existedBefore"] is False
    assert (project / "wiki" / "queries" / "new-page.md").read_text(encoding="utf-8").startswith(
        "# New Page"
    )

    with pytest.raises(tools.ToolError, match="allowOverwrite"):
        await tools.execute_tool(
            "wiki.write_page",
            {"path": "wiki/queries/new-page.md", "content": "# Overwrite\n"},
            context,
        )

    overwritten = await tools.execute_tool(
        "wiki.write_page",
        {
            "path": "wiki/queries/new-page.md",
            "content": "# Overwrite\n",
            "allowOverwrite": True,
        },
        context,
    )
    assert overwritten["existedBefore"] is True
    assert overwritten.get("previousContent", "").startswith("# New Page")


async def test_wiki_write_rejects_paths_outside_wiki(context: tools.ToolContext) -> None:
    for path in ("notes.md", "/etc/passwd.md", "wiki/.hidden/x.md", "wiki/../../x.md"):
        with pytest.raises(tools.ToolError):
            await tools.execute_tool(
                "wiki.write_page", {"path": path, "content": "# x\n"}, context
            )


async def test_wiki_write_rejects_windows_and_traversal_path_shapes(
    context: tools.ToolContext, project: Path
) -> None:
    invalid_paths = (
        "wiki/con.md",
        "wiki/CON/page.md",
        "wiki/invalid:name.md",
        "wiki/invalid<name>.md",
        "wiki/trailing /page.md",
        "wiki/page.txt",
        "wiki/sub/../../escape.md",
        "wiki\\..\\escape.md",
        "\\wiki\\absolute.md",
    )
    for path in invalid_paths:
        with pytest.raises(tools.ToolError):
            await tools.execute_tool(
                "wiki.write_page", {"path": path, "content": "# x\n"}, context
            )
    assert not (project / "escape.md").exists()


async def test_skill_read_file_resolves_inside_skill_and_rejects_escapes(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "demo-skill"
    references = skill_dir / "references"
    references.mkdir(parents=True)
    (references / "types.md").write_text("# Types\n\nReference text.\n", encoding="utf-8")
    outside = tmp_path / "secret.md"
    outside.write_text("do not read", encoding="utf-8")
    skill = AgentSkill(
        name="demo-skill",
        description="Demo skill",
        instructions="Use references.",
        base_dir=str(skill_dir),
        location=str(skill_dir / "SKILL.md"),
    )

    loaded = runtime_module._read_active_skill_file(
        [skill], {"skill": "demo-skill", "path": "references/types.md"}
    )
    assert loaded == {
        "skill": "demo-skill",
        "path": "references/types.md",
        "content": "# Types\n\nReference text.\n",
    }

    for path in (
        "../secret.md",
        "references/../../secret.md",
        str(outside),
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "references",
    ):
        with pytest.raises(ValueError):
            runtime_module._read_active_skill_file([skill], {"path": path})

    with pytest.raises(ValueError, match="prefix does not match"):
        runtime_module._read_active_skill_file(
            [skill], {"skill": "demo-skill", "path": "other-skill/references/x.md"}
        )
    with pytest.raises(ValueError, match="requires an active skill"):
        runtime_module._read_active_skill_file([], {"path": "references/types.md"})
    assert outside.read_text(encoding="utf-8") == "do not read"


async def test_workspace_write_and_append_stay_in_workspace(
    context: tools.ToolContext, project: Path
) -> None:
    written = await tools.execute_tool(
        "workspace.write_file", {"path": "deck/index.html", "content": "<html>"}, context
    )
    assert written["path"] == "agent-workspace/deck/index.html"
    assert written["bytes"] == len("<html>")

    appended = await tools.execute_tool(
        "workspace.append_file", {"path": "deck/index.html", "content": "</html>"}, context
    )
    assert appended["bytes"] == len("<html></html>")
    assert (project / "agent-workspace" / "deck" / "index.html").read_text() == "<html></html>"

    with pytest.raises(tools.ToolError):
        await tools.execute_tool(
            "workspace.write_file", {"path": "../escape.md", "content": "x"}, context
        )


async def test_wiki_search_returns_camelcase_references(context: tools.ToolContext) -> None:
    result = await tools.execute_tool(
        "wiki.search", {"query": "agent runtime", "topK": 5, "includeContent": True}, context
    )
    assert result["mode"]
    assert result["references"]
    reference = result["references"][0]
    assert set(reference) <= {
        "title",
        "path",
        "kind",
        "snippet",
        "score",
        "knowledgeContext",
    }
    assert reference["path"].startswith("wiki/")
    assert result["tokenHits"] >= 1


async def test_wiki_read_page_attaches_knowledge_context(
    context: tools.ToolContext,
) -> None:
    page = await tools.execute_tool(
        "wiki.read_page", {"path": "wiki/concepts/agent-runtime.md"}, context
    )
    assert "Rust backend agent substrate" in page["content"]
    knowledge = page["knowledgeContext"]
    assert isinstance(knowledge, dict)
    assert knowledge["linkCount"] >= 1


async def test_graph_search_finds_related_pages(context: tools.ToolContext) -> None:
    result = await tools.execute_tool(
        "graph.search", {"query": "Agent Runtime", "topK": 3}, context
    )
    assert isinstance(result, list)
    assert result
    assert result[0]["kind"] in {"graph", "wiki"}


async def test_source_search_reads_raw_sources(context: tools.ToolContext) -> None:
    result = await tools.execute_tool("source.search", {"query": "dispatches", "topK": 3}, context)
    assert isinstance(result, list)
    assert result
    assert result[0]["path"].startswith("raw/sources/")


async def test_shell_exec_reports_generated_files(
    context: tools.ToolContext, project: Path
) -> None:
    output = await tools.execute_tool(
        "shell.exec", {"command": "printf hello > out.txt"}, context
    )
    assert output["exitCode"] == 0
    assert output["timedOut"] is False
    assert "agent-workspace/out.txt" in [item["path"] for item in output["generatedFiles"]]
    assert (project / "agent-workspace" / "out.txt").read_text() == "hello"


async def test_shell_exec_rejects_empty_command(context: tools.ToolContext) -> None:
    with pytest.raises(tools.ToolError, match="empty"):
        await tools.execute_tool("shell.exec", {"command": "   "}, context)


async def test_shell_exec_timeout_kills_process(
    context: tools.ToolContext, project: Path
) -> None:
    command = _write_script(project, "sleep.py", "import time\ntime.sleep(15)\n")
    started = time.monotonic()
    output = await tools.execute_tool(
        "shell.exec",
        {"command": command, "timeoutSeconds": 1},
        context,
    )
    elapsed = time.monotonic() - started

    assert output["timedOut"] is True
    assert output["exitCode"] is None
    assert "timed out after 1s" in output["stderr"]
    assert elapsed < 10


async def test_shell_exec_truncates_large_output(
    context: tools.ToolContext, project: Path
) -> None:
    command = _write_script(project, "emit.py", "print('x' * 25000)\n")
    output = await tools.execute_tool("shell.exec", {"command": command}, context)

    assert output["exitCode"] == 0
    assert output["timedOut"] is False
    assert output["stdout"].startswith("xxx")
    assert output["stdout"].endswith("...")
    assert len(output["stdout"]) == tools.MAX_SHELL_OUTPUT_CHARS + 3


async def test_shell_exec_excludes_unchanged_generated_files(
    context: tools.ToolContext, project: Path
) -> None:
    workspace = project / "agent-workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "existing.txt").write_text("keep", encoding="utf-8")

    output = await tools.execute_tool(
        "shell.exec",
        {"command": "echo new > new.txt"},
        context,
    )

    assert [item["path"] for item in output["generatedFiles"]] == ["agent-workspace/new.txt"]
    assert output["generatedFiles"][0]["existedBefore"] is False
    assert (workspace / "existing.txt").read_text(encoding="utf-8") == "keep"


def test_changed_workspace_files_filters_unchanged_and_caps_limit(tmp_path: Path) -> None:
    workspace = tmp_path / "agent-workspace"
    workspace.mkdir()
    (workspace / "unchanged.txt").write_text("same", encoding="utf-8")
    (workspace / "changed.txt").write_text("old", encoding="utf-8")
    before = tools._snapshot_workspace_files(workspace)
    (workspace / "changed.txt").write_text("new", encoding="utf-8")
    for index in range(tools.MAX_SHELL_GENERATED_FILES + 5):
        (workspace / f"new-{index:02d}.txt").write_text(str(index), encoding="utf-8")

    changed = tools._changed_workspace_files(workspace, before)

    assert len(changed) == tools.MAX_SHELL_GENERATED_FILES
    paths = [item["path"] for item in changed]
    assert "agent-workspace/unchanged.txt" not in paths
    assert "agent-workspace/changed.txt" in paths
    changed_item = next(item for item in changed if item["path"] == "agent-workspace/changed.txt")
    assert changed_item["existedBefore"] is True


async def test_web_search_success_and_failures_are_readable(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    config = tools.WebSearchConfig(provider="searxng", sear_xng_url="http://searx.local")
    ctx = tools.ToolContext(project_path=str(project), web_search_config=config)

    def success_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Result",
                        "url": "https://example.com",
                        "content": "Snippet",
                    }
                ]
            },
        )

    _mock_http(monkeypatch, success_handler)
    references = await tools.execute_tool(
        "web.search", {"query": "agent", "topK": 3}, ctx
    )
    assert references == [
        {
            "title": "Result",
            "path": "https://example.com",
            "kind": "web",
            "snippet": "Snippet",
        }
    ]

    def network_failure(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    _mock_http(monkeypatch, network_failure)
    with pytest.raises(tools.ToolError, match="Network error reaching SearXNG"):
        await tools.execute_tool("web.search", {"query": "agent"}, ctx)

    _mock_http(monkeypatch, lambda request: httpx.Response(503, text="down"))
    with pytest.raises(tools.ToolError, match="SearXNG search failed"):
        await tools.execute_tool("web.search", {"query": "agent"}, ctx)

    _mock_http(monkeypatch, lambda request: httpx.Response(200, text="not json"))
    with pytest.raises(tools.ToolError, match="SearXNG returned invalid JSON"):
        await tools.execute_tool("web.search", {"query": "agent"}, ctx)

    with pytest.raises(tools.ToolError, match="no search provider is configured"):
        await tools.execute_tool(
            "web.search",
            {"query": "agent"},
            tools.ToolContext(project_path=str(project)),
        )
    with pytest.raises(tools.ToolError, match="not configured"):
        await tools.execute_tool(
            "web.search",
            {"query": "agent"},
            tools.ToolContext(
                project_path=str(project),
                web_search_config=tools.WebSearchConfig(provider="none"),
            ),
        )


async def test_anytxt_search_fragment_failure_falls_back_to_snippet(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        methods.append(payload["method"])
        if payload["method"].endswith("GetResult"):
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "items": [
                            {
                                "fid": "f1",
                                "path": "/docs/a.txt",
                                "title": "A",
                                "snippet": "fallback snippet",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(500, text="fragment unavailable")

    _mock_http(monkeypatch, handler)
    ctx = tools.ToolContext(
        project_path=str(project),
        anytxt_config=tools.AnyTxtConfig(
            enabled=True, endpoint="http://127.0.0.1:9920", limit=5
        ),
    )

    references = await tools.execute_tool(
        "anytxt.search", {"query": "hello", "topK": 3}, ctx
    )

    assert methods == [
        "ATRpcServer.Searcher.V1.GetResult",
        "ATRpcServer.Searcher.V1.GetFragment",
    ]
    assert len(references) == 1
    assert references[0]["title"] == "A"
    assert references[0]["kind"] == "anytxt"
    assert references[0]["path"].endswith("/docs/a.txt")
    assert references[0]["snippet"] == "fallback snippet"


async def test_anytxt_search_failures_are_readable(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    ctx = tools.ToolContext(
        project_path=str(project),
        anytxt_config=tools.AnyTxtConfig(
            enabled=True, endpoint="http://127.0.0.1:9920"
        ),
    )

    def network_failure(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _mock_http(monkeypatch, network_failure)
    with pytest.raises(tools.ToolError, match="AnyTXT search failed"):
        await tools.execute_tool("anytxt.search", {"query": "hello"}, ctx)

    _mock_http(monkeypatch, lambda request: httpx.Response(502, text="bad gateway"))
    with pytest.raises(tools.ToolError, match="AnyTXT HTTP 502"):
        await tools.execute_tool("anytxt.search", {"query": "hello"}, ctx)

    _mock_http(monkeypatch, lambda request: httpx.Response(200, text="not json"))
    with pytest.raises(tools.ToolError, match="AnyTXT returned invalid JSON"):
        await tools.execute_tool("anytxt.search", {"query": "hello"}, ctx)


async def test_anytxt_search_disabled_skips_network(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError("disabled AnyTXT must not make network calls")

    _mock_http(monkeypatch, fail_if_called)
    ctx = tools.ToolContext(
        project_path=str(project),
        anytxt_config=tools.AnyTxtConfig(enabled=False, endpoint="http://127.0.0.1:9920"),
    )
    assert await tools.execute_tool("anytxt.search", {"query": "hello"}, ctx) == []


async def test_unknown_tool_is_reported(context: tools.ToolContext) -> None:
    with pytest.raises(tools.ToolError, match="Unknown Agent tool"):
        await tools.execute_tool("nope", {}, context)


def test_tool_specs_cover_loop_tools() -> None:
    names = {spec["name"] for spec in tools.builtin_tool_specs()}
    assert {
        "wiki.search",
        "wiki.read_page",
        "wiki.write_page",
        "source.search",
        "graph.search",
        "web.search",
        "anytxt.search",
        "workspace.write_file",
        "workspace.append_file",
        "skill.read_file",
        "shell.exec",
    } <= names
