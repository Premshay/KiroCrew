from types import SimpleNamespace

import pytest

from kiro_crew import permission_floor, person_ask
from kiro_crew.acp import client_start
from kiro_crew.acp._dispatch_parts.permission_requests import build_permission_event
from kiro_crew.acp.client import AcpClient, AcpError
from kiro_crew.acp.client_claude_session import _select_claude_code_mode_default
from kiro_crew.acp.harness.claude import _claude_spawn_plan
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


def test_chat_standard_disables_an_inherited_code_mode(tmp_path):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="1")
    client._chat_claude_code_mode = "standard"
    options = client._claude_session_meta()["claudeCode"]["options"]
    assert options["settings"]["env"]["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] == "0"
    assert "REPL" not in options["settings"]["permissions"]["ask"]


@pytest.fixture
def direct_environment(monkeypatch):
    for key in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    "session_patch",
    [
        {},
        {"_side_read_only": True},
        {"_spec_zero_tools": True},
        {"_claude_denied_builtin_tools": ("Bash",)},
        {"_permission_mode": "auto"},
        {"_session_key": "subagent:code-mode"},
    ],
)
@pytest.mark.usefixtures("direct_environment")
def test_claude_max_default_keeps_ineligible_sessions_on_ordinary_tools(tmp_path, session_patch):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="default")
    for name, value in session_patch.items():
        setattr(client, name, value)
    client._claude_code_mode_default = _select_claude_code_mode_default(client, {})
    assert client._claude_code_mode_default == (not session_patch)
    if client._claude_code_mode_default:
        client._spawn_sandbox_tier = "strict"
        options = client._claude_session_meta()["claudeCode"]["options"]
        assert "REPL" in options["settings"]["permissions"]["ask"]


def test_claude_max_default_respects_a_custom_endpoint(tmp_path, monkeypatch):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="default")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8484")
    assert not _select_claude_code_mode_default(client, {})


def test_claude_max_default_respects_an_endpoint_from_agent_env(tmp_path):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="default")
    assert not _select_claude_code_mode_default(
        client, {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8484"}
    )


@pytest.mark.usefixtures("direct_environment")
def test_routed_worker_code_mode_carries_the_read_only_envelope(tmp_path):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="default")
    client._session_key = "subagent:read"
    client._claude_denied_builtin_tools = ("Grep", "Task", "Agent")
    assert not _select_claude_code_mode_default(client, {})

    client._chat_claude_code_mode = "read_only_worker"
    assert not _select_claude_code_mode_default(client, {})

    client._claude_side_read_denies = ("Read(/sensitive/**)",)
    client._claude_code_mode_default = _select_claude_code_mode_default(client, {})
    assert client._claude_code_mode_default
    client._spawn_sandbox_tier = "strict"
    client._sandbox_wrapped_by_crew = True
    client._agent_version_read = True
    client._initialize_result = {"_meta": {"kirocrewCodeMode": True}}
    options = client._claude_session_meta()["claudeCode"]["options"]
    assert options["tools"] == ["Read", "Glob", "REPL"]
    assert options["strictMcpConfig"] is True
    assert client._bound_session_mcp_servers() == []
    with pytest.raises(AcpError, match="cannot mount MCP tools"):
        client._harness_session_meta([{"name": "unexpected"}])
    settings = options["settings"]
    assert {"Task", "Agent", "Bash", "Write", "Grep", "Read(/sensitive/**)", "mcp__*"} <= set(
        settings["permissions"]["deny"]
    )
    assert "REPL" in settings["permissions"]["ask"]
    assert settings["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    with pytest.raises(AcpError, match="fresh strict KiroCrew sandbox"):
        client._sandbox_wrapped_by_crew = False
        client._claude_session_meta()


@pytest.mark.asyncio
@pytest.mark.usefixtures("direct_environment")
@pytest.mark.parametrize("kind", ["dashboard", "background", "read_only_worker"])
async def test_claude_max_default_selects_the_launch_route(tmp_path, monkeypatch, kind):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="default")
    client._sandbox_mode = "standard"
    if kind != "dashboard":
        client._session_key = "subagent:code-mode"
    if kind == "read_only_worker":
        client._chat_claude_code_mode = kind
        client._claude_side_read_denies = ("Read(/sensitive/**)",)
    monkeypatch.setattr(client, "_agent_env_for_spawn", lambda: {})

    async def resolve_spawn(_ctx):
        return _claude_spawn_plan(["claude-agent-acp"])

    class LaunchChecked(Exception):
        pass

    async def check_launch(host, request, _tools):
        assert host is client
        assert request.sandbox_mode == ("standard" if kind == "background" else "strict")
        assert request.extra_env["KIROCREW_CLAUDE_CODE_MODE"] == (
            "default" if kind == "background" else "1"
        )
        raise LaunchChecked

    monkeypatch.setattr(
        client_start, "process_adapter_for", lambda _: SimpleNamespace(resolve_spawn=resolve_spawn)
    )
    monkeypatch.setattr(client_start, "launch", check_launch)
    with pytest.raises(LaunchChecked):
        await client._spawn()


def test_code_mode_requires_adapter_support(tmp_path):
    client = _client(tmp_path, KIROCREW_CLAUDE_CODE_MODE="1")
    client._spawn_sandbox_tier = "strict"
    client._agent_version_read = True
    client._sandbox_wrapped_by_crew = True
    client._initialize_result = {}
    with pytest.raises(AcpError, match="patched Claude ACP adapter"):
        client._claude_session_meta()
    client._initialize_result = {"_meta": {"kirocrewCodeMode": True}}
    assert (
        client._claude_session_meta()["claudeCode"]["options"]["settings"]["env"][
            "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"
        ]
        == "1"
    )
    client._sandbox_wrapped_by_crew = False
    with pytest.raises(AcpError, match="fresh strict KiroCrew sandbox"):
        client._claude_session_meta()


@pytest.mark.parametrize("permission_code", ['await read("guide.md")', "different", None])
def test_repl_displays_matching_code_and_strips_always_allow(permission_code):
    code = 'await read("guide.md")'
    message = JsonRpcMessage.from_dict(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "session/request_permission",
            "params": {
                "toolCall": {
                    "toolCallId": "repl-1",
                    "title": "REPL",
                    "rawInput": {"code": permission_code},
                },
                "options": [
                    {"kind": "allow_once", "optionId": "once", "name": "Allow"},
                    {"kind": "allow_always", "optionId": "always", "name": "Always allow"},
                    {"kind": "reject_once", "optionId": "reject", "name": "Reject"},
                ],
            },
        }
    )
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
