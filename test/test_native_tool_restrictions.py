"""Restricted runs bind the native tool surface before a prompt can execute."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from kiro_crew.acp.types import ACP_BACKEND_CLAUDE, ACP_BACKEND_KIRO
from kiro_crew.providers.acp import AcpProvider


@pytest.mark.parametrize("allowed", [["default"], ["*"], ["Read", "mcp__server__tool"], [None]])
def test_claude_rejects_nonliteral_or_unsupported_whitelists(tmp_path, allowed):
    provider = AcpProvider(work_dir=tmp_path, acp_backend=ACP_BACKEND_CLAUDE)
    with pytest.raises(ValueError, match="exact file/shell tool names"):
        provider.restrict_tools(allowed)


def test_other_backend_cannot_silently_ignore_restrictions(tmp_path):
    provider = AcpProvider(work_dir=tmp_path, acp_backend=ACP_BACKEND_KIRO)
    with pytest.raises(NotImplementedError, match="cannot enforce"):
        provider.restrict_tools([])


def test_restrictions_are_copied_and_cannot_be_changed_after_start(tmp_path):
    provider = AcpProvider(work_dir=tmp_path, acp_backend=ACP_BACKEND_CLAUDE)
    allowed = ["Read"]
    provider.restrict_tools(allowed)
    allowed.append("Bash")
    assert provider._client._claude_session_meta()["claudeCode"]["options"]["tools"] == ["Read"]
    provider._client._session_id = "active"
    with pytest.raises(RuntimeError, match="before provider startup"):
        provider.restrict_tools(["Bash"])


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [[], ["Read", "Grep", "Glob"]])
async def test_session_load_carries_the_same_native_constraints(tmp_path, monkeypatch, allowed):
    provider = AcpProvider(work_dir=tmp_path, acp_backend=ACP_BACKEND_CLAUDE)
    provider.restrict_tools(allowed)
    client = provider._client
    client._resume_session_id = "saved"
    wire = {}

    async def send(method, params):
        wire[method] = params
        if method == "session/load":
            raise asyncio.CancelledError
        return 1

    monkeypatch.setattr(client, "_send_request", send)
    monkeypatch.setattr(
        client,
        "_wait_for_response",
        AsyncMock(return_value={"agentCapabilities": {"loadSession": True}}),
    )
    monkeypatch.setattr(client, "_session_work_dir", AsyncMock(return_value=str(tmp_path)))
    with pytest.raises(asyncio.CancelledError):
        await client._initialize_session()
    params = wire["session/load"]
    assert params["mcpServers"] == []
    options = params["_meta"]["claudeCode"]["options"]
    assert options["tools"] == allowed
    assert options["strictMcpConfig"] is True
    assert options["disallowedTools"] == ["mcp__*"]


def test_unspecified_claude_options_preserve_existing_behavior(tmp_path, monkeypatch):
    provider = AcpProvider(work_dir=tmp_path, acp_backend=ACP_BACKEND_CLAUDE)
    monkeypatch.setattr(provider._client, "_session_mcp_servers", lambda: [])
    options = provider._client._claude_session_meta()["claudeCode"]["options"]
    assert not {"tools", "strictMcpConfig", "disallowedTools"} & set(options)
