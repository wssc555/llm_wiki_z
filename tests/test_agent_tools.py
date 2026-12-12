"""Behavior tests for the ported tool executor (no network providers).

Covers the security-relevant tools: the wiki write is create-only and verified,
workspace writes stay inside ``agent-workspace``, ``shell.exec`` reports changed
files, and retrieval returns camelCase references the Agent runtime can consume.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from llm_wiki_server.agent import tools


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
