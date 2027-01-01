"""Crew's own tool servers boot standalone inside an enforced harness.

Under an enforced harness's credential mask ``admission_policy.json`` is withheld,
so a tool server whose platform boot runs companion discovery fails admission and
exits before it serves a tool. Observed 2026-12-03: a member DM on codex lost
kirocrew-dashboard, kirocrew-panel and kirocrew-mate to ``PluginAdmissionError``.
"""

from __future__ import annotations

import dataclasses

import pytest

from kiro_crew.acp.ipc_pickup import (
    PROFILE_ENV,
    with_ipc_pickups,
    with_sandboxed_tool_server_profile,
)
from kiro_crew.dashboard import agent_ipc
from kiro_crew.mcp_gateway import STUB_MODULE


def _direct(name: str, verb: str, env: list | None = None) -> dict:
    return {
        "name": name,
        "command": "/venv/bin/kirocrew",
        "args": [verb],
        "env": list(env or []),
        "type": "stdio",
    }


def _stub(name: str) -> dict:
    return {
        "name": name,
        "command": "/venv/bin/python",
        "args": ["-m", STUB_MODULE, "--server", name],
        "env": [],
        "type": "stdio",
    }


def _env(element: dict) -> dict[str, str]:
    return {p["name"]: p["value"] for p in element.get("env") or []}


_ARRAY = [
    _direct("kirocrew-dashboard", "mcp-dashboard"),
    _direct("kirocrew-panel", "mcp-panel"),
    _direct("kirocrew-mate", "mcp-mate"),
    _stub("kirocrew-core"),
    {"name": "context7", "command": "/usr/bin/npx", "args": ["ctx7"], "env": [], "type": "stdio"},
]


@pytest.mark.parametrize("backend", ["codex", "opencode", "goose", "pi"])
def test_enforced_harness_boots_crew_tool_servers_standalone(backend):
    out = {e["name"]: e for e in with_sandboxed_tool_server_profile(_ARRAY, backend=backend)}
    for name in ("kirocrew-dashboard", "kirocrew-panel", "kirocrew-mate"):
        assert _env(out[name])[PROFILE_ENV] == "standalone", name
    # A broker stub never boots the platform; a foreign server is not Crew's.
    assert PROFILE_ENV not in _env(out["kirocrew-core"])
    assert PROFILE_ENV not in _env(out["context7"])


@pytest.mark.parametrize("backend", ["claude", "kas", ""])
def test_unenforced_harness_array_is_untouched(backend):
    assert with_sandboxed_tool_server_profile(_ARRAY, backend=backend) is _ARRAY


def _facade(entry: dict, name: str) -> dict:
    env = [{"name": k, "value": v} for k, v in entry["env"].items()]
    return {"name": name, "command": entry["command"], "args": entry["args"], "env": env}


def test_bot_messaging_facade_boots_standalone_and_a_granted_channel_does_not(monkeypatch):
    from kiro_crew.channel_host.bot_grant import facade_entry
    from kiro_crew.channel_host.bot_messaging import facade

    # The facade copies a profile the gateway was given; here it was given none.
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    builtin = _facade(facade("momo", "home-momo"), "bot-messaging")
    granted = _facade(facade_entry("slack", "momo", "/home/x/.kiro/crew"), "slack")
    out = with_sandboxed_tool_server_profile([builtin, granted], backend="codex")
    assert _env(out[0])[PROFILE_ENV] == "standalone"
    # It asks the channels policy, so it never drops the installed profile.
    assert PROFILE_ENV not in _env(out[1])
    unmasked = with_sandboxed_tool_server_profile([builtin], backend="claude")
    assert PROFILE_ENV not in _env(unmasked[0])


def test_a_profile_the_element_names_is_kept():
    named = _direct("kirocrew-dashboard", "mcp-dashboard", [{"name": PROFILE_ENV, "value": "x"}])
    (out,) = with_sandboxed_tool_server_profile([named], backend="codex")
    assert _env(out)[PROFILE_ENV] == "x"


def test_profile_rides_even_without_an_agent_socket(monkeypatch):
    # The pickup needs a bound socket and a token; the boot fix must not.
    monkeypatch.setattr(agent_ipc, "agent_socket_bound", lambda: False)
    out = with_ipc_pickups(
        [_direct("kirocrew-mate", "mcp-mate")],
        backend="codex",
        session_token="",
        runtime_pid=lambda: None,
        owner=object(),
    )
    assert _env(out[0])[PROFILE_ENV] == "standalone"


def test_standalone_profile_skips_companion_discovery():
    from kiro_crew.platform.discovery import discover_companion_context
    from kiro_crew.platform.profile import PROFILE_STANDALONE

    class _Boom:
        name = "nexus"

        def load(self):  # pragma: no cover - must not be reached
            raise AssertionError("discovery loaded a companion under standalone")

    assert discover_companion_context(PROFILE_STANDALONE, None, entry_points=[_Boom()]) is None


def test_standalone_default_context_keeps_every_safety_adapter():
    """The two profiles' default contexts differ only in their profile label."""
    from kiro_crew.config import KiroCrewConfig
    from kiro_crew.platform.bootstrap import build_default_context
    from kiro_crew.platform.context import PROFILE_ENTERPRISE, PROFILE_STANDALONE

    cfg = KiroCrewConfig()
    standalone = build_default_context(cfg, profile=PROFILE_STANDALONE)
    enterprise = build_default_context(cfg, profile=PROFILE_ENTERPRISE)
    differing = []
    for field in dataclasses.fields(standalone):
        a, b = getattr(standalone, field.name), getattr(enterprise, field.name)
        if a == b:
            continue
        if type(a) is not type(b):
            differing.append(field.name)
            continue
        inner_a, inner_b = getattr(a, "__dict__", {}), getattr(b, "__dict__", {})
        if {k: type(v) for k, v in inner_a.items()} != {k: type(v) for k, v in inner_b.items()}:
            differing.append(field.name)
    assert differing in ([], ["profile"])
