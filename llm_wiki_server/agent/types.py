"""Agent request/response types — port of ``agent/types.rs``.

Wire contract: camelCase keys, ``snake_case`` enum values. Requests arrive from
two shapes (``{"request": …, "llmConfig": …}`` and bare ``AgentChatRequest``)
and every field except ``message`` has a documented default, so the parser is
deliberately lenient about aliases but never about types.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class AgentMode(StrEnum):
    FAST = "fast"
    STANDARD = "standard"
    DEEP = "deep"
    LOCAL_FIRST = "local_first"


class AgentRetrievalMode(StrEnum):
    # Preserve the established single-pass/planner-driven retrieval behavior.
    STANDARD = "standard"
    # Let the Agent iteratively close evidence gaps under a strict budget and a
    # no-progress guard.
    SMART = "smart"
    # Use only raw source excerpts as answer evidence; explicit user intent,
    # never inferred from wording or language-specific heuristics.
    FAITHFUL = "faithful"


class AgentSkillMode(StrEnum):
    # Enabled skills are a candidate set; the model chooses whether one fits.
    AUTO = "auto"
    # The user explicitly selected these skills for the turn.
    EXPLICIT = "explicit"


@dataclass(slots=True)
class AgentToolOptions:
    wiki: bool = True
    web: bool = False
    anytxt: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> AgentToolOptions:
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise _invalid("tools", data, "an object")
        return cls(
            wiki=_as_bool(_pick(data, "wiki"), True, "tools.wiki"),
            web=_as_bool(_pick(data, "web"), False, "tools.web"),
            anytxt=_as_bool(_pick(data, "anytxt"), False, "tools.anytxt"),
        )


@dataclass(slots=True)
class AgentImage:
    media_type: str
    data_base64: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentImage:
        return cls(
            media_type=str(_pick(data, "mediaType", "media_type") or ""),
            data_base64=str(_pick(data, "dataBase64", "data_base64") or ""),
        )


@dataclass(slots=True)
class AgentConversationMessage:
    role: str
    content: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentConversationMessage:
        return cls(
            role=str(_pick(data, "role") or ""),
            content=str(_pick(data, "content") or ""),
        )


@dataclass(slots=True)
class AgentChatRequest:
    message: str = ""
    session_id: str | None = None
    run_id: str | None = None
    mode: AgentMode = AgentMode.STANDARD
    retrieval_mode: AgentRetrievalMode = AgentRetrievalMode.STANDARD
    tools: AgentToolOptions = field(default_factory=AgentToolOptions)
    top_k: int | None = None
    include_content: bool | None = None
    history: list[AgentConversationMessage] = field(default_factory=list)
    # Callers set this when they intentionally supplied ``history`` (including an
    # explicit empty array). Without the marker the API cannot tell "no history
    # sent" from "explicitly empty history" and may hydrate stale session turns.
    history_explicit: bool = False
    skills: list[str] = field(default_factory=list)
    # Explicit project-relative files selected in the composer. The context
    # loader re-validates containment and applies strict count/char budgets, so
    # this cannot be used as an arbitrary filesystem read channel.
    context_files: list[str] = field(default_factory=list)
    skill_mode: AgentSkillMode = AgentSkillMode.EXPLICIT
    # Security boundary: exact trimmed-string commands from an explicit trusted
    # approval flow — never from model output, persisted chat, or skill text.
    approved_shell_commands: list[str] = field(default_factory=list)
    shell_command: str | None = None
    images: list[AgentImage] = field(default_factory=list)
    stream: bool | None = None
    allow_empty_retrieval: bool = False
    persist_session: bool = True

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentChatRequest:
        raw_history = _pick(data, "history")
        history = [
            AgentConversationMessage.from_dict(item)
            for item in raw_history
            if isinstance(item, Mapping)
        ] if isinstance(raw_history, list) else []
        raw_images = _pick(data, "images")
        images = [
            AgentImage.from_dict(item) for item in raw_images if isinstance(item, Mapping)
        ] if isinstance(raw_images, list) else []
        return cls(
            message=str(_pick(data, "message") or ""),
            session_id=_as_optional_str(_pick(data, "sessionId", "session_id"), "sessionId"),
            run_id=_as_optional_str(_pick(data, "runId", "run_id"), "runId"),
            mode=_as_enum(AgentMode, _pick(data, "mode"), AgentMode.STANDARD, "mode"),
            retrieval_mode=_as_enum(
                AgentRetrievalMode,
                _pick(data, "retrievalMode", "retrieval_mode"),
                AgentRetrievalMode.STANDARD,
                "retrievalMode",
            ),
            tools=AgentToolOptions.from_dict(_pick(data, "tools")),
            top_k=_as_optional_int(_pick(data, "topK", "top_k"), "topK"),
            include_content=_as_optional_bool(
                _pick(data, "includeContent", "include_content"), "includeContent"
            ),
            history=history,
            history_explicit=_as_bool(
                _pick(data, "historyExplicit", "history_explicit"), False, "historyExplicit"
            ),
            skills=_as_str_list(_pick(data, "skills"), "skills"),
            context_files=_as_str_list(_pick(data, "contextFiles", "context_files"), "contextFiles"),
            skill_mode=_as_enum(
                AgentSkillMode,
                _pick(data, "skillMode", "skill_mode"),
                AgentSkillMode.EXPLICIT,
                "skillMode",
            ),
            approved_shell_commands=_as_str_list(
                _pick(data, "approvedShellCommands", "approved_shell_commands"),
                "approvedShellCommands",
            ),
            shell_command=_as_optional_str(
                _pick(data, "shellCommand", "shell_command"), "shellCommand"
            ),
            images=images,
            stream=_as_optional_bool(_pick(data, "stream"), "stream"),
            allow_empty_retrieval=_as_bool(
                _pick(data, "allowEmptyRetrieval", "allow_empty_retrieval"),
                False,
                "allowEmptyRetrieval",
            ),
            persist_session=_as_bool(
                _pick(data, "persistSession", "persist_session"), True, "persistSession"
            ),
        )


def reference(
    title: str,
    path: str,
    kind: str,
    *,
    snippet: str | None = None,
    score: float | None = None,
    knowledge_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an ``AgentReference`` payload, omitting absent optional fields."""
    out: dict[str, Any] = {"title": title, "path": path, "kind": kind}
    if snippet is not None:
        out["snippet"] = snippet
    if score is not None:
        out["score"] = score
    if knowledge_context is not None:
        out["knowledgeContext"] = dict(knowledge_context)
    return out


