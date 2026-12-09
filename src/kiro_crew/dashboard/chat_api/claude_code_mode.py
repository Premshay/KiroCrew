"""Claude tool-mode advice for a draft or the first Auto turn."""

import asyncio
import logging
from typing import Any

from aiohttp import web

from kiro_crew.config import live
from kiro_crew.dashboard.handlers._shared import read_bounded_json
from kiro_crew.dashboard.handlers.source_providers import is_host_owner_dashboard_request
from kiro_crew.decisions.gate import configured_endpoint, decide
from kiro_crew.decisions.local_models import is_loopback_endpoint
from kiro_crew.decisions.types import Choice
from kiro_crew.platform.context import current_context

logger = logging.getLogger(__name__)


def claude_seat_supports_code_mode(identity: str) -> bool:
    """Check the operator's engine binding before asking for tool-mode advice."""
    if not identity:
        return False
    try:
        binding = current_context().providers.agent_client_binding(identity) or {}
    except (ValueError, OSError):
        logger.debug("Claude tool-mode engine binding unavailable", exc_info=True)
        return False
    env = binding.get("extra_env") or {}
    return (
        binding.get("acp_backend") == "claude"
        and env.get("KIROCREW_CLAUDE_CODE_MODE") == "default"
        and not env.get("ANTHROPIC_BASE_URL")
    )


async def initial_claude_code_mode(
    slot: Any, identity: str, session_key: str, draft: str, *, fresh_owner_turn: bool
) -> str:
    from kiro_crew.dashboard.chat_turn.decisions_hooks import _jev_preview_on, _jev_route_armed

    if (
        not fresh_owner_turn
        or not session_key.startswith("dashboard:")
        or not isinstance(draft, str)
        or not draft.strip()
        or len(draft) > 4000
        or not _jev_route_armed(slot)
        or not await asyncio.to_thread(claude_seat_supports_code_mode, identity)
        or not await asyncio.to_thread(_jev_preview_on, session_key)
    ):
        return "standard"
    suggestion = await suggest_claude_code_mode(draft, session_key=session_key)
    return "code" if suggestion == "code" and _jev_route_armed(slot) else "standard"


async def suggest_claude_code_mode(draft: str, *, session_key: str | None = None) -> str | None:
    config = live.snapshot()
    if config is None or not is_loopback_endpoint(configured_endpoint(config)):
        return None
    answers = await decide(
        "chat.code_mode",
        {"message": draft},
        [
            Choice(
                "code_mode",
                "Will batching tools in Claude Code Mode help with this task?",
                options=["standard", "code"],
                criteria={
                    "standard": "Simple, uncertain, or interactive work, or work on untrusted inputs.",
                    "code": "Many repeated file operations, independent calls, or bulk data filtering.",
                },
            )
        ],
        config=config,
        session_key=session_key,
        max_wait_s=2.0,
    )
    answer = (answers or {}).get("code_mode")
    value = answer.value if answer else None
    return value if isinstance(value, str) and value in ("standard", "code") else None


async def api_suggest_claude_code_mode(request: web.Request) -> web.Response:
    if not is_host_owner_dashboard_request(request):
        raise web.HTTPForbidden()
    body, error = await read_bounded_json(request, max_bytes=32_000)
    if error is not None:
        return error
    assert body is not None
    draft = body.get("draft")
    if not isinstance(draft, str) or not draft.strip() or len(draft) > 4000:
        raise web.HTTPBadRequest(text="Enter a task of up to 4000 characters.")

    return web.json_response({"suggestion": await suggest_claude_code_mode(draft)})
