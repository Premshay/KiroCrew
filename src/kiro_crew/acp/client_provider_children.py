"""Provider-native child identity, activity and tool attribution."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from kiro_crew.acp.types import (
    EVENT_SUBAGENT_ACTIVITY,
    AcpEvent,
    JsonRpcMessage,
    ProviderChildActivity,
)

if TYPE_CHECKING:
    from kiro_crew.acp.client import AcpClient

logger = logging.getLogger("kiro_crew.acp.client")


def _provider_child_id(value: object) -> str:
    """Accept only a bounded opaque provider identity for in-process joins."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if 0 < len(value) <= 512 else ""


def _extract_provider_child_activity(
    self: AcpClient, msg: JsonRpcMessage
) -> ProviderChildActivity | None:
    """Recognize Codex child metadata without tool-prose parsing.

    Claude's children are announced as sessions (``client_native_children``)."""
    params = msg.params or {}
    update = params.get("update", {})
    if not isinstance(update, dict):
        return None
    meta = update.get("_meta")
    if not isinstance(meta, dict):
        return None

    codex = meta.get("codex")
    subagent = codex.get("subagent") if isinstance(codex, dict) else None
    if isinstance(subagent, dict):
        thread_id = self._provider_child_id(subagent.get("threadId"))
        activity = subagent.get("activity")
        if thread_id and activity in {"started", "interacted", "interrupted"}:
            return ProviderChildActivity(
                provider="codex",
                child_id=thread_id,
                phase="started" if activity == "started" else "activity",
            )
    return None


def _scrub_provider_child_tool_event(
    event: AcpEvent | None, child: ProviderChildActivity | None
) -> AcpEvent | None:
    """Keep adapter-only Codex thread metadata out of ordinary tool surfaces."""
    if event is None or child is None:
        return event
    event.title = "Subagent activity"
    event.tool_input = ""
    event.tool_input_redacted = False
    event.raw_tool_params = None
    event.tool_purpose = ""
    return event


def _provider_child_event(msg: JsonRpcMessage, child: ProviderChildActivity) -> AcpEvent:
    update = (msg.params or {}).get("update", {})
    tool_call_id = update.get("toolCallId") if isinstance(update, dict) else ""
    return AcpEvent(
        kind=EVENT_SUBAGENT_ACTIVITY,
        tool_call_id=tool_call_id if isinstance(tool_call_id, str) else "",
        sub_session_id=f"provider:{child.provider}:{child.child_id}",
        provider_child=child,
    )