def tool_event(tool: str, status: str, detail: str | None = None) -> dict[str, Any]:
    """Build an ``AgentToolEvent`` payload."""
    out: dict[str, Any] = {"tool": tool, "status": status}
    if detail is not None:
        out["detail"] = detail
    return out


# ---------------------------------------------------------------------------
# Field coercion helpers
#
# Rust deserialised this struct with serde: a *present* field of the wrong
# type (bad enum variant, string where a bool belongs, a non-string item in a
# string list) failed the whole request with 400 — it never silently fell back
# to the default. ``None`` means "field absent" and keeps the default, which
# is what ``#[serde(default)]`` does for a missing key.
# ---------------------------------------------------------------------------


def _pick(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data:
            return data[key]
    return None


def _invalid(name: str, value: Any, expected: str) -> ValueError:
    return ValueError(f"invalid type for `{name}`: expected {expected}, got {value!r}")


def _as_bool(value: Any, default: bool, name: str = "field") -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise _invalid(name, value, "a boolean")


def _as_optional_bool(value: Any, name: str = "field") -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise _invalid(name, value, "a boolean or null")


def _as_optional_int(value: Any, name: str = "field") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _invalid(name, value, "an integer or null")
    if isinstance(value, int):
        return value
    raise _invalid(name, value, "an integer or null")


def _as_optional_str(value: Any, name: str = "field") -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise _invalid(name, value, "a string or null")


def _as_str_list(value: Any, name: str = "field") -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _invalid(name, value, "an array of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise _invalid(name, item, "a string item")
        out.append(item)
    return out


def _as_enum(enum_type: Any, value: Any, default: Any, name: str = "field") -> Any:
    if value is None:
        return default
    if not isinstance(value, str):
        raise _invalid(name, value, f"one of {sorted(member.value for member in enum_type)}")
    try:
        return enum_type(value)
    except ValueError:
        raise _invalid(name, value, f"one of {sorted(member.value for member in enum_type)}") from None
