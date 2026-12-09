"""Advisory, owner-requested classification of a first chat draft."""

from aiohttp import web

from kiro_crew.config import live
from kiro_crew.dashboard.handlers._shared import read_bounded_json
from kiro_crew.dashboard.handlers.source_providers import is_host_owner_dashboard_request
from kiro_crew.decisions.gate import configured_endpoint, decide
from kiro_crew.decisions.local_models import is_loopback_endpoint
from kiro_crew.decisions.types import Choice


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

    config = live.snapshot()
    if config is None or not is_loopback_endpoint(configured_endpoint(config)):
        return web.json_response({"suggestion": None})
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
        max_wait_s=2.0,
    )
    answer = (answers or {}).get("code_mode")
    return web.json_response({"suggestion": answer.value if answer else None})
