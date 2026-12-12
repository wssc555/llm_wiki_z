"""Agent stream events — port of ``agent/events.rs``.

Events are plain dicts with a ``type`` tag because they are serialized straight
into SSE frames and into the aggregate response; keeping the tag next to the
payload is what makes ``redact_for_external_api`` a one-key removal.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

EVENT_AGENT_START = "agentStart"
EVENT_TURN_START = "turnStart"
EVENT_TOOL_START = "toolStart"
EVENT_TOOL_END = "toolEnd"
EVENT_REFERENCE_ADDED = "referenceAdded"
EVENT_FILE_CHANGED = "fileChanged"
EVENT_MESSAGE_DELTA = "messageDelta"
EVENT_ERROR = "error"
EVENT_USER_INPUT_REQUIRED = "userInputRequired"
EVENT_DONE = "done"


def agent_start(session_id: str) -> dict[str, Any]:
    return {"type": EVENT_AGENT_START, "sessionId": session_id}


def turn_start(mode: str) -> dict[str, Any]:
    return {"type": EVENT_TURN_START, "mode": mode}


def tool_start(tool: str, input_detail: str | None) -> dict[str, Any]:
    return {"type": EVENT_TOOL_START, "tool": tool, "input": input_detail}


def tool_end(tool: str, output: str | None) -> dict[str, Any]:
    return {"type": EVENT_TOOL_END, "tool": tool, "output": output}


def reference_added(reference: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": EVENT_REFERENCE_ADDED, "reference": dict(reference)}


def file_changed(
    path: str,
    tool: str,
    existed_before: bool,
    previous_content: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": EVENT_FILE_CHANGED,
        "path": path,
        "tool": tool,
        "existedBefore": existed_before,
    }
    if previous_content is not None:
        event["previousContent"] = previous_content
    return event


def message_delta(text: str) -> dict[str, Any]:
    return {"type": EVENT_MESSAGE_DELTA, "text": text}


def error(message: str) -> dict[str, Any]:
    return {"type": EVENT_ERROR, "message": message}


def user_input_required(request: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": EVENT_USER_INPUT_REQUIRED, "request": dict(request)}


def done(session_id: str) -> dict[str, Any]:
    return {"type": EVENT_DONE, "sessionId": session_id}


def redact_for_external_api(event: dict[str, Any]) -> dict[str, Any]:
    """Drop desktop-process-only data before an event crosses the HTTP API.

    Rollback snapshots are needed by the trusted UI for immediate Undo but are
    not part of the public Agent event contract.
    """
    if event.get("type") == EVENT_FILE_CHANGED:
        event.pop("previousContent", None)
    return event
