"""An execution seat picked as the model of an app's own unattended task.

``ctx.turns.pool().run(..., unattended=True)`` runs on KAS alone, because no other engine
asks before every read. This fork's owner runs apps on mapped engines, so the model list an
app's picker shows (``ctx.model_list``) also offers one ``seat:<agent>`` row per mapped
engine, and a task whose model is such a row runs the app's own agent on that seat's engine.
An app needs no change: it stores and passes back the id.

The session opens ``side_read_only``, the posture a Side Chat has: the engine keeps its read
built-ins alone, mounts no MCP server, and asks before each call even where the owner's own
settings approve everything. Claude is the one engine that posture was run on here (a read
outside the work dir is refused), so it alone is offered (:data:`SEAT_BACKENDS`). The spawn
ceiling, Shared Crew admission, the OS sandbox, the task's allowlist, work dir and grant and
the hook gate all hold as they do on KAS.
"""

from __future__ import annotations

from typing import Any

from kiro_crew.agent_sdk.backends import ACP_BACKEND_CLAUDE

#: The model id prefix of a seat; ``:`` keeps it apart from every provider's own ids.
SEAT_PREFIX = "seat:"

#: The engines a seat may run on: each one asks before every call of a read-only session.
SEAT_BACKENDS = frozenset({ACP_BACKEND_CLAUDE})


def seat_of(model: object) -> str:
    """The seat *model* names, or ``""`` for an ordinary model id."""
    if not isinstance(model, str) or not model.startswith(SEAT_PREFIX):
        return ""
    return model.removeprefix(SEAT_PREFIX)


def available_seats() -> dict[str, str]:
    """``{agent name: backend}``, one shared agent per engine in ``SEAT_BACKENDS``. Blocking.

    A Bot is never offered: its seat carries its own memory and identity.
    """
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.platform.context import current_context

    policy = getattr(current_context().providers, "agent_runtime_policy", None)
    if not callable(policy):
        return {}
    seats: dict[str, str] = {}
    engines: set[str] = set()
    for name, agent in KiroCrewConfig.load().agents.items():
        if agent.member_id or agent.source != "kirocrew" or agent.kiro_agent != name:
            continue
        runtime = policy(name) or {}
        engine, backend = str(runtime.get("engine") or ""), str(runtime.get("backend") or "")
        if engine and engine not in engines and backend in SEAT_BACKENDS:
            engines.add(engine)
            seats[name] = backend
    return seats


def with_seat_rows(rows: Any) -> Any:
    """The model list *rows* with a row per seat after it; anything but a list as it is."""
    if not isinstance(rows, list):
        return rows
    return rows + [
        {"model_id": f"{SEAT_PREFIX}{name}", "model_name": f"{backend or name} ({name})"}
        for name, backend in available_seats().items()
    ]


__all__ = ["SEAT_BACKENDS", "SEAT_PREFIX", "available_seats", "seat_of", "with_seat_rows"]
