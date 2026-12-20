"""``spawn.route`` -- which model tier should run a sub-agent brief?

A sub-agent runs on the per-spawn ``model`` pin, else ``agent.role_models['subagent']``,
else the seat's own default: one model for every brief the seat is handed, whether
it is a read-only inventory or a cross-cutting feature. This point asks the oracle,
for a spawn that names NO model, which of the owner's configured tiers for the
child's vendor should run it, and records why on the child's card.

The unit is a (vendor, model tier) candidate: the tiers are derived from the
models each vendor's adapter ADVERTISES, sorted by the operator's family rule
(:data:`FAMILY_TIERS` -- top fable/astra/pro, large opus/sol/pro/neon, small
sonnet/terra/flash/hydrogen/neon, mini haiku/luna/flash), and
``decisions.spawn_route`` may override a tier with explicit ids.

A candidate of another vendor carries the ``backend`` that runs it --
a companion execution seat (``execution_seats.declared_execution_seats``) or a
native ACP backend -- and the child keeps the parent's crew and memory identity,
because an execution seat changes the transport, not the memory owner (fork
PR #79). The local fleet is offered as its router roles ``subagent`` (CPU) and
``agent`` (GPU). DeepSeek seats are metered, so DeepSeek is offered only to a
DeepSeek parent, never as a silent switch. Each vendor's headroom
(:mod:`kiro_crew.vendor_limits`) rides in the state so the oracle can skip a
vendor that is out or low.

Never behind the caller's back
------------------------------
A per-spawn ``model`` is the parent's answer to this question and is never
overridden. A per-spawn backend, execution seat, or vendor-specific agent pins
the vendor. An inherited backend is the fallback when routing makes no
selection. No model id is hardcoded (``model-selection.md``): a candidate is
always an id the adapter advertised to this account, or one the owner pinned. The
point runs only with the Decisions keystone consented, like every other point.

Everything is a refusal back to the seat's own model
----------------------------------------------------
:func:`routed_spawn` returns ``None`` for: the seam is off, the session is not
sampled, no candidate is configured for the child's vendor, the answer is outside
the offered candidates, the transport failed, or the budget expired.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from kiro_crew import decisions as core
from kiro_crew.decisions.types import Answer, Choice, Question
from kiro_crew.decisions.vendors import identify_vendor, routing_vendors

logger = logging.getLogger(__name__)

POINT = "spawn.route"
QUESTION_ID = "spawn"
INHERITED_BACKEND = "inherited_backend"
INHERITED_BACKEND_ERROR = "inherited_backend_unavailable"

#: The vendors a seat name can carry and the tiers the owner may pin per vendor.
VENDORS: tuple[str, ...] = ("claude", "codex", "deepseek", "local", "antigravity")
#: Rungs, hardest first: ``top`` is the frontier supervisor (orchestration, long-horizon
#: builds), ``mini`` the cheapest bounded worker.
TIERS: tuple[str, ...] = ("top", "large", "small", "mini")

#: Characters of the brief sent with the question -- the bound ``skills.select``
#: and ``model.route`` apply to a message, and a brief is a message to the child.
MAX_BRIEF_CHARS = 2000

# "try again at 4:46 PM."  /  "try again at Sep 24th, 2026 12:03 AM."  (local wall clock)
_AT_CLOCK = re.compile(r"try again at (\d{1,2}):(\d{2}) ?(AM|PM)", re.I)
_AT_DATE = re.compile(
    r"try again at ([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th)?, (\d{4}) (\d{1,2}):(\d{2}) ?(AM|PM)",
    re.I,
)
# Antigravity: "Individual quota reached. ... Resets in 1h30m18s."
_RESETS_IN = re.compile(r"Resets? in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", re.I)
_MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


def _vendor_of_name(agent: str, model: str = "") -> str:
    """Resolve a vendor from the seat or backend name, then the model ID."""
    specs = routing_vendors()
    if specs is not None:
        return identify_vendor(specs, agent or "", model or "")
    a = (agent or "").lower()
    for v in ("codex", "deepseek", "antigravity", "local", "claude"):
        if v in a:
            return v
    m = (model or "").lower()
    if m.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "codex"
    if m.startswith(("claude", "fable", "opus", "sonnet", "haiku")):
        return "claude"
    if m.startswith("deepseek"):
        return "deepseek"
    if m.startswith("gemini"):
        return "antigravity"
    return ""


def vendor_of_seat(agent: str, model: str = "") -> str:
    """Resolve a seat vendor, returning an empty string when unknown."""
    return _vendor_of_name(agent, model) or _vendor_of_runtime_policy(agent)


def served_vendor(
    *,
    runtime_agent: str = "",
    provider: str = "",
    model: str = "",
    agent: str = "",
    policy: bool = True,
) -> str:
    """The vendor that actually served a run: execution seat, then provider, then model, then seat.

    The template seat (``agent``) is the weakest witness: 2026-11-20 run
    521d4974 ran the ``crew-claude`` template on the ``crew-antigravity`` seat
    (``runtime_agent``) and was read as Claude. ``provider`` counts only when it
    names a vendor (``acp`` does not). *policy* lets a seat that names no vendor
    fall to the engine map; a bulk scan turns it off (one config load per row).
    """
    if runtime_agent:
        v = _vendor_of_name(runtime_agent) or (
            _vendor_of_runtime_policy(runtime_agent) if policy else ""
        )
        if v:
            return v
    v = _vendor_of_name(provider) or _vendor_of_name("", model) or _vendor_of_name(agent)
    if v:
        return v
    return _vendor_of_runtime_policy(agent) if policy else ""


def _vendor_of_runtime_policy(agent: str) -> str:
    """The vendor the companion's engine map runs *agent* on (``agent_runtime_policy``); ``""`` unknown.

    A crewmate seat (``derrick``) names no vendor and a cold parent reports no
    model, so the operator's engine row is the remaining witness.
    """
    if not agent:
        return ""
    try:
        from kiro_crew.config import KiroCrewConfig
        from kiro_crew.platform.context import current_context

        lookup = getattr(current_context().providers, "agent_runtime_policy", None)
        if not callable(lookup):
            return ""
        binding = KiroCrewConfig.load().agents.get(agent)
        identity = getattr(binding, "kiro_agent", "") or agent
        policy = lookup(identity)
    except Exception:
        return ""
    if not isinstance(policy, dict):
        return ""
    specs = routing_vendors()
    if specs is not None:
        declared = policy.get("vendor")
        if isinstance(declared, str) and any(spec.id == declared for spec in specs):
            return declared
        return identify_vendor(specs, str(policy.get("backend") or ""))
    if str(policy.get("engine") or "").startswith("local"):
        return "local"
    backend = str(policy.get("backend") or "")
    if backend.startswith("antigravity"):
        return "antigravity"
    return backend if backend in ("claude", "codex", "deepseek") else ""


def _to_24h(h: int, m: int, ampm: str) -> tuple[int, int]:
    return h % 12 + (12 if ampm.upper() == "PM" else 0), m


def resets_in(detail: str, base: float) -> float | None:
    """*base* plus a relative ``Resets in 2h23m58s``, or ``None`` when *detail* names none."""
    m = _RESETS_IN.search(detail)
    if not (m and any(m.groups())):
        return None
    h, mi, se = (int(x or 0) for x in m.groups())
    return base + h * 3600 + mi * 60 + se


def reset_time(detail: str, died: float, window_s: int) -> float:
    """When the error says the vendor is back: a named date, a named clock (today, else
    tomorrow), a relative ``Resets in``, else died+window."""
    m = _AT_DATE.search(detail)
    if m:
        mon, day, year, h, mi, ampm = m.groups()
        h, mi = _to_24h(int(h), int(mi), ampm)
        return (
            _dt.datetime(int(year), _MONTHS[mon.title()], int(day), h, mi).astimezone().timestamp()
        )
    m = _AT_CLOCK.search(detail)
    if m:
        h, mi = _to_24h(int(m.group(1)), int(m.group(2)), m.group(3))
        t = (
            _dt.datetime.fromtimestamp(died)
            .astimezone()
            .replace(hour=h, minute=mi, second=0, microsecond=0)
        )
        if t.timestamp() < died - 60:
            t += _dt.timedelta(days=1)
        return t.timestamp()
    rel = resets_in(detail, died)
    if rel is not None:
        return rel
    return died + window_s


def tier_map(config: Any | None = None) -> dict[str, dict[str, list[str]]]:
    """``decisions.spawn_route`` as ``{vendor: {tier: [model ids]}}``. Never raises; unreadable reads as empty."""
    try:
        from kiro_crew.decisions.gate import _decisions_config

        raw = getattr(_decisions_config(config), "spawn_route", None)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    specs = routing_vendors()
    vendor_ids = VENDORS if specs is None else tuple(spec.id for spec in specs)
    out: dict[str, dict[str, list[str]]] = {}
    for vendor, tiers in raw.items():
        if vendor not in vendor_ids or not isinstance(tiers, dict):
            continue
        out[vendor] = {}
        for tier in TIERS:
            ids = tiers.get(tier)
            if isinstance(ids, str):
                ids = [ids]
            out[vendor][tier] = [
                str(i).strip() for i in (ids or []) if isinstance(i, str) and str(i).strip()
            ]
    return out


#: The provider namespace each vendor's adapter advertises its models under
#: (``model_registry.advertised_models``), i.e. ``provider_models.json``.
ADVERTISED_NAMESPACE: dict[str, str] = {
    "claude": "claude_code",
    "codex": "codex",
    "deepseek": "deepseek",
    "antigravity": "antigravity",
}

#: Which model FAMILIES are each tier, per vendor -- the operator's taxonomy
#: (POLICY.md "Spawn routing policy"), not model ids: the ids come from what the
#: adapter advertises, so a new version of a family is picked up with no edit.
#: Order within a tier is preference: the cheaper frontier model first.
FAMILY_TIERS: dict[str, dict[str, tuple[str, ...]]] = {
    "claude": {"top": ("fable",), "large": ("opus",), "small": ("sonnet",), "mini": ("haiku",)},
    "codex": {"top": ("astra",), "large": ("sol",), "small": ("terra",), "mini": ("luna",)},
    "deepseek": {"top": ("pro",), "large": ("pro",), "small": ("flash",), "mini": ("flash",)},
    # Owner fit, corrected 2026-11-27 (operator): Hydrogen low for lookups and
    # small edits (mini, ``-low``; Flash leaves agy 2026-11-30), Hydrogen medium
    # for reads and traces (small), Hydrogen high for bounded builds and Neon
    # high to step up or plan (large, ``-high``); Neon medium is the small
    # step-up. Carbon high (top) is for deep traces and risky reviews only: it
    # spends more tokens by design, so the decision server never builds on it.
    # Helium leads Hydrogen at the same price for builds and reads;
    # Hydrogen stays behind it, and keeps mini: Helium invents more at low effort.
    # Claude ids agy also serves are still Anthropic and match no family here.
    "antigravity": {
        "top": ("carbon",),
        "large": ("helium", "hydrogen", "neon"),
        "small": ("helium", "hydrogen", "neon"),
        "mini": ("hydrogen",),
    },
}

#: Families never offered for a vendor, whatever the adapter advertises or the
#: owner pins: Argon (operator, 2026-11-20) and Gemini 3.8 Flash (leaves agy
#: 2026-11-30; dropped now so no route can still name it).
DROPPED_FAMILIES: dict[str, tuple[str, ...]] = {"antigravity": ("argon", "flash")}


def _dropped(vendor: str, model_id: str) -> bool:
    if vendor == "codex" and model_id.lower().endswith("[persistent]"):
        return True
    # Minimal effort trades accuracy for latency, which no spawned run needs.
    if vendor == "antigravity" and model_id.lower().endswith("-minimal"):
        return True
    fams = DROPPED_FAMILIES.get(vendor)
    return fams is not None and _family_rank(model_id, fams) is not None


#: Families offered only while no candidate of the families beside them is left
#: for that vendor. Carbon spends more tokens by design and shares the Gemini
#: quota, so it stays behind Neon (operator, 2026-11-27); which kinds may use it
#: is the decision server's ``CARBON_KINDS`` gate.
GATED_FAMILIES: dict[str, dict[str, tuple[str, ...]]] = {"antigravity": {"carbon": ("neon",)}}


def _is_family(c: Mapping[str, str], vendor: str, families: tuple[str, ...]) -> bool:
    return c.get("vendor") == vendor and _family_rank(c.get("model", ""), families) is not None


def withhold_gated(cands: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """*cands* minus each gated family whose required families still have a candidate."""
    kept = [dict(c) for c in cands]
    for vendor, gates in GATED_FAMILIES.items():
        for family, needs in gates.items():
            if any(_is_family(c, vendor, needs) for c in kept):
                kept = [c for c in kept if not _is_family(c, vendor, (family,))]
    return kept


def without_gated(cands: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """*cands* minus every gated family: a pick no oracle made never lands on one."""
    gated = [(vendor, (family,)) for vendor, gates in GATED_FAMILIES.items() for family in gates]
    return [dict(c) for c in cands if not any(_is_family(c, v, f) for v, f in gated)]


#: What a vendor's unpinned spawn runs when the route makes no pick (no
#: candidates, no answer, an error). Without it the seat's own default would
#: apply, which for Antigravity is whatever agy last selected, Carbon included.
VENDOR_DEFAULT_MODEL: dict[str, tuple[str, str]] = {
    "antigravity": ("small", "gemini-4-hydrogen-medium"),
}


def default_route(vendor: str, why: str, *, started: float | None = None) -> dict[str, Any] | None:
    """The logged no-pick route for *vendor*, or ``None`` when it has no default."""
    entry = VENDOR_DEFAULT_MODEL.get(vendor)
    if entry is None:
        return None
    tier, model = entry
    route_id = uuid.uuid4().hex[:16]
    logger.info("spawn.route %s: no pick (%s); %s default %s", route_id, why, vendor, model)
    return {
        "route_id": route_id,
        "model": model,
        "effort": "",
        "tier": tier,
        "vendor": vendor,
        "backend": "",
        "runtime_agent": "",
        "native_backend": "",
        "p": None,
        "reason": f"no route pick ({why}); {vendor} default",
        "default": True,
        "vendor_out": False,
        "vendor_until": None,
        "limit": "",
        "low": [],
        "out": [],
        "latency_ms": int((time.monotonic() - started) * 1000) if started is not None else 0,
        "trim": [],
        "trim_budget": 0,
        "too_big": [],
    }


#: How a vendor spells a reasoning effort on an id: ``gpt-5.6-sol[high]`` (bracket)
#: or ``gemini-4-hydrogen-medium`` (dash). Unlisted vendors use brackets.
EFFORT_STYLE: dict[str, str] = {"antigravity": "dash"}

#: The router roles the local fleet is offered as (``/fleet/status`` ``roles``):
#: ``subagent`` is the CPU lane, ``agent`` the GPU lane.
LOCAL_ROLES: tuple[str, ...] = ("subagent", "agent")

#: The smallest local window a spawned run is ever offered (delegation rule 4:
#: builds never go to the CPU lane). Every spawn is a tooled agent run, and a
#: Claude Code tool worker's harness alone is ~51k tokens, so a 32k lane such
#: as ``subagent`` (the CPU lane) can never carry one: it was picked when every
#: cloud vendor was out (2026-11-26) and each run hung on the single slot. A
#: local role with an unknown window is not offered either.
MIN_LOCAL_SPAWN_CTX = 65536

#: Vendors offered to a parent of ANOTHER vendor. DeepSeek is metered (AGENTS.md:
#: a metered seat is only ever an explicitly named row), so it is never switched to.
CROSS_VENDORS: tuple[str, ...] = ("claude", "codex", "antigravity", "local")


def _cross_vendors() -> tuple[str, ...]:
    specs = routing_vendors()
    if specs is None:
        return CROSS_VENDORS
    return tuple(spec.id for spec in specs if not spec.metered)


#: Codex advertises one id per reasoning effort (``gpt-5.6-sol[high]``); the
#: effort a tier runs at when the adapter offers no bare id.
TIER_EFFORT = {"top": "high", "large": "high", "small": "medium", "mini": "medium"}
#: A vendor's own tier effort where it differs: Antigravity's mini is Hydrogen low.
VENDOR_TIER_EFFORT: dict[str, dict[str, str]] = {"antigravity": {"mini": "low"}}

_EFFORT_SUFFIX = re.compile(r"\[(low|medium|high|xhigh|max|ultra|persistent)\]$")
_DASH_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
_EXCLUDE = re.compile(r"vision|exp\b|-exp|preview|orchestrator", re.I)


def _family_rank(model_id: str, families: tuple[str, ...]) -> int | None:
    low = model_id.lower()
    for i, fam in enumerate(families):
        if re.search(rf"(^|[^a-z]){re.escape(fam)}([^a-z]|$)", low):
            return i
    return None


def advertised_tiers(vendor: str, advertised: list[str] | None = None) -> dict[str, list[str]]:
    """``{large: [ids], small: [ids]}`` for *vendor* from its adapter's advertised list.

    An id is in a tier when its name carries one of the tier's families; ids that
    name none (``default``, ``agent``, an older ``gpt-5.5``) and experimental
    variants are left out. Per model, one id: the bare id when advertised, else the
    tier's effort variant. Never raises; a cold cache reads as empty.
    """
    families = FAMILY_TIERS.get(vendor)
    if not families:
        return {}
    if advertised is None:
        try:
            from kiro_crew import model_registry

            advertised = model_registry.advertised_models(ADVERTISED_NAMESPACE[vendor])
        except Exception:
            logger.debug("spawn.route: advertised models unreadable", exc_info=True)
            return {}
        if not advertised and vendor == "antigravity":
            advertised = antigravity_advertised()
    dash = EFFORT_STYLE.get(vendor) == "dash"
    suffix = _DASH_EFFORT_SUFFIX if dash else _EFFORT_SUFFIX
    out: dict[str, list[str]] = {}
    for tier, fams in families.items():
        by_model: dict[str, list[str]] = {}
        ranks: dict[str, int] = {}
        for mid in advertised or []:
            if not isinstance(mid, str) or _EXCLUDE.search(mid) or _dropped(vendor, mid):
                continue
            rank = _family_rank(mid, fams)
            if rank is None:
                continue
            base = suffix.sub("", mid)
            by_model.setdefault(base, []).append(mid)
            ranks[base] = min(ranks.get(base, rank), rank)
        picked = []
        for base in sorted(by_model, key=lambda b: ranks[b]):
            ids = by_model[base]
            if base in ids:
                picked.append(base)
            else:
                effort = VENDOR_TIER_EFFORT.get(vendor, {}).get(tier) or TIER_EFFORT[tier]
                want = f"{base}-{effort}" if dash else f"{base}[{effort}]"
                picked.append(want if want in ids else ids[0])
        out[tier] = picked
    return out


#: How long one ``agy models`` answer is reused, and how long a failed one is.
AGY_MODELS_TTL_S = 3600
AGY_MODELS_RETRY_S = 300
AGY_MODELS_TIMEOUT_S = 20
_agy_models_cache: tuple[float, list[str]] | None = None
_AGY_ID = re.compile(r"[a-z0-9][a-z0-9.\-]*")


def antigravity_advertised(now: float | None = None) -> list[str]:
    """The ids the signed-in Antigravity account serves. Never raises; ``[]`` unknown.

    The companion discovers them per session (``agy models``) and keeps them in
    memory, so nothing on disk lists them. Read in order: the quota file the
    companion writes (its ``models`` keys), else one ``agy models`` run, cached.
    """
    global _agy_models_cache
    now = time.time() if now is None else now
    try:
        from kiro_crew import vendor_limits

        quota = vendor_limits.antigravity_health(now=now)
    except Exception:
        quota = {}
    if quota.get("per_model"):
        return list(quota["per_model"])
    if _agy_models_cache is not None:
        at, ids = _agy_models_cache
        if now - at < (AGY_MODELS_TTL_S if ids else AGY_MODELS_RETRY_S):
            return list(ids)
    ids = _run_agy_models()
    _agy_models_cache = (now, ids)
    return list(ids)


def _run_agy_models() -> list[str]:
    import os
    import shutil
    import subprocess

    from kiro_crew.sandbox import SandboxUnavailableError
    from kiro_crew.sandbox_spawn import sandboxed_spawn_argv

    command = (
        os.environ.get("ANTIGRAVITY_CLI")
        or shutil.which("agy")
        or str(Path.home() / ".local" / "bin" / "agy")
    )
    if not Path(command).is_file():
        return []
    cleanup: str | None = None
    try:
        argv, env, cleanup = sandboxed_spawn_argv([command, "models"], strip_python_env=True)
        done = subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=AGY_MODELS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, SandboxUnavailableError):
        logger.debug("spawn.route: agy models failed", exc_info=True)
        return []
    finally:
        if cleanup is not None:
            try:
                Path(cleanup).unlink(missing_ok=True)
            except OSError:
                logger.debug("spawn.route: agy models sandbox cleanup failed", exc_info=True)
    if done.returncode != 0:
        return []
    ids: list[str] = []
    for line in done.stdout.splitlines():
        head = line.split("\t", 1)[0].strip()
        if "\t" in line and _AGY_ID.fullmatch(head) and head not in ids:
            ids.append(head)
    return ids


def effective_tiers(vendor: str, config: Any | None = None) -> dict[str, list[str]]:
    """The owner's ``decisions.spawn_route`` pins for *vendor* where set, else the advertised tiers.

    Per TIER: a tier the owner pinned uses the pins, an unpinned tier falls back to
    what the adapter advertises, so a partial override does not blank the rest.
    """
    pinned = tier_map(config).get(vendor, {})
    derived = advertised_tiers(vendor)
    return {
        tier: [m for m in (pinned.get(tier) or derived.get(tier) or []) if not _dropped(vendor, m)]
        for tier in TIERS
    }


def candidates_for(
    vendor: str, mapping: Mapping[str, Mapping[str, list[str]]], backend: str = ""
) -> list[dict[str, str]]:
    """The offered options: one per pinned model id of *vendor*, keyed ``vendor/tier/i``.

    *backend* is what runs them: ``""`` for the parent's own seat.
    """
    out = []
    for tier in TIERS:
        for i, model in enumerate(mapping.get(vendor, {}).get(tier, [])):
            out.append(
                {
                    "key": f"{vendor}/{tier}/{i}",
                    "vendor": vendor,
                    "tier": tier,
                    "model": model,
                    "backend": backend,
                }
            )
    return out


def _advertised_max_variants(cands: list[dict[str, str]], config: Any) -> list[dict[str, str]]:
    """Offer named variants separately so each original rung keeps its default."""
    codex = [c for c in cands if c["vendor"] == "codex"]
    if not codex:
        return []
    from kiro_crew import model_registry

    pinned = tier_map(config).get("codex", {})
    advertised = set(model_registry.advertised_models(ADVERTISED_NAMESPACE["codex"]))
    variants = []
    for c in codex:
        model = _EFFORT_SUFFIX.sub("", c["model"]) + "[max]"
        if not pinned.get(c["tier"]) and model != c["model"] and model in advertised:
            variants.append(
                {**c, "key": f"{c['key']}-max", "model": model, "default_for": c["key"]}
            )
    return variants


#: The effort a routed DeepSeek child runs at. dsh's effort rides the session
#: (``reasoning_effort`` config option), not the model id, so the candidate names
#: it and the run applies it when the caller set none. Two variants are offered
#: beside it, and the router takes one only for the work it suits (operator
#: table, 2026-11-27): ``low`` on the Flash rungs for mechanical jobs whose steps
#: the brief spells out, ``max`` on the Pro rungs for deep and risky work. Max is
#: opted into: every 900 s stall seen on 2026-11-26/27 was Pro at max.
DEEPSEEK_ROUTED_EFFORT = "high"
DEEPSEEK_EFFORT_VARIANTS = {"max": frozenset({"top", "large"}), "low": frozenset({"mini", "small"})}


def _deepseek_effort_variants(cands: list[dict[str, str]]) -> list[dict[str, str]]:
    """Name an effort on each DeepSeek candidate; add the rung's ``low``/``max`` variants.

    Mutates the DeepSeek candidates in *cands* (they gain ``effort``) and returns
    the variants, keyed ``<key>-<effort>`` with ``default_for`` the base key, the
    way Codex's ``[max]`` ids are offered.
    """
    variants = []
    for c in cands:
        if c.get("vendor") != "deepseek" or c.get("default_for"):
            continue
        c["effort"] = DEEPSEEK_ROUTED_EFFORT
        for effort, tiers in DEEPSEEK_EFFORT_VARIANTS.items():
            if c.get("tier") in tiers:
                variants.append(
                    {**c, "key": f"{c['key']}-{effort}", "effort": effort, "default_for": c["key"]}
                )
    return variants


def local_candidates(backends: Mapping[str, Mapping[str, str]]) -> list[dict[str, str]]:
    """The local fleet as its router roles, one per role that has a backend (``local/<role>``)."""
    out = []
    for role in LOCAL_ROLES:
        spec = backends.get(f"local/{role}")
        if spec is None:
            continue
        out.append(
            {
                "key": f"local/{role}/0",
                "vendor": "local",
                "tier": role,
                "model": role,
                "backend": spec["backend"],
            }
        )
    return out


def _local_role_of_seat(seat_id: str) -> str:
    """The router role an execution seat of the local fleet serves: a background lane is ``subagent``."""
    low = seat_id.lower()
    return "subagent" if ("background" in low or low.endswith("-bg")) else "agent"


def route_backends(parent_vendor: str, cfg: Any | None = None) -> dict[str, dict[str, Any]]:
    """What runs a child of each OTHER vendor, keyed by vendor (``local/<role>`` for the fleet).

    Each value is ``{backend, runtime_agent, native}``: ``backend`` is the id
    ``spawn_run(backend=...)`` accepts; a companion execution seat sets
    ``runtime_agent`` (its template alias), a native ACP backend sets ``native``
    (the backend id the factory takes). An execution seat wins over a native
    backend for the same vendor: it carries the operator's engine row (its
    environment and account), the native backend does not. The parent's own
    vendor is ``backend == ""``. Never raises; an unreadable source offers less.
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        from kiro_crew.execution_seats import declared_execution_seats

        seats = declared_execution_seats(cfg)
    except Exception:
        logger.debug("spawn.route: execution seats unreadable", exc_info=True)
        seats = {}
    vendors = _cross_vendors()
    for seat_id, seat in sorted(seats.items()):
        vendor = (
            seat.get("vendor") or vendor_of_seat(seat_id) or vendor_of_seat(seat["runtime_agent"])
        )
        if seat.get("metered") or vendor not in vendors or vendor == parent_vendor:
            continue
        role = seat.get("role") or _local_role_of_seat(seat_id)
        key = f"local/{role}" if vendor == "local" else vendor
        out.setdefault(
            key,
            {
                "backend": seat_id,
                "runtime_agent": seat["runtime_agent"],
                "native": "",
                **{field: seat[field] for field in ("ctx", "overhead_tokens") if field in seat},
            },
        )
    try:
        from kiro_crew.acp_backends import POLICY_ID_BY_BACKEND, selectable_backend_values

        selectable = set(selectable_backend_values())
        native = {b: name for b, name in POLICY_ID_BY_BACKEND.items() if b in selectable}
    except Exception:
        logger.debug("spawn.route: native backends unreadable", exc_info=True)
        native = {}
    specs = routing_vendors()
    native_vendors = (
        {vendor: vendor for vendor in ("claude", "codex")}
        if specs is None
        else {spec.id: spec.native_backend for spec in specs if not spec.metered}
    )
    for vendor, backend in native_vendors.items():
        if vendor == parent_vendor or vendor in out or backend not in native:
            continue
        out[vendor] = {"backend": native[backend], "runtime_agent": "", "native": backend}
    return out


