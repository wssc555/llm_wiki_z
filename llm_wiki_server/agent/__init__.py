"""Agent runtime — Python port of ``src-tauri/src/agent/*``.

Layout mirrors the Rust module tree one-to-one:

======================  ==========================  ==========================
Python                  Rust                        Responsibility
======================  ==========================  ==========================
``types``               ``types.rs``                request/response shapes
``events``              ``events.rs``               SSE event payloads
``router``              ``router.rs``               intent hints, never forced
``context``             ``context.rs``              prompt assembly + budgets
``skills``              ``skills.rs``               SKILL.md discovery
``permissions``         ``permissions.rs``          capability allow-list
``cancel``              ``cancel.rs``               per-run cancellation
``session``             ``session.rs``              persisted chat history
``workspace``           ``workspace.rs``            ``agent-workspace`` paths
``provider``            ``provider.rs``             LLM protocol adapters
``tools``               ``tools.rs``                builtin tool executor
``runtime``             ``runtime.rs``              the turn loop
======================  ==========================  ==========================

``AgentRuntime`` and the tool registry are imported lazily: the HTTP layer only
needs them for ``/chat``, and importing them eagerly would drag ``httpx`` and
the document parsers into every ``/health`` probe.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = ["AgentRuntime", "ToolContext", "execute_tool"]

if TYPE_CHECKING:  # pragma: no cover - import-time shape for type checkers
    from .runtime import AgentRuntime
    from .tools import ToolContext, execute_tool


def __getattr__(name: str) -> Any:
    if name == "AgentRuntime":
        from .runtime import AgentRuntime

        return AgentRuntime
    if name in ("ToolContext", "execute_tool"):
        from . import tools

        return getattr(tools, name)
    raise AttributeError(name)
