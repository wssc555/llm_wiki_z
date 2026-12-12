"""Query intent router — port of ``agent/router.rs``.

The router is intentionally conservative: it may label obvious user hints for
the final prompt, but it must not infer retrieval from message shape such as
length or a question mark. Tool execution is decided by the model planner so
capability/meta questions can be answered from runtime context without an
unnecessary wiki search. Hence ``should_search_wiki`` is always false.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .types import AgentMode, AgentToolOptions


class QueryIntent(StrEnum):
    NEEDS_INTERNAL_SEARCH = "needs_internal_search"
    NEEDS_EXTERNAL_SEARCH = "needs_external_search"
    NEEDS_RAW_SOURCE_SEARCH = "needs_raw_source_search"
    NEEDS_GRAPH = "needs_graph"
    NEEDS_WRITE = "needs_write"
    SIMPLE_CONVERSATIONAL = "simple_conversational"
    AMBIGUOUS = "ambiguous"


@dataclass(slots=True)
class RouterDecision:
    intent: QueryIntent
    should_search_wiki: bool
    should_hint_web: bool
    should_hint_anytxt: bool
    should_include_sources: bool
    rationale: str


_EXPLICIT_WEB = (
    "web search",
    "search the web",
    "internet",
    "online",
    "latest",
    "today",
    "新闻",
    "联网",
    "网上",
    "最新",
)
_EXPLICIT_RAW = ("raw source", "source file", "原始资料", "原始文件", "源文件")
_EXPLICIT_GRAPH = ("graph", "relationship", "知识图谱", "关系图")
_EXPLICIT_WRITE = ("write to wiki", "create page", "写入", "创建页面")
_CONVERSATIONAL = ("hi", "hello", "thanks", "谢谢", "你好", "好的", "ok")

_RATIONALE = {
    QueryIntent.NEEDS_EXTERNAL_SEARCH: "User appears to request current/external information.",
    QueryIntent.SIMPLE_CONVERSATIONAL: "Short conversational turn; avoid unnecessary retrieval.",
    QueryIntent.NEEDS_RAW_SOURCE_SEARCH: "User explicitly referenced raw/source material.",
    QueryIntent.NEEDS_GRAPH: "User asks about graph/relationships.",
    QueryIntent.NEEDS_WRITE: "User asks to create or update wiki content.",
    QueryIntent.NEEDS_INTERNAL_SEARCH: "User question likely benefits from project retrieval.",
    QueryIntent.AMBIGUOUS: (
        "Ambiguous request; let the tool planner decide whether retrieval is useful."
    ),
}


def _contains_any(value: str, needles: tuple[str, ...]) -> bool:
    return any(needle in value for needle in needles)


def route_query(message: str, mode: AgentMode, tools: AgentToolOptions) -> RouterDecision:
    lower = message.lower()
    trimmed = message.strip()

    if _contains_any(lower, _EXPLICIT_WRITE):
        intent = QueryIntent.NEEDS_WRITE
    elif _contains_any(lower, _EXPLICIT_GRAPH):
        intent = QueryIntent.NEEDS_GRAPH
    elif _contains_any(lower, _EXPLICIT_RAW):
        intent = QueryIntent.NEEDS_RAW_SOURCE_SEARCH
    elif _contains_any(lower, _EXPLICIT_WEB):
        intent = QueryIntent.NEEDS_EXTERNAL_SEARCH
    elif len(trimmed) < 32 and _contains_any(lower, _CONVERSATIONAL):
        intent = QueryIntent.SIMPLE_CONVERSATIONAL
    else:
        intent = QueryIntent.AMBIGUOUS

    explicit_raw = _contains_any(lower, _EXPLICIT_RAW)
    return RouterDecision(
        intent=intent,
        should_search_wiki=False,
        should_hint_web=tools.web,
        should_hint_anytxt=tools.anytxt,
        should_include_sources=explicit_raw or mode is AgentMode.DEEP,
        rationale=_RATIONALE[intent],
    )