def all_candidates(
    parent_vendor: str,
    config: Any | None = None,
    *,
    cross_vendor: bool = True,
    backends: Mapping[str, Mapping[str, str]] | None = None,
) -> list[dict[str, str]]:
    """The parent's vendor's tiers on its own seat, then every other runnable vendor's.

    Without *cross_vendor*, only the starting transport's vendor is offered.
    A local default is offered its available roles.
    """
    cands: list[dict[str, str]] = []
    if parent_vendor == "local":
        cands += local_candidates({f"local/{r}": {"backend": ""} for r in LOCAL_ROLES})
    else:
        cands += candidates_for(
            parent_vendor, {parent_vendor: effective_tiers(parent_vendor, config)}
        )
    if not cross_vendor:
        return cands
    if backends is None:
        backends = route_backends(parent_vendor)
    for vendor in _cross_vendors():
        if vendor == parent_vendor:
            continue
        if vendor == "local":
            cands += local_candidates(backends)
            continue
        spec = backends.get(vendor)
        if spec is None:
            continue
        cands += candidates_for(
            vendor, {vendor: effective_tiers(vendor, config)}, backend=spec["backend"]
        )
    return cands


#: How long the limit readings (files, the fleet router) are reused.
LIMITS_CACHE_S = 30
_limits_cache: tuple[float, tuple[str, ...], dict[str, dict[str, Any]]] | None = None


