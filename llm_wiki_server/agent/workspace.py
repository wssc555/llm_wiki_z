"""Agent workspace helpers — port of ``agent/workspace.rs``.

The directory is deliberately non-hidden: users must be able to find files the
Agent, skills, or shell commands generated without digging through app metadata.
"""

from __future__ import annotations

from pathlib import Path

AGENT_WORKSPACE_DIR = "agent-workspace"


def agent_workspace_path(project_path: str | Path) -> Path:
    return Path(project_path) / AGENT_WORKSPACE_DIR


def agent_workspace_display(project_path: str | Path) -> str:
    """Absolute workspace path with forward slashes, as the prompt shows it."""
    return str(agent_workspace_path(project_path)).replace("\\", "/")
