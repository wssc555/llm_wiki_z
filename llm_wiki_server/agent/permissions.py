"""Capability policy — port of ``agent/permissions.rs``.

``Process`` stays inert unless ``AgentChatRequest.approved_shell_commands``
carries a separately approved exact command; nothing here may populate that
list from model output or persisted conversation data.
"""

from __future__ import annotations

from enum import StrEnum


class AgentCapability(StrEnum):
    READ_PROJECT = "read_project"
    READ_SOURCE = "read_source"
    SEARCH_WIKI = "search_wiki"
    SEARCH_WEB = "search_web"
    SEARCH_ANYTXT = "search_anytxt"
    WRITE_WIKI = "write_wiki"
    RUN_DEEP_RESEARCH = "run_deep_research"
    NETWORK = "network"
    PROCESS = "process"


class PermissionPolicy:
    """Ordered allow-list; ``require`` raises ``PermissionError`` on denial."""

    def __init__(self, allowed: list[AgentCapability]) -> None:
        self.allowed = allowed

    @classmethod
    def api_default(cls) -> PermissionPolicy:
        return cls(
            [
                AgentCapability.READ_PROJECT,
                AgentCapability.READ_SOURCE,
                AgentCapability.SEARCH_WIKI,
                AgentCapability.SEARCH_WEB,
                AgentCapability.SEARCH_ANYTXT,
                AgentCapability.WRITE_WIKI,
                AgentCapability.NETWORK,
                AgentCapability.PROCESS,
            ]
        )

    def allows(self, capability: AgentCapability) -> bool:
        return capability in self.allowed

    def require(self, capability: AgentCapability) -> None:
        if not self.allows(capability):
            # Rust formats the enum's Debug name ("SearchWiki"), not the wire
            # value; callers and tests compare that spelling.
            debug_name = "".join(part.title() for part in capability.value.split("_"))
            raise PermissionError(f"Agent capability '{debug_name}' is not allowed")
