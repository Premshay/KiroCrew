"""``POST /api/chat/slots`` checks the ``title`` type before it makes a slot.

The title is applied after the mint, where ``.strip()`` on a non-string value
would raise. The create answers 400 ``invalid_field_type`` for such a title
and builds nothing. A string, ``null``, a missing title and every other falsy
value give an untitled or titled chat as usual.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from chat_test_helpers import _make_state
from dashboard_owner_helpers import as_owner

from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig
from kiro_crew.dashboard import chat_handlers
from kiro_crew.dashboard.chat_api import claude_code_mode
from kiro_crew.dashboard.chat_utils import slot_history_key


def _state(tmp_path, monkeypatch) -> Any:
    cfg = KiroCrewConfig()
    cfg.agents = {
        "default": KiroCrewAgentConfig(kiro_agent="kirocrew"),
        "crew-claude": KiroCrewAgentConfig(kiro_agent="crew-claude"),
    }
    cfg.default_agent = "default"
    state = _make_state(tmp_path)
    monkeypatch.setattr(chat_handlers, "KiroCrewConfig", SimpleNamespace(load=lambda: cfg))
    monkeypatch.setattr(chat_handlers, "schedule_eager_spawn", lambda *args, **kwargs: None)
    return state


async def _post(state: Any, body: dict) -> tuple[int, dict]:
    app = web.Application()
    app["state"] = state
    app.router.add_post("/api/chat/slots", chat_handlers.api_chat_slot_create)
    async with TestClient(TestServer(as_owner(app))) as client:
        response = await client.post("/api/chat/slots", json=body)
        if response.content_type != "application/json":
            # A 500 is plain text; keep it so the status assert reports it.
            return response.status, {"text": await response.text()}
        return response.status, await response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [123, True, ["a"], {"a": 1}])
@pytest.mark.parametrize("name", [None, "named-chat"])
async def test_a_non_string_title_is_refused_before_any_slot_is_made(
    tmp_path, monkeypatch, title, name
) -> None:
    """Fails on main: the title was read after the mint, so ``.strip()`` raised
    and the create answered 500, after it had already logged a session-create
    audit row for a chat that never opened. Now it is a 400, the slot table is
    unchanged and no create is audited.
    """
    from kiro_crew.shared_crew import audit

    audited: list[Any] = []
    monkeypatch.setattr(audit, "schedule_action_audit", lambda *a, **kw: audited.append(a))
    state = _state(tmp_path, monkeypatch)
    slots_before = set(state._slots)
    body: dict[str, Any] = {"title": title}
    if name:
        body["name"] = name

    status, data = await _post(state, body)

    assert status == 400, data
    assert data == {"error": "title must be a string", "code": "invalid_field_type"}
    assert set(state._slots) == slots_before
    assert audited == []


@pytest.mark.asyncio
async def test_a_string_title_is_pinned_as_before(tmp_path, monkeypatch) -> None:
    state = _state(tmp_path, monkeypatch)

    status, data = await _post(state, {"title": "  My chat  "})

    assert status == 200, data
    slot = state._slots[data["key"]]
    assert slot.title == "My chat"
    assert slot._title_origin == "user"


@pytest.mark.asyncio
async def test_code_mode_is_a_new_chat_choice(tmp_path, monkeypatch) -> None:
    state = _state(tmp_path, monkeypatch)
    status, standard = await _post(state, {})
    assert status == 200, standard
    assert standard["claude_code_mode"] == "pending"
    status, explicit = await _post(state, {"claude_code_mode": "standard", "model": "auto"})
    assert status == 200, explicit
    assert explicit["claude_code_mode"] == "standard"
    status, code = await _post(state, {"claude_code_mode": "code"})
    assert status == 200, code
    assert code["claude_code_mode"] == "code"
    history_key = slot_history_key(state._slots[code["key"]])
    assert state.conversation_log._read_metadata(history_key)["claude_code_mode"] == "code"
    status, conflict = await _post(state, {"name": standard["key"], "claude_code_mode": "code"})
    assert status == 400, conflict
    assert state._slots[standard["key"]].claude_code_mode == "pending"


@pytest.mark.asyncio
async def test_code_mode_create_keeps_the_selected_claude_runtime(tmp_path, monkeypatch):
    from kiro_crew.config import loader

    state = _state(tmp_path, monkeypatch)
    monkeypatch.setattr(loader, "_MATERIALIZED_AGENTS_READY", True)
    monkeypatch.setattr(loader, "_MATERIALIZED_AGENTS", frozenset({"default", "kirocrew"}))
    monkeypatch.setattr(
        claude_code_mode, "claude_seat_supports_code_mode", lambda identity: identity == "crew-claude"
    )
    status, source = await _post(state, {"agent": "default", "agent_kind": "template"})
    assert status == 200, source
    state._slots[source["key"]].runtime_agent = "crew-claude"
    body = {
        "agent": "default",
        "agent_kind": "template",
        "project_from_slot": source["key"],
        "carry_runtime": True,
        "claude_code_mode": "code",
    }
    status, code = await _post(state, body)
    assert status == 200, code
    slot = state._slots[code["key"]]
    assert slot.runtime_agent == "crew-claude"
    meta = state.conversation_log._read_metadata(slot_history_key(slot))
    assert meta["runtime_agent"] == "crew-claude"

    state._slots[source["key"]].runtime_agent = ""
    status, refusal = await _post(state, body)
    assert status == 409, refusal
    assert refusal["code"] == "claude_runtime_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fresh", "model", "supported", "preview", "advice", "expected", "asked"),
    [
        (True, "auto", True, True, "code", "code", True),
        (True, "auto", True, True, None, "standard", True),
        (True, "auto", False, True, "code", "standard", False),
        (True, "auto", True, False, "code", "standard", False),
        (True, "sonnet", True, True, "code", "standard", False),
        (False, "auto", True, True, "code", "standard", False),
    ],
)
async def test_auto_tool_mode_uses_the_first_fresh_auto_turn(
    monkeypatch, fresh, model, supported, preview, advice, expected, asked
) -> None:
    from unittest.mock import AsyncMock

    from kiro_crew.dashboard.chat_turn import decisions_hooks

    suggest = AsyncMock(return_value=advice)
    monkeypatch.setattr(claude_code_mode, "suggest_claude_code_mode", suggest)
    monkeypatch.setattr(claude_code_mode, "claude_seat_supports_code_mode", lambda _: supported)
    monkeypatch.setattr(decisions_hooks, "_jev_preview_on", lambda _: preview)
    slot = SimpleNamespace(model=model)
    assert (
        await claude_code_mode.initial_claude_code_mode(
            slot, "crew-claude", "dashboard:1", "Read all logs", fresh_owner_turn=fresh
        )
        == expected
    )
    if asked:
        suggest.assert_awaited_once_with("Read all logs", session_key="dashboard:1")
    else:
        suggest.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["http://127.0.0.1:8790", "https://example.org"])
async def test_code_mode_advice_only_uses_the_local_decider(monkeypatch, endpoint) -> None:
    calls = []

    async def decide(point, state, questions, **kwargs):
        calls.append((point, state, questions))
        return {"code_mode": SimpleNamespace(value="code")}

    config = KiroCrewConfig()
    config.decisions.provider.endpoint = endpoint
    monkeypatch.setattr(claude_code_mode.live, "snapshot", lambda: config)
    monkeypatch.setattr(claude_code_mode, "decide", decide)
    app = web.Application()
    app.router.add_post(
        "/api/chat/code-mode/suggest", claude_code_mode.api_suggest_claude_code_mode
    )
    async with TestClient(TestServer(as_owner(app))) as client:
        response = await client.post("/api/chat/code-mode/suggest", json={"draft": "Read all logs"})
        assert response.status == 200
        local = endpoint.startswith("http://127.0.0.1")
        assert await response.json() == {"suggestion": "code" if local else None}
    assert len(calls) == int(local)
    if local:
        assert calls[0][:2] == ("chat.code_mode", {"message": "Read all logs"})


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"title": None}, {"title": ""}, {"title": 0}, {"title": []}])
async def test_a_missing_or_empty_title_still_creates_an_untitled_slot(
    tmp_path, monkeypatch, body
) -> None:
    """Back-compat: every value that worked before still makes a slot with no
    pinned title."""
    state = _state(tmp_path, monkeypatch)

    status, data = await _post(state, body)

    assert status == 200, data
    slot = state._slots[data["key"]]
    assert slot._title_origin != "user"