def invalidate_vendor_state() -> None:
    """Force the next route to read vendor headroom again."""
    global _limits_cache
    _limits_cache = None


def limit_health(
    antigravity_models: Sequence[str] = (), now: float | None = None
) -> dict[str, dict[str, Any]]:
    """Per vendor, its headroom reading (:mod:`kiro_crew.vendor_limits`); unknown vendors absent."""
    global _limits_cache
    now = time.time() if now is None else now
    key = tuple(antigravity_models)
    if (
        _limits_cache is not None
        and _limits_cache[1] == key
        and now - _limits_cache[0] < LIMITS_CACHE_S
    ):
        return _limits_cache[2]
    from kiro_crew import vendor_limits as vl

    out: dict[str, dict[str, Any]] = {}
    for vendor, read in (
        ("claude", lambda: vl.claude_health(now)),
        ("codex", vl.codex_health),
        ("antigravity", lambda: vl.antigravity_health(list(key), now=now)),
        ("local", vl.local_health),
    ):
        try:
            state = read()
        except Exception:
            logger.debug("spawn.route: %s limits unreadable", vendor, exc_info=True)
            state = {}
        if state:
            out[vendor] = state
    _limits_cache = (now, key, out)
    return out


def _routing_health(limits: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Copy current vendor readings and expose the reset for exhausted vendors."""
    return {
        vendor: {
            **reading,
            "out": bool(reading.get("out")),
            "until": reading.get("resets_at") if reading.get("out") else None,
        }
        for vendor, reading in limits.items()
    }


def questions(cands: list[dict[str, str]]) -> list[Question]:
    return [
        Choice(
            QUESTION_ID,
            "A parent agent is delegating this brief to a sub-agent. Which of the configured "
            "vendor model rungs should run it (a candidate with a backend runs on that vendor, "
            "keeping the parent's memory)? top = a supervisor that orchestrates other agents or "
            "long-horizon cross-cutting work; large = complex work; small = ordinary bounded work; "
            "mini = simple read-mostly work. Prefer a different model from the parent's for a review.",
            options=[c["key"] for c in cands],
        )
    ]


def build_state(
    brief: str,
    *,
    agent: str = "",
    vendor: str,
    parent_model: str,
    cands: list[dict[str, str]],
    health: Mapping[str, Mapping[str, Any]],
    has_check: bool = False,
    include_context: bool = True,
    estimate: Mapping[str, int] | None = None,
    limits: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    from kiro_crew import quota_rules
    from kiro_crew.subagent_manager.local_check import estimate_tokens

    return {
        "brief": (brief or "")[:MAX_BRIEF_CHARS],
        # Local-first gating inputs (fork, ``subagent_manager.local_check``): a
        # run with a machine check can be tried locally and falls through to
        # cloud when the check fails. ``estimate_tokens`` is per local router
        # role: the FULL brief plus that seat's measured first-request overhead,
        # to read against ``health.local.ctx`` for the same role.
        "has_check": bool(has_check),
        # *estimate* is the fitted figure (``fit_local``: after any context trim)
        # when the caller computed one.
        "estimate_tokens": (
            dict(estimate)
            if estimate is not None
            else estimate_tokens(brief or "", include_context=include_context)
        ),
        # the child's seat: a conductor/orchestrator agent is itself the orchestration cue
        "agent": agent or "",
        "parent_vendor": vendor,
        "parent_model": parent_model,
        "candidates": [dict(c) for c in cands],
        # A vendor with nothing known is absent (unknown -> usable); one with a
        # reading or an outage carries the contract's keys.
        "health": {
            v: {
                "out": bool(s.get("out")),
                "until": s.get("until"),
                "probe_after": s.get("probe_after"),
                **{k: s[k] for k in _HEALTH_KEYS if s.get(k) is not None},
            }
            for v, s in health.items()
            if s.get("out") or any(s.get(k) is not None for k in _HEALTH_KEYS)
        },
        # The one quota rule set (``quota_rules``, ``decisions.quota_limits``): the
        # decision server judges "low" and "out" with the same numbers KiroCrew did.
        "limits": dict(limits) if limits is not None else quota_rules.rules().as_state(),
    }


_HEALTH_KEYS = (
    "used_pct",
    "window",
    "resets_at",
    "per_model",
    "lanes",
    "ctx",
    "cpu_busy",
    "source",
    "as_of",
)


def read_choice(
    answers: Any, cands: list[dict[str, str]]
) -> tuple[dict[str, str] | None, float | None, Any]:
    """(candidate, p, provider note) for the answered key, or ``(None, None, None)``."""
    if not isinstance(answers, dict):
        return None, None, None
    answer = answers.get(QUESTION_ID)
    if not isinstance(answer, Answer):
        return None, None, None
    for c in cands:
        if c["key"] == answer.value:
            return c, answer.p, answer.note
    return None, None, None


def drop_quota_outs(
    cands: Sequence[Mapping[str, str]],
    outs: Mapping[str, Mapping[str, Any]],
    exclude_vendors: Sequence[str] = (),
) -> list[dict[str, str]]:
    """*cands* minus every candidate a live quota mark covers, and every excluded vendor.

    A quota mark is a run's own proof that the vendor (or, for Antigravity, the
    model's group) refused work until its reset, so it is a hard filter, not a
    hint for the oracle: an offered candidate that is known out would be
    picked and fail again.
    """
    excluded = set(exclude_vendors)
    kept: list[dict[str, str]] = []
    for c in cands:
        v = c.get("vendor", "")
        if v in excluded:
            continue
        mark = outs.get(v) or {}
        if mark.get("until"):
            continue
        models = mark.get("models") or {}
        if c.get("model", "") in models:
            continue
        # Claude model windows are keyed by family (``fable``), not by model id.
        if v == "claude" and models:
            from kiro_crew.vendor_limits import claude_model_family

            family = claude_model_family(c.get("model", ""))
            if family and family in models:
                continue
        kept.append(dict(c))
    return kept


def _apply_quota_outs(
    health: dict[str, dict[str, Any]], outs: Mapping[str, Mapping[str, Any]]
) -> None:
    """A whole-vendor quota mark reads as ``out`` until its reset in *health*."""
    for vendor, mark in outs.items():
        until = mark.get("until")
        if not until:
            continue
        state = health.setdefault(vendor, {"out": False, "until": None, "probe_after": None})
        state["out"] = True
        state["until"] = max(float(state.get("until") or 0), float(until))
        state["source"] = "quota_hit"


def _refusal(
    route_id: str,
    offered: Sequence[str],
    outs: Mapping[str, Mapping[str, Any]],
    exclude_vendors: Sequence[str],
    *,
    too_big: Sequence[str],
) -> dict[str, Any]:
    """The answer when candidates existed and every one was removed: ``{refused, route_id}``.

    ``refused`` names why each offered vendor dropped out (a live quota mark and
    its reset, an exclusion, or a local window too small), so the spawn fails at
    once with that reason instead of starting a session that cannot run. Logged.
    """
    why = []
    for vendor in offered:
        mark = outs.get(vendor) or {}
        if vendor in set(exclude_vendors):
            why.append(f"{vendor}: excluded")
        elif mark.get("until"):
            until = time.strftime("%m-%d %H:%M", time.localtime(float(mark["until"])))
            why.append(f"{vendor}: out of quota until {until}")
        elif vendor == "local" and too_big:
            why.append(f"local: window too small ({', '.join(sorted(set(too_big)))})")
        else:
            why.append(f"{vendor}: no usable candidate")
    reason = "no route: " + "; ".join(why) if why else "no route: no candidate"
    logger.warning("spawn.route %s: %s", route_id, reason)
    return {"route_id": route_id, "refused": reason}


async def routed_spawn(
    brief: str,
    *,
    agent: str,
    parent_model: str = "",
    session_key: str | None = None,
    config: Any | None = None,
    cross_vendor: bool = True,
    exclude_vendors: Sequence[str] = (),
    has_check: bool = False,
    context_groups: frozenset[str] | None = None,
    pinned_groups: frozenset[str] = frozenset(),
    start_vendor: str | None = None,
    execution: Any = None,
    allow_default_effort: bool = True,
    worker_code_mode: bool = False,
) -> dict[str, Any] | None:
    """The model -- and, for another vendor, the backend -- a model-less spawn should run on.

    ``None`` leaves the seat's default; a vendor in :data:`VENDOR_DEFAULT_MODEL`
    gets :func:`default_route` instead, so a no-pick never falls to whatever its
    seat last selected. ``{route_id, refused}`` means candidates
    existed and every one was removed (:func:`_refusal`): the spawn must fail with
    that reason rather than start. Otherwise ``{route_id, model, tier, vendor,
    backend, runtime_agent, native_backend, p, reason, vendor_out, vendor_until,
    limit, low, out, latency_ms, trim, trim_budget, too_big}``: ``backend`` is ``""``
    for the parent's own seat;
    for another vendor exactly one of ``runtime_agent`` (an execution seat's alias)
    and ``native_backend`` (a native ACP backend id) is set. ``reason`` is the
    provider's own one-line account when it sent one.

    A local candidate is fitted to its lane first (:func:`fit_local_candidates`):
    *context_groups* (the groups the run keeps, ``None`` = all) are trimmed
    memory-then-lessons to fit, never a group in *pinned_groups*; a candidate
    whose minimal set still does not fit is skipped (``too_big``). ``trim`` is
    what the chosen local candidate drops (empty for every cloud pick). Never
    raises except :class:`asyncio.CancelledError`.
    """
    started = time.monotonic()
    route_id = uuid.uuid4().hex[:16]
    vendor = start_vendor or ""
    try:
        if start_vendor is None:
            vendor = vendor_of_seat(agent) or vendor_of_seat("", parent_model)
        if not vendor and not cross_vendor:
            return None
        backends = {}
        if cross_vendor or vendor == "local":
            backends = await asyncio.to_thread(route_backends, "" if vendor == "local" else vendor)
            if execution is not None:
                backends = await asyncio.to_thread(_eligible_route_backends, backends, execution)
        cands = await asyncio.to_thread(
            all_candidates, vendor, config, cross_vendor=cross_vendor, backends=backends
        )
        from kiro_crew import vendor_limits as _vl

        if not cands:
            # Nothing to route between (no tiers pinned or advertised): the seat's
            # default stands, unless the vendor names its own.
            return default_route(vendor, "no candidates", started=started)
        outs = await asyncio.to_thread(_vl.quota_outs)
        offered = sorted({c["vendor"] for c in cands})
        cands = withhold_gated(drop_quota_outs(cands, outs, exclude_vendors))
        if not cands:
            return _refusal(route_id, offered, outs, exclude_vendors, too_big=[])
        ag_models = [c["model"] for c in cands if c["vendor"] == "antigravity"]
        limits = await asyncio.to_thread(limit_health, ag_models)
        health = _routing_health(limits)
        _apply_quota_outs(health, outs)
        cands, fits, too_big = fit_local_candidates(
            cands, brief, health, groups=context_groups, pinned=pinned_groups, backends=backends
        )
        if too_big:
            logger.info(
                "spawn.route %s: local roles not offered (window too small): %s", route_id, too_big
            )
        if not cands:
            return _refusal(route_id, offered, outs, exclude_vendors, too_big=too_big)
        if allow_default_effort:
            cands += await asyncio.to_thread(_advertised_max_variants, cands, config)
            cands += _deepseek_effort_variants(cands)
        state = build_state(
            brief,
            agent=agent,
            vendor=vendor,
            parent_model=parent_model,
            cands=cands,
            health=health,
            has_check=has_check,
            include_context=context_groups is None or bool(context_groups),
            estimate=_fitted_estimate(brief, fits, context_groups),
        )
        routing_questions = questions(cands)
        extra = {
            "route_id": route_id,
            "vendor": vendor,
            "vendor_out": bool(health.get(vendor, {}).get("out")),
            "vendors": sorted({c["vendor"] for c in cands}),
        }
        answers = None
        if worker_code_mode and any(c["vendor"] == "claude" for c in cands):
            from kiro_crew.config.live import snapshot
            from kiro_crew.decisions.gate import configured_endpoint
            from kiro_crew.decisions.local_models import is_loopback_endpoint

            decision_config = config if config is not None else snapshot()
            if decision_config is not None and is_loopback_endpoint(
                configured_endpoint(decision_config)
            ):
                answers = await core.decide(
                    POINT,
                    state,
                    [
                        *routing_questions,
                        Choice(
                            "code_mode",
                            "Will batching tools in Claude Code Mode help with this task?",
                            options=["standard", "code"],
                            criteria={
                                "standard": "Simple, uncertain, or interactive work, or work on untrusted inputs.",
                                "code": "Many repeated file operations, independent calls, or bulk data filtering.",
                            },
                        ),
                    ],
                    session_key=session_key,
                    config=decision_config,
                    extra=extra,
                    max_wait_s=2.0,
                )
        if answers is None:
            # Older local servers reject the extra question. Keep normal model routing.
            answers = await core.decide(
                POINT, state, routing_questions, session_key=session_key, config=config, extra=extra
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("spawn.route: keeping the seat's own model", exc_info=True)
        return default_route(vendor, "route error", started=started)
    chosen, p, reason = read_choice(answers, cands)
    if chosen is None:
        return default_route(vendor, "no answer", started=started)
    backend = chosen.get("backend") or ""
    spec: Mapping[str, str] = {}
    if backend:
        key = f"local/{chosen['tier']}" if chosen["vendor"] == "local" else chosen["vendor"]
        spec = backends.get(key) or {}
        if spec.get("backend") != backend:
            return default_route(vendor, "picked seat unavailable", started=started)
    vendor_state = health.get(chosen["vendor"], {})
    fit = fits.get(chosen["tier"]) if chosen["vendor"] == "local" else None
    code_mode = answers.get("code_mode") if worker_code_mode and answers else None
    return {
        "route_id": route_id,
        "model": chosen["model"],
        "effort": chosen.get("effort", ""),
        "tier": chosen["tier"],
        "vendor": chosen["vendor"],
        "worker_code_mode": chosen["vendor"] == "claude"
        and bool(code_mode and code_mode.value == "code"),
        "backend": backend,
        "runtime_agent": spec.get("runtime_agent", ""),
        "native_backend": spec.get("native", ""),
        "p": p,
        "reason": reason if isinstance(reason, str) else "",
        "vendor_out": bool(vendor_state.get("out")),
        "vendor_until": vendor_state.get("until"),
        "limit": _limit_summary(chosen, vendor_state),
        "low": sorted(v for v, st in health.items() if not st.get("out") and _is_low(st)),
        "out": sorted(v for v, st in health.items() if st.get("out")),
        "latency_ms": int((time.monotonic() - started) * 1000),
        # Never set for a cloud pick: a cloud window carries the full context.
        "trim": list(fit.drop) if fit is not None else [],
        "trim_budget": fit.budget if fit is not None else 0,
        "too_big": too_big,
    }


def fit_local_candidates(
    cands: Sequence[dict[str, str]],
    brief: str,
    health: Mapping[str, Mapping[str, Any]],
    *,
    groups: frozenset[str] | None = None,
    pinned: frozenset[str] = frozenset(),
    backends: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, str]], dict[str, Any], list[str]]:
    """Fit each local candidate to its lane: ``(kept cands, {role: LocalFit}, too-big roles)``.

    A local candidate's run keeps *groups* minus what :func:`local_check.fit_local`
    drops to fit ``health.local.ctx[role]`` (or the role's known window). One
    whose minimal set (skills, project, spec, and every *pinned* group) still
    does not fit is removed, so the oracle only sees candidates that can carry
    the run. A role whose window is unknown or below :data:`MIN_LOCAL_SPAWN_CTX`
    is removed before any fitting. Cloud candidates pass through untouched.
    """
    from kiro_crew.subagent_manager.local_check import fit_local

    local_ctx = (health.get("local") or {}).get("ctx")
    ctx_by_role = local_ctx if isinstance(local_ctx, Mapping) else {}
    kept: list[dict[str, str]] = []
    fits: dict[str, Any] = {}
    too_big: list[str] = []
    for c in cands:
        if c.get("vendor") != "local":
            kept.append(c)
            continue
        role = c.get("tier") or ""
        seat = (backends or {}).get(f"local/{role}", {})
        live_ctx = ctx_by_role.get(role)
        ctx = live_ctx if type(live_ctx) is int and live_ctx > 0 else seat.get("ctx")
        if type(ctx) is not int or ctx < MIN_LOCAL_SPAWN_CTX:
            # Too small for any tooled run whatever the brief: never offered.
            too_big.append(role)
            continue
        fit = fit_local(
            role,
            brief,
            groups=groups,
            pinned=pinned,
            ctx=ctx,
            overhead_tokens=seat.get("overhead_tokens"),
        )
        if fit.fits:
            fits[role] = fit
            kept.append(c)
        else:
            too_big.append(role)
    return kept, fits, too_big


def _fitted_estimate(
    brief: str, fits: Mapping[str, Any], groups: frozenset[str] | None
) -> dict[str, int] | None:
    """``estimate_tokens`` for the state with each fitted role at its trimmed size."""
    if groups is None and not fits:
        return None
    from kiro_crew.subagent_manager import local_check as lc

    est = lc.estimate_tokens(brief, groups=groups)
    for role, fit in fits.items():
        est[role] = lc.brief_tokens(brief) + fit.overhead_tokens + fit.need
    return est


#: The tier a fall-through prefers when the oracle gives no answer: the
#: failed run's own, else ordinary bounded work.
FALLBACK_TIER = "small"


def fallback_choice(cands: Sequence[Mapping[str, str]], tier: str = "") -> dict[str, str] | None:
    """A deterministic pick for a quota fall-through the oracle did not answer.

    Another vendor first (the failed one is already excluded), at the failed
    run's *tier* when offered, else :data:`FALLBACK_TIER`, else the first offered.
    """
    if not cands:
        return None
    for want in (tier, FALLBACK_TIER):
        for c in cands:
            if want and c.get("tier") == want:
                return dict(c)
    return dict(cands[0])


async def reroute_after_quota(
    brief: str,
    *,
    agent: str,
    parent_model: str = "",
    session_key: str | None = None,
    exclude_vendors: Sequence[str],
    tier: str = "",
    config: Any | None = None,
    context_groups: frozenset[str] | None = None,
    pinned_groups: frozenset[str] = frozenset(),
    start_vendor: str | None = None,
    execution: Any = None,
    allow_default_effort: bool = True,
) -> dict[str, Any] | None:
    """Where a routed run whose vendor ran out continues, or ``None`` when every vendor is out.

    The oracle is asked first, with every vendor in *exclude_vendors* and every
    quota-marked candidate removed. A fall-through must not depend on the
    Decisions seam being sampled, so with no answer the pick is
    :func:`fallback_choice` over the same filtered candidates. Never raises
    except :class:`asyncio.CancelledError`.
    """
    routed = await routed_spawn(
        brief,
        agent=agent,
        parent_model=parent_model,
        session_key=session_key,
        config=config,
        cross_vendor=True,
        exclude_vendors=exclude_vendors,
        context_groups=context_groups,
        pinned_groups=pinned_groups,
        start_vendor=start_vendor,
        execution=execution,
        allow_default_effort=allow_default_effort,
    )
    if routed and not routed.get("refused") and routed.get("vendor") not in set(exclude_vendors):
        return routed
    started = time.monotonic()
    try:
        from kiro_crew import vendor_limits as _vl

        vendor = start_vendor
        if vendor is None:
            vendor = vendor_of_seat(agent) or vendor_of_seat("", parent_model)
        backends = await asyncio.to_thread(route_backends, "" if vendor == "local" else vendor)
        if execution is not None:
            backends = await asyncio.to_thread(_eligible_route_backends, backends, execution)
        cands = await asyncio.to_thread(
            all_candidates, vendor, config, cross_vendor=True, backends=backends
        )
        outs = await asyncio.to_thread(_vl.quota_outs)
        cands = without_gated(drop_quota_outs(cands, outs, exclude_vendors))
        # No live health on this path: each local role is fitted to its known window.
        cands, fits, too_big = fit_local_candidates(
            cands, brief, {}, groups=context_groups, pinned=pinned_groups, backends=backends
        )
        chosen = fallback_choice(cands, tier)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("spawn.route: no fall-through candidate", exc_info=True)
        return None
    if chosen is None:
        return None
    backend = chosen.get("backend") or ""
    spec: Mapping[str, str] = {}
    if backend:
        key = f"local/{chosen['tier']}" if chosen["vendor"] == "local" else chosen["vendor"]
        spec = backends.get(key) or {}
        if spec.get("backend") != backend:
            return None
    fit = fits.get(chosen["tier"]) if chosen["vendor"] == "local" else None
    return {
        "route_id": uuid.uuid4().hex[:16],
        "model": chosen["model"],
        "effort": chosen.get("effort", ""),
        "tier": chosen["tier"],
        "vendor": chosen["vendor"],
        "backend": backend,
        "runtime_agent": spec.get("runtime_agent", ""),
        "native_backend": spec.get("native", ""),
        "p": None,
        "reason": "quota fall-through (deterministic)",
        "vendor_out": False,
        "vendor_until": None,
        "limit": "",
        "low": [],
        "out": sorted(set(exclude_vendors) | {v for v, m in outs.items() if m.get("until")}),
        "latency_ms": int((time.monotonic() - started) * 1000),
        "trim": list(fit.drop) if fit is not None else [],
        "trim_budget": fit.budget if fit is not None else 0,
        "too_big": too_big,
    }


def inherited_backend(info: Any) -> bool:
    return (getattr(info, "delegation", None) or {}).get(INHERITED_BACKEND) == "true"


def clear_inherited_backend(info: Any) -> None:
    if inherited_backend(info):
        info.backend = None
        info.delegation.pop(INHERITED_BACKEND)
        info.delegation.pop(INHERITED_BACKEND_ERROR, None)


def named_agent_vendor(info: Any) -> str:
    agent = getattr(info, "agent", "")
    if not agent or agent in {"kirocrew", "kirocrew-lite"}:
        return ""
    vendor = vendor_of_seat(agent)
    member_id = getattr(getattr(info, "execution_context", None), "member_id", None)
    if vendor and member_id is not None:
        from kiro_crew.config.loader import KiroCrewConfig, member_template_id

        # Admission replaces the captured execution template with the requested
        # agent. Resolve the member's own template from its durable identity.
        for alias, member in KiroCrewConfig.load().agents.items():
            if member.member_id == member_id and agent in (
                alias,
                member.kiro_agent,
                member_template_id(member),
            ):
                return ""
    return vendor


def pins_vendor(info: Any, *, own_worker: bool = False, named_vendor: str | None = None) -> bool:
    """Whether the spawn already chose its vendor, so the route stays within it.

    An explicit backend, seat, or vendor-specific helper name pins the vendor.
    Worker kits and resumed conversations keep their own transport.
    """
    if own_worker or (getattr(info, "backend", None) is not None and not inherited_backend(info)):
        return True
    return bool(
        getattr(info, "runtime_agent", "")
        or getattr(info, "conversation_key", "")
        or (named_agent_vendor(info) if named_vendor is None else named_vendor)
    )


def _validate_route_transport(routed: Mapping[str, Any], execution: Any) -> None:
    from kiro_crew.agent_sdk.backends import ACP_BACKENDS_MEMBER_CAPABILITIES
    from kiro_crew.execution_seats import ExecutionSeatError, validate_member_execution_seat

    if routed.get("runtime_agent"):
        if execution is not None:
            validate_member_execution_seat(routed["runtime_agent"], execution)
    elif getattr(execution, "member_id", None) is not None:
        native = routed.get("native_backend") or routed.get("native")
        if native not in ACP_BACKENDS_MEMBER_CAPABILITIES:
            raise ExecutionSeatError("selected backend cannot carry member capabilities")


def _eligible_route_backends(
    backends: dict[str, dict[str, Any]], execution: Any
) -> dict[str, dict[str, Any]]:
    from kiro_crew.agent_sdk.backend_install import MISSING, probe_backend
    from kiro_crew.execution_seats import ExecutionSeatError

    compatible = {}
    for key, transport in backends.items():
        native = transport.get("native")
        if native:
            availability = probe_backend(native)
            if availability.installed == MISSING or availability.restart_required:
                continue
        try:
            _validate_route_transport(transport, execution)
        except ExecutionSeatError:
            continue
        compatible[key] = transport
    return compatible


def apply_route_backend(info: Any, routed: Mapping[str, Any], execution: Any = None) -> bool:
    """Put a cross-vendor route's backend on the run; ``False`` refuses the whole route.

    The parent's own seat (``backend == ""``) needs nothing. An execution seat sets
    ``info.runtime_agent`` after the same member check admission runs for a
    requested seat (``validate_member_execution_seat``); a native backend sets
    ``info.backend``. The run's memory identity (its execution context) is not
    touched: the seat changes the transport, not the memory owner. Blocking
    (config read): call it off the event loop. Never raises.
    """
    if not routed.get("backend"):
        return True
    if pins_vendor(info):
        return False
    try:
        _validate_route_transport(routed, execution)
        runtime_agent = routed.get("runtime_agent")
        native = routed.get("native_backend")
        if not runtime_agent and (not isinstance(native, str) or not native):
            return False
        clear_inherited_backend(info)
        info.runtime_agent = runtime_agent or ""
        info.backend = native if not runtime_agent else None
        return True
    except Exception:
        logger.info(
            "spawn.route: %s cannot carry this run; keeping the seat's own model",
            routed.get("backend"),
            exc_info=True,
        )
    return False


def _is_low(state: Mapping[str, Any]) -> bool:
    from kiro_crew.quota_rules import is_low

    return is_low(state)


def _limit_summary(chosen: Mapping[str, str], state: Mapping[str, Any]) -> str:
    """The chosen vendor's headroom in a few words: ``42% of five_hour``, ``lanes up``, ``unknown``."""
    per_model = state.get("per_model")
    if isinstance(per_model, dict) and chosen.get("model") in per_model:
        return f"{per_model[chosen['model']]:.0f}% of its quota"
    lanes = state.get("lanes")
    if isinstance(lanes, dict):
        return f"{chosen.get('tier')} lane {'up' if lanes.get(chosen.get('tier')) else 'down'}"
    pct = state.get("used_pct")
    if isinstance(pct, (int, float)):
        return f"{pct:.0f}% of {state.get('window') or 'window'}"
    return "limits unknown"


def reason_line(routed: Mapping[str, Any]) -> str:
    """One line for the child's card: vendor, model, kind (the provider's note) and limit state.

    ``spawn.route: read/simple -> antigravity small (gemini-4-hydrogen-medium) on antigravity
    p=0.90; 30% of its quota; skipped low: codex``
    """
    r = routed.get("reason")
    head = f"{r[:80]} -> " if isinstance(r, str) and r else ""
    p = routed.get("p")
    effort = f", {routed['effort']}" if routed.get("effort") else ""
    line = f"spawn.route: {head}{routed.get('vendor')} {routed.get('tier')} ({routed.get('model')}{effort})"
    if routed.get("backend"):
        line += f" on {routed['backend']}"
    if isinstance(p, (int, float)):
        line += f" p={p:.2f}"
    if routed.get("limit"):
        line += f"; {routed['limit']}"
    if routed.get("vendor_out"):
        until = routed.get("vendor_until")
        when = _dt.datetime.fromtimestamp(until).astimezone().strftime("%H:%M") if until else "?"
        line += f"; vendor rate-limited until {when}"
    others_out = [v for v in routed.get("out") or () if v != routed.get("vendor")]
    others_low = [v for v in routed.get("low") or () if v != routed.get("vendor")]
    if others_out:
        line += f"; out: {', '.join(others_out)}"
    if others_low:
        line += f"; low: {', '.join(others_low)}"
    if routed.get("trim"):
        from kiro_crew.subagent_manager.local_check import trim_line_for

        line += f"; {trim_line_for(routed['trim'], int(routed.get('trim_budget') or 0))}"
    if routed.get("too_big"):
        line += f"; local {', '.join(routed['too_big'])} skipped: too big"
    return line
