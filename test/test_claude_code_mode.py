from types import SimpleNamespace

import pytest

from kiro_crew import permission_floor, person_ask
from kiro_crew.acp._dispatch_parts.permission_requests import build_permission_event
from kiro_crew.acp.client import AcpClient, AcpError
from kiro_crew.acp.types import ACP_BACKEND_CLAUDE, JsonRpcMessage


def _client(tmp_path, **env):
    return AcpClient(
        work_dir=tmp_path,
        acp_backend=ACP_BACKEND_CLAUDE,
        extra_env=env,
        session_key="dashboard:code-mode-pilot",
    )


def test_code_mode_opt_in_uses_the_approval_settings(tmp_path):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="1")
    client._spawn_sandbox_tier = "strict"
    options = client._claude_session_meta()["claudeCode"]["options"]
    assert options["settings"]["env"]["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] == "1"
    assert "REPL" in options["settings"]["permissions"]["ask"]
    assert "CronCreate" in options["settings"]["permissions"]["ask"]
    assert options["settings"]["remoteControlAtStartup"] is False
    assert options["allowDangerouslySkipPermissions"] is False


@pytest.mark.parametrize("blocked", ["sandbox", "gateway", "background"])
def test_code_mode_refuses_outside_the_pilot(tmp_path, blocked):
    env = {"KIROCREW_CLAUDE_CODE_MODE": "1"}
    if blocked == "gateway":
        env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:8484"
    client = _client(tmp_path, **env)
    client._spawn_sandbox_tier = "standard" if blocked == "sandbox" else "strict"
    if blocked == "background":
        client._session_key = "subagent:code-mode"
    with pytest.raises(AcpError, match="strict dashboard session"):
        client._claude_session_meta()


def test_code_mode_off_by_default(tmp_path):
    options = _client(tmp_path)._claude_session_meta()["claudeCode"]["options"]
    assert "REPL" not in options["settings"]["permissions"]["ask"]
    assert "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE" not in options["settings"].get("env", {})


def test_code_mode_requires_adapter_support(tmp_path):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="1")
    client._spawn_sandbox_tier = "strict"
    client._agent_version_read = True
    client._sandbox_wrapped_by_crew = True
    client._initialize_result = {}
    with pytest.raises(AcpError, match="patched Claude ACP adapter"):
        client._claude_session_meta()
    client._initialize_result = {"_meta": {"kirocrewCodeMode": True}}
    assert client._claude_session_meta()["claudeCode"]["options"]["settings"]["env"][
        "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"
    ] == "1"
    client._sandbox_wrapped_by_crew = False
    with pytest.raises(AcpError, match="fresh strict KiroCrew sandbox"):
        client._claude_session_meta()


@pytest.mark.parametrize("permission_code", ['await read("guide.md")', "different", None])
def test_repl_displays_matching_code_and_strips_always_allow(permission_code):
    code = 'await read("guide.md")'
    message = JsonRpcMessage.from_dict({
        "jsonrpc": "2.0",
        "id": 4,
        "method": "session/request_permission",
        "params": {
            "toolCall": {"toolCallId": "repl-1", "title": "REPL", "rawInput": {"code": permission_code}},
            "options": [
                {"kind": "allow_once", "optionId": "once", "name": "Allow"},
                {"kind": "allow_always", "optionId": "always", "name": "Always allow"},
                {"kind": "reject_once", "optionId": "reject", "name": "Reject"},
            ],
        },
    })
    event, kinds = build_permission_event(
        message,
        harness_backend=ACP_BACKEND_CLAUDE,
        harness_tool_name_cache={"repl-1": "REPL"},
        raw_params_cache={"repl-1": {"code": code}},
    )
    assert event.harness_tool_id == "claude#REPL"
    assert kinds == {"once": "once", "reject": "reject"}
    assert event.offered_allow == {"once": "once"}
    assert [option["id"] for option in event.options] == ["once", "reject"]
    assert event.tool_input == (code if permission_code == code else "")
    assert bool(permission_floor.refusal_for(event)) == (permission_code != code)


@pytest.mark.asyncio
async def test_repl_requires_one_time_review():
    event = SimpleNamespace(harness_tool_id="claude#REPL")
    assert await person_ask.needs_person(event) == person_ask.CLAUDE_REPL
    assert await person_ask.held_phrases(event)
    meta = {"trust_grantable": True}
    person_ask.strip_standing_grants(person_ask.CLAUDE_REPL, meta)
    assert meta == {}
    assert permission_floor.refusal_for(event) == (
        "Claude Code Mode could not show the complete JavaScript for approval."
    )
