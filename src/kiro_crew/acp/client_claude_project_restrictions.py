"""Which rules a project's own Claude settings file restricts a session with.

The exclusion leaves a project tier out and carries that file's ``permissions.deny``
and ``permissions.ask`` rules inline (``client_claude_session``); this reads them.
"""

from __future__ import annotations

import json
from pathlib import Path

from kiro_crew.acp.claude_settings_sources import read_claude_settings_bytes
from kiro_crew.agent_sdk.claude_project_settings_gate import permission_restrictions
from kiro_crew.user_json import loads_user_json

#: Project settings keys that RESTRICT a session but cannot be carried inline:
#: a ``PreToolUse`` hook can also return ``allow``, and ``sandbox`` carries
#: ``autoAllowBashIfSandboxed``, so either would reopen a pre-approval channel.
#: A project file that sets one keeps its tiers loaded and the array withheld.
_CLAUDE_PROJECT_UNCARRIED_GUARD_KEYS: tuple[str, ...] = ("hooks", "sandbox")


#: Project hook events that ride inline when the project tiers are left out. A
#: ``SessionStart`` hook only adds context: it cannot return a permission decision,
#: so carrying it opens no pre-approval channel. A file whose ``hooks`` names any
#: other event still withholds the array.
_CLAUDE_CARRIED_HOOK_EVENTS: frozenset[str] = frozenset({"SessionStart"})
#: The ``kind`` of a carried hook in the ``(kind, rule)`` pairs; the rule is the
#: event's hook list as canonical JSON, so the pre-prompt re-read compares it exactly.
_CLAUDE_CARRIED_HOOK_KIND = "hook"


def _project_settings_restrictions(path: Path) -> list[tuple[str, str]] | None:
    """The ``(kind, rule)`` pairs a project settings file restricts with.

    ``kind`` is a key of :data:`_CLAUDE_CARRIED_PERMISSION_KEYS`: a
    ``permissions.deny`` rule refuses a call, a ``permissions.ask`` rule forces
    a prompt even where an allow would pre-approve it.

    Read only so the exclusion can carry them inline; nothing else in the file is
    used, and the file is never written. ``[]`` for an absent file, one with no
    such rules, or one whose content claude itself could not take rules from
    (not JSON, not an object, a ``permissions``, ``deny`` or ``ask`` of the
    wrong type): carrying nothing from it drops nothing the CLI would have enforced.
    ``None`` -- the caller then withholds the array -- when the bytes cannot be
    examined at all (a link, a non-regular or oversized file, a read error, or
    JSON nested too deeply for this parser), when the file sets ``sandbox``, or
    when its ``hooks`` name an event outside :data:`_CLAUDE_CARRIED_HOOK_EVENTS`:
    leaving the tier out would drop what those enforce. Hooks for the carried
    events come back as :data:`_CLAUDE_CARRIED_HOOK_KIND` pairs, one per event.

    Read through :func:`~kiro_crew.acp.claude_settings_sources.read_claude_settings_bytes`:
    the path is attacker-influenced, so links are refused and the read is bounded
    and non-blocking. A file that changes after this read can only
    have GAINED a rule Crew did not carry; it can never add an allow, because the
    tier still does not load.
    """
    try:
        raw = read_claude_settings_bytes(path, follow_links=False)
    except FileNotFoundError:
        return []
    if raw is None:
        return None
    try:
        # A hand-edited settings file may carry a leading UTF-8 byte-order mark,
        # and its rules must still be carried.
        data = loads_user_json(raw.decode("utf-8"))
    except ValueError:
        return []
    except RecursionError:
        # Valid JSON nested past Python's parser depth: claude's own parser may
        # still take deny rules from it, so it cannot be read as having none.
        return None
    found: list[tuple[str, str]] = []
    if isinstance(data, dict) and data.get("sandbox"):
        return None
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if hooks:
        if not isinstance(hooks, dict) or not set(hooks) <= _CLAUDE_CARRIED_HOOK_EVENTS:
            return None
        found.extend(
            (_CLAUDE_CARRIED_HOOK_KIND, json.dumps({event: entries}, sort_keys=True))
            for event, entries in sorted(hooks.items())
        )
    found.extend(
        permission_restrictions(data.get("permissions") if isinstance(data, dict) else None)
    )
    return found
