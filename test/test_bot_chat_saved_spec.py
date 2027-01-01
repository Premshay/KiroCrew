"""A Bot's own chat confirms its saved spec with Crew's own servers mounted on it.

Bot messaging and channel grants add a server to the chat's spec for that session.
The saved record holds the Bot's file, so the check must leave those additions out,
and still refuse a file that is not the one saved.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew import agent_state
from kiro_crew.acp import session_mcp
from kiro_crew.acp.client import AcpClient
from kiro_crew.acp.runtime import AcpRuntime
from kiro_crew.acp.transport_errors import AcpError
from kiro_crew.agent_capabilities import _digest
from kiro_crew.agent_capabilities_consumed import CrewExtendedSpec, consumed_spec_matches
from kiro_crew.agent_sdk.backends import ACP_BACKEND_CLAUDE, ACP_BACKEND_CODEX
from kiro_crew.channel_host import boot, bot_messaging, bot_messaging_session
from kiro_crew.providers.mirrors import mirror_for

OWN = "dashboard:member-momo"
AGENT = "momo-member"
SAVED: dict[str, Any] = {
    "name": AGENT,
    "tools": ["@probe"],
    "mcpServers": {"probe": {"command": "python3", "args": ["probe.py"]}},
}
HAND_WRITTEN = {
    **SAVED,
    "mcpServers": {**SAVED["mcpServers"], "bot-messaging": {"command": "mine"}},
}


@pytest.fixture
def write_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Writes the Bot's file; the saved record always holds :data:`SAVED`."""
    import kiro_crew.agent as agent_mod

    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setattr(agent_mod, "KIRO_AGENTS_DIR", agents)
    monkeypatch.setattr(agent_mod, "_KIRO_MCP_JSON", tmp_path / "settings-mcp.json")
    monkeypatch.setattr(session_mcp, "ensure_agent_materialized", lambda _a: True)
    monkeypatch.setattr(session_mcp, "_mcp_registry_mode", lambda: False)
    monkeypatch.setattr(
        agent_state,
        "get_capabilities",
        lambda name: {"materialized": _digest(SAVED)} if name == AGENT else None,
    )
    monkeypatch.setattr(
        "kiro_crew.members.member_identity_for_session",
        lambda key: {"name": "Momo"} if key == OWN else None,
    )

    def write(spec: dict[str, Any]) -> None:
        (agents / f"{AGENT}.json").write_text(json.dumps(spec), encoding="utf-8")

    write(SAVED)
    return write


@pytest.fixture(params=["bot-messaging", "slack"])
def added(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Turns on one source of added servers and names the server it mounts."""
    monkeypatch.setattr(boot, "host_grants", {})
    if request.param == "slack":
        monkeypatch.setattr(boot, "host_grants", {"Momo": {"slack": {"command": "facade"}}})
        yield "slack"
        return
    chat = bot_messaging.BotMessaging(tmp_path / "bm", bot_messaging.Install())
    chat.bots = {"momo": "Momo"}
    monkeypatch.setattr(bot_messaging_session, "_enabled", lambda: True)
    bot_messaging.set_running(chat)
    try:
        yield "bot-messaging"
    finally:
        bot_messaging.set_running(None)


def _project(backend: str, tmp_path: Path) -> Any:
    extra = {"permission_surface_owned": True} if backend == ACP_BACKEND_CLAUDE else {}
    return mirror_for(backend).session_projection(
        AGENT, work_dir=tmp_path, session_key=OWN, bot_app_tools_carried=True, **extra
    )


async def _confirm(backend: str, spec: Any) -> list[str]:
    """Run the real confirmation of *backend*'s path; the sessions it ended."""
    ended: list[str] = []
    if backend == ACP_BACKEND_CLAUDE:
        client = AcpClient.__new__(AcpClient)
        client.member_context = True
        client._agent = AGENT
        client._seeds_local_settings = False
        client._confirm_member_projection(spec)
        assert client._loaded_capability_template == AGENT
        return ended
    runtime = AcpRuntime.__new__(AcpRuntime)
    runtime._member_context = True
    runtime._agent = AGENT

    async def terminate(session_id: str) -> None:
        ended.append(session_id)

    runtime.terminate_session = terminate  # type: ignore[method-assign]
    handle = SimpleNamespace(session_id="s", consumed_agent_spec=spec)
    await runtime._confirm_member_projection(handle)  # type: ignore[arg-type]
    assert handle.confirmed_projection_template == AGENT
    return ended


BACKENDS = pytest.mark.parametrize("backend", [ACP_BACKEND_CODEX, ACP_BACKEND_CLAUDE])


@BACKENDS
@pytest.mark.asyncio
async def test_a_bots_chat_starts_with_the_server_crew_added(
    backend: str, added: str, write_spec: Any, tmp_path: Path
) -> None:
    projection = _project(backend, tmp_path)
    assert added in [e["name"] for e in projection.params["mcpServers"]]
    assert f"@{added}" in projection.agent_spec["tools"]
    assert await _confirm(backend, projection.agent_spec) == []


@BACKENDS
@pytest.mark.parametrize(
    "changed", [{**SAVED, "prompt": "edited"}, HAND_WRITTEN], ids=["edited", "hand-written"]
)
@pytest.mark.asyncio
async def test_a_file_that_is_not_the_saved_one_is_still_refused(
    backend: str, changed: dict[str, Any], added: str, write_spec: Any, tmp_path: Path
) -> None:
    write_spec(changed)
    spec = _project(backend, tmp_path).agent_spec
    with pytest.raises(AcpError, match="capability_runtime_unverified"):
        await _confirm(backend, spec)


def test_a_copy_loses_the_exemption_and_is_compared_whole() -> None:
    extended = CrewExtendedSpec.of({**SAVED, "tools": ["*"]}, SAVED)
    intent = {"materialized": _digest(SAVED)}
    assert consumed_spec_matches(extended, intent)
    assert not consumed_spec_matches(dict(extended), intent)
    assert CrewExtendedSpec.of(copy.deepcopy(SAVED), SAVED) is SAVED
