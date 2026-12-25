"""A mapped engine picked as the model of an app's own unattended task (this fork)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import test_app_agent_turn_unattended as unattended_tests
from app_turn_task_fakes import AGENT, Gate, Manager, perm, read, run, sdk, streaming

from kiro_crew.agent_sdk.backends import ACP_BACKEND_CLAUDE
from kiro_crew.apps import agent_turn_sdk, app_turn_seats
from kiro_crew.apps.agent_turn_sdk import AgentTurnRefused

_seams = unattended_tests._seams
spec = unattended_tests.spec
declared = unattended_tests.declared
denials = unattended_tests.denials
work = unattended_tests.work


_REAL_SEATS = app_turn_seats.available_seats


@pytest.fixture(autouse=True)
def _claude_host(_seams, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_turn_seats, "available_seats", lambda: {"crew-claude": "claude"})
    monkeypatch.setattr(agent_turn_sdk, "_turn_backend", AsyncMock(return_value=ACP_BACKEND_CLAUDE))


def _task(manager: Any, work: Path, model: str, **kwargs: Any) -> Any:
    options = {"unattended": True, "work_dir": work, "tools": ["fs_read"], **kwargs}
    return sdk(manager, work.parent, Gate()).pool().run("x", agent=AGENT, model=model, **options)


def test_a_seat_runs_the_task_on_its_engine_where_the_host_engine_is_refused(
    monkeypatch, work: Path, spec, declared, denials
) -> None:
    spec["tools"] = ["fs_read"]
    streaming(monkeypatch, [])
    manager, opened = Manager(), []
    real = manager.get_or_create

    async def _open(key: str, agent: str | None = None, **kwargs: Any) -> Any:
        opened.append((agent, kwargs))
        return await real(key, agent, **kwargs)

    monkeypatch.setattr(manager, "get_or_create", _open)
    with pytest.raises(AgentTurnRefused):
        run(_task(manager, work, ""))
    assert opened == []
    run(_task(manager, work, "seat:crew-claude"))
    ((agent, kwargs),) = opened
    assert (agent, kwargs["runtime_agent"], kwargs["cwd"]) == (AGENT, "crew-claude", str(work))
    assert kwargs["side_read_only"] is True and "model" not in kwargs


def test_a_call_the_seat_asks_about_is_still_held_to_the_task(
    monkeypatch, work: Path, spec, declared, denials
) -> None:
    spec["tools"] = ["fs_read"]
    shell = perm(
        "r-shell",
        tool_name="shell",
        tool_kind="execute",
        is_shell=True,
        raw_tool_params={"command": "ls"},
    )
    inside, outside = work / "src" / "a.py", work.parent / "other.txt"
    streaming(monkeypatch, [read("r-in", inside), read("r-out", outside), shell])
    manager = Manager()
    run(_task(manager, work, "seat:crew-claude"))
    assert manager.provider.approved == ["r-in"]
    assert manager.provider.rejected == ["r-out", "r-shell"]


def test_a_claude_read_is_known_by_its_stamp_and_held_to_the_work_dir(
    monkeypatch, work: Path, spec, declared, denials
) -> None:
    spec["tools"] = ["fs_read"]
    calls = [
        ("r-in", "fs_read", work / "change.json"),
        ("r-out", "fs_read", work.parent / "other.txt"),
        ("r-unknown", "", work / "change.json"),
        ("r-write", "fs_write", work / "change.json"),
    ]
    events = []
    for request_id, stamp, path in calls:
        event = perm(
            request_id, tool_name="", tool_kind="read", raw_tool_params={"file_path": str(path)}
        )
        event.harness_builtin_tool = stamp
        events.append(event)
    streaming(monkeypatch, events)
    manager = Manager()
    run(_task(manager, work, "seat:crew-claude"))
    assert manager.provider.approved == ["r-in"]
    assert manager.provider.rejected == ["r-out", "r-unknown", "r-write"]


@pytest.mark.parametrize(
    "model,kwargs",
    [("seat:someone", {}), ("seat:", {}), ("seat:crew-claude", {"unattended": False})],
)
def test_an_unknown_seat_or_an_attended_task_is_refused(
    monkeypatch, work: Path, spec, declared, denials, model: str, kwargs: dict
) -> None:
    streaming(monkeypatch, [])
    manager = Manager()
    with pytest.raises(ValueError):
        run(_task(manager, work, model, **kwargs))
    assert manager.opened == []


def test_the_list_offers_one_shared_agent_per_mapped_engine(monkeypatch) -> None:
    monkeypatch.setattr(app_turn_seats, "available_seats", _REAL_SEATS)
    from kiro_crew.config import loader
    from kiro_crew.platform import context

    def agent(name: str, **kw: Any) -> Any:
        return SimpleNamespace(**{"member_id": "", "source": "kirocrew", "kiro_agent": name, **kw})

    agents = {
        "crew-claude": agent("crew-claude"),
        "crew-claude-atlas": agent("crew-claude-atlas"),
        "crew-codex": agent("crew-codex"),
        "crew-alias": agent("crew-claude"),
        "a-bot": agent("a-bot", member_id="a-bot"),
        "unmapped": agent("unmapped"),
    }
    engines = {"crew-codex": "codex", "unmapped": ""}

    def policy(name: str) -> Any:
        backend = engines.get(name, "claude")
        return {"engine": f"{backend}-sub", "backend": backend} if backend else None

    monkeypatch.setattr(
        loader.KiroCrewConfig, "load", staticmethod(lambda: SimpleNamespace(agents=agents))
    )
    providers = SimpleNamespace(agent_runtime_policy=policy)
    monkeypatch.setattr(context, "current_context", lambda: SimpleNamespace(providers=providers))
    assert app_turn_seats.available_seats() == {"crew-claude": "claude"}
    assert app_turn_seats.with_seat_rows([{"model_id": "auto"}])[1:] == [
        {"model_id": "seat:crew-claude", "model_name": "claude (crew-claude)"}
    ]
    providers.agent_runtime_policy = None
    assert app_turn_seats.available_seats() == {}
