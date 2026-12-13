"""Claude Code background tasks a session still runs, for the idle sweep.

Every ``task_started`` / ``task_updated`` / ``task_notification`` frame the adapter
forwards (``_claude/sdkMessage``, requested through ``raw_sdk_tasks``'s
``emitRawSDKMessages`` filter) moves one task id in or out of the live set, whatever
the task's type. ``AcpClient.has_background_work`` reads that set, and the dashboard's
idle-expiry guard keeps a session with a live task. ``raw_sdk_tasks`` tracks only shell
and Workflow tasks for their cards, so an Agent subagent's task would not keep it.

Instance fields written: ``_claude_live_background_tasks``.

Instance fields read: none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kiro_crew.acp.client import AcpClient

_CLAUDE_SDK_MESSAGE_METHOD = "_claude/sdkMessage"

_CLAUDE_TASK_TERMINAL_STATUSES = frozenset({"completed", "failed", "killed", "stopped"})


def _track_claude_background_task(self: AcpClient, sdk_message: dict) -> None:
    task_id = sdk_message.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return
    subtype = sdk_message.get("subtype")
    if subtype == "task_started":
        self._claude_live_background_tasks.add(task_id)
    elif subtype == "task_notification":
        self._claude_live_background_tasks.discard(task_id)
    elif subtype == "task_updated":
        patch = sdk_message.get("patch")
        status = patch.get("status") if isinstance(patch, dict) else None
        if status in _CLAUDE_TASK_TERMINAL_STATUSES:
            self._claude_live_background_tasks.discard(task_id)
        elif status in ("running", "pending"):
            self._claude_live_background_tasks.add(task_id)
