"""Spawn routing tests for cross-vendor candidates, quota, and backend selection."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from kiro_crew import vendor_limits as vl
from kiro_crew.config.sections import DECISION_PROVIDER_ENDPOINT_DEFAULT, DecisionsConfig
from kiro_crew.decisions import log as log_mod
from kiro_crew.decisions.points import spawn_route as sr
from kiro_crew.decisions.types import Answer

#: ``agy models`` sample (IDs only).
AGY_IDS = [
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-argon-medium",
    "gemini-4-argon-high",
    "gemini-4-argon-low",
    "gemini-helium-high",
    "gemini-helium-xhigh",
    "gemini-helium-medium",
    "gemini-helium-low",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
    "gemini-4-carbon-low",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator-g1-pro",
    "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-medium",
]

NOW = 1_795_170_000.0


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(vl, "_data_home", lambda: tmp_path)
    vl._reset_for_tests()
    monkeypatch.setattr(sr, "_limits_cache", None)
    monkeypatch.setattr(sr, "_agy_models_cache", None)
    consent = tmp_path / "decisions_consent.json"
    consent.write_text(
        json.dumps({"enabled": True, "endpoint": DECISION_PROVIDER_ENDPOINT_DEFAULT}),
        encoding="utf-8",
    )
    monkeypatch.setattr("kiro_crew.config.loader.decisions_consent_path", lambda: consent)
    monkeypatch.setattr(log_mod, "log_dir", lambda: tmp_path / "decisions")
    yield
    vl._reset_for_tests()


# ---------------------------------------------------------------------------
# Claude: _claude/rateLimit on usage _meta
# ---------------------------------------------------------------------------


class TestClaudeRateLimit:
    def test_usage_meta_is_kept_and_survives_a_restart(self, tmp_path):
        vl.note_usage_meta(
            {
                "sessionUpdate": "usage_update",
                "used": 10,
                "size": 100,
                "_meta": {
                    "_claude/rateLimit": {
                        "status": "allowed_warning",
                        "utilization": 0.42,
                        "rateLimitType": "five_hour",
                        "resetsAt": NOW + 3600,
                    }
                },
            }
        )
        assert (
            json.loads((tmp_path / vl.STORE_NAME).read_text())["claude"]["five_hour"]["used_pct"]
            == 42.0
        )
        vl._reset_for_tests()  # a restart: the store is read back from disk
        h = vl.claude_health(NOW)
        assert h["out"] is False and h["used_pct"] == 42.0 and h["window"] == "five_hour"
        assert h["resets_at"] == NOW + 3600 and h["source"] == "claude_rate_limit_event"

    def test_the_most_used_live_window_binds(self):
        vl.note_claude_rate_limit(
            {
                "status": "allowed",
                "utilization": 0.2,
                "rateLimitType": "five_hour",
                "resetsAt": NOW + 100,
            },
            now=NOW,
        )
        vl.note_claude_rate_limit(
            {
                "status": "allowed",
                "utilization": 0.7,
                "rateLimitType": "seven_day",
                "resetsAt": NOW + 86400,
            },
            now=NOW,
        )
        # an expired window no longer counts
        vl.note_claude_rate_limit(
            {
                "status": "allowed",
                "utilization": 0.99,
                "rateLimitType": "seven_day_opus",
                "resetsAt": NOW - 1,
            },
            now=NOW,
        )
        h = vl.claude_health(NOW)
        assert (h["window"], h["used_pct"]) == ("seven_day", 70.0)

    def test_rejected_is_out_until_its_reset(self):
        vl.note_claude_rate_limit(
            {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": NOW + 600}, now=NOW
        )
        assert vl.claude_health(NOW)["out"] is True
        assert vl.claude_health(NOW)["used_pct"] == 100.0
        assert vl.claude_health(NOW + 601) == {}

    def test_newest_reading_per_window_wins(self):
        vl.note_claude_rate_limit(
            {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": NOW + 600}, now=NOW
        )
        vl.note_claude_rate_limit(
            {
                "status": "allowed",
                "utilization": 0.1,
                "rateLimitType": "five_hour",
                "resetsAt": NOW + 600,
            },
            now=NOW + 5,
        )
        assert vl.claude_health(NOW + 10)["out"] is False

    @pytest.mark.parametrize(
        "meta", [None, {}, {"_claude/rateLimit": "x"}, {"_claude/rateLimit": {"status": "?"}}]
    )
    def test_anything_else_is_ignored(self, meta):
        vl.note_usage_meta({"sessionUpdate": "usage_update", "_meta": meta})
        assert vl.claude_health(NOW) == {}

    def test_unknown_is_empty_not_zero(self):
        assert vl.claude_health(NOW) == {}

    def test_the_acp_client_usage_path_records_it(self):
        from kiro_crew.acp import client_usage

        stats = SimpleNamespace(
            note_pct_reported=lambda: None, apply_cost_cumulative=lambda c: None
        )
        fake = SimpleNamespace(last_prompt_stats=stats, _is_claude=True)
        msg = SimpleNamespace(
            params={
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 5,
                    "size": 10,
                    "_meta": {
                        "_claude/rateLimit": {
                            "status": "allowed",
                            "utilization": 0.5,
                            "rateLimitType": "five_hour",
                            "resetsAt": NOW + 60,
                        }
                    },
                }
            }
        )
        client_usage._track_usage_update(fake, msg)
        assert vl.claude_health(NOW)["used_pct"] == 50.0


# ---------------------------------------------------------------------------
# Codex, Antigravity, local
# ---------------------------------------------------------------------------


class TestOtherVendors:
    def test_codex_weekly_only_reading(self):
        h = vl.codex_health(
            {
                "five_hour": None,
                "weekly": {"used_percent": 87.0, "resets_at": NOW + 3600, "stale": False},
                "captured_at": "2026-11-20T06:15:00Z",
            }
        )
        assert (h["out"], h["used_pct"], h["window"], h["source"]) == (
            False,
            87.0,
            "weekly",
            "codex_rollout",
        )
        assert h["resets_at"] == NOW + 3600 and h["as_of"] > 0

    def test_codex_full_window_is_out_and_stale_is_ignored(self):
        assert (
            vl.codex_health(
                {"weekly": {"used_percent": 100.0, "resets_at": NOW + 1, "stale": False}}
            )["out"]
            is True
        )
        assert (
            vl.codex_health(
                {"weekly": {"used_percent": 100.0, "resets_at": NOW - 1, "stale": True}}
            )
            == {}
        )
        assert vl.codex_health({}) == {}

    def test_antigravity_quota_file(self, tmp_path):
        assert vl.antigravity_health() == {}  # absent file = unknown
        (tmp_path / vl.ANTIGRAVITY_QUOTA_NAME).write_text(
            json.dumps(
                {
                    "as_of": "2026-11-20T06:00:00Z",
                    "models": {
                        "gemini-4-hydrogen-medium": {
                            "remaining_fraction": 0.7,
                            "reset_time": "2099-01-01T00:00:00Z",
                        },
                        "gemini-4-neon-medium": {
                            "remaining_fraction": 0.0,
                            "reset_time": "2099-01-01T00:00:00Z",
                        },
                        # rolled over since the probe: no longer evidence
                        "gemini-4-neon-high": {
                            "remaining_fraction": 0.0,
                            "reset_time": "2000-01-01T00:00:00Z",
                        },
                    },
                }
            )
        )
        h = vl.antigravity_health(["gemini-4-hydrogen-medium"], now=NOW)
        assert h["per_model"] == {"gemini-4-hydrogen-medium": 30.0, "gemini-4-neon-medium": 100.0}
        assert (h["out"], h["used_pct"], h["window"], h["source"]) == (
            False,
            30.0,
            "per_model",
            "agy_quota",
        )
        both = vl.antigravity_health(["gemini-4-hydrogen-medium", "gemini-4-neon-medium"], now=NOW)
        assert both["out"] is False and both["used_pct"] == 100.0
        assert vl.antigravity_health(["gemini-4-neon-medium"], now=NOW)["out"] is True

    def test_local_lanes_from_fleet_status(self):
        status = {
            "lanes": {"cpu-lane": {"available": True}, "gpu-lane": {"available": False}},
            "roles": {"subagent": {"lane": "cpu-lane"}, "agent": {"lane": "gpu-lane"}},
        }
        h = vl.local_health(status)
        assert h["lanes"] == {"subagent": True, "agent": False} and h["out"] is False
        assert h["source"] == "fleet_status"
        assert vl.local_health({"nothing": 1}) == {}

    @pytest.mark.parametrize("override", [None, "http://127.0.0.1:8081/fleet/status"])
    def test_local_health_uses_the_configured_status_url(self, monkeypatch, override):
        from contextlib import nullcontext
        from unittest.mock import Mock

        from kiro_crew.platform import context

        companion_url = "http://127.0.0.1:8080/fleet/status"
        registry = SimpleNamespace(fleet_status_url=lambda: companion_url)
        monkeypatch.setattr(context, "current_context", lambda: SimpleNamespace(providers=registry))
        monkeypatch.delenv("KIROCREW_FLEET_STATUS_URL", raising=False)
        if override:
            monkeypatch.setenv("KIROCREW_FLEET_STATUS_URL", override)
        status = {"lanes": {"cpu": {"available": True}}, "roles": {"subagent": {"lane": "cpu"}}}
        response = httpx.Response(200, json=status, request=httpx.Request("GET", companion_url))
        stream = Mock(return_value=nullcontext(response))
        monkeypatch.setattr(httpx, "stream", stream)

        assert vl.local_health()["lanes"]["subagent"]
        stream.assert_called_once()
        assert stream.call_args.args == ("GET", override or companion_url)
        assert stream.call_args.kwargs == {"timeout": vl.FLEET_TIMEOUT_S, "follow_redirects": False}

    def test_local_health_has_no_builtin_endpoint(self, monkeypatch):
        from unittest.mock import Mock

        from kiro_crew.platform import context
        from kiro_crew.platform.defaults import DefaultProviderRegistry

        monkeypatch.setattr(
            context, "current_context", lambda: SimpleNamespace(providers=DefaultProviderRegistry())
        )
        monkeypatch.delenv("KIROCREW_FLEET_STATUS_URL", raising=False)
        stream = Mock()
        monkeypatch.setattr(httpx, "stream", stream)

        assert vl.local_health() == {}
        stream.assert_not_called()

    def test_local_health_does_not_read_a_file_url(self, monkeypatch, tmp_path):
        path = tmp_path / "status.json"
        path.write_text('{"roles": {}, "lanes": {}}', encoding="utf-8")
        monkeypatch.setenv("KIROCREW_FLEET_STATUS_URL", path.as_uri())

        assert vl.local_health() == {}


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------


class TestAntigravityTiers:
    def test_minimal_effort_is_never_offered(self):
        tiers = sr.advertised_tiers(
            "antigravity", ["gemini-helium-minimal", "gemini-helium-medium", "gemini-helium-high"]
        )
        assert tiers["small"] == ["gemini-helium-medium"]
        assert tiers["large"] == ["gemini-helium-high"]

    def test_hydrogen_low_carbon_high_and_never_flash_or_argon(self):
        tiers = sr.advertised_tiers("antigravity", AGY_IDS)
        assert tiers["mini"] == ["gemini-4-hydrogen-low"]
        assert tiers["small"] == [
            "gemini-helium-medium",
            "gemini-4-hydrogen-medium",
            "gemini-4-neon-medium",
        ]
        assert tiers["large"] == [
            "gemini-helium-high",
            "gemini-4-hydrogen-high",
            "gemini-4-neon-high",
        ]
        assert tiers["top"] == ["gemini-4-carbon-high"]
        offered = [m for ids in tiers.values() for m in ids]
        assert not any(
            word in m for m in offered for word in ("flash", "argon", "claude", "orchestrator")
        )

    def test_a_flash_pin_is_never_offered(self, monkeypatch):
        monkeypatch.setattr(
            sr,
            "tier_map",
            lambda config=None: {
                "antigravity": {"mini": ["gemini-3.8-flash-medium", "gemini-4-hydrogen-low"]}
            },
        )
        monkeypatch.setattr(sr, "advertised_tiers", lambda vendor, advertised=None: {})
        assert sr.effective_tiers("antigravity")["mini"] == ["gemini-4-hydrogen-low"]

    def test_codex_mini_keeps_its_own_effort(self):
        tiers = sr.advertised_tiers("codex", ["gpt-6.1-luna[medium]", "gpt-6.1-luna[low]"])
        assert tiers["mini"] == ["gpt-6.1-luna[medium]"]

    def test_an_argon_pin_is_never_offered(self, monkeypatch):
        monkeypatch.setattr(
            sr,
            "tier_map",
            lambda config=None: {
                "antigravity": {"small": ["gemini-4-argon-medium", "gemini-4-hydrogen-medium"]}
            },
        )
        monkeypatch.setattr(sr, "advertised_tiers", lambda vendor, advertised=None: {})
        assert sr.effective_tiers("antigravity")["small"] == ["gemini-4-hydrogen-medium"]

    def test_advertised_ids_come_from_agy_when_nothing_is_cached(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sr, "_run_agy_models", lambda: calls.append(1) or list(AGY_IDS))
        assert sr.antigravity_advertised(now=NOW) == AGY_IDS
        assert sr.antigravity_advertised(now=NOW + 10) == AGY_IDS
        assert calls == [1]  # cached

    def test_the_quota_file_lists_ids_without_running_agy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sr, "_run_agy_models", lambda: pytest.fail("agy run"))
        (tmp_path / vl.ANTIGRAVITY_QUOTA_NAME).write_text(
            json.dumps({"models": {"gemini-4-hydrogen-low": {"remaining_fraction": 1.0}}})
        )
        assert sr.antigravity_advertised(now=NOW) == ["gemini-4-hydrogen-low"]


def _fake_tiers(vendor, config=None):
    return {
        "claude": {"top": [], "large": ["claude-opus-5"], "small": ["claude-sonnet-5"], "mini": []},
        "codex": {"top": [], "large": ["gpt-6.2-sol[high]"], "small": [], "mini": []},
        "antigravity": {
            "top": [],
            "large": ["gemini-4-neon-high"],
            "small": ["gemini-4-hydrogen-medium", "gemini-4-neon-medium"],
            "mini": [],
        },
        "deepseek": {"top": [], "large": ["deepseek-v4-pro"], "small": [], "mini": []},
    }.get(vendor, {})


BACKENDS = {
    "antigravity": {"backend": "antigravity", "runtime_agent": "crew-antigravity", "native": ""},
    "codex": {"backend": "codex", "runtime_agent": "", "native": "codex"},
}


class TestCandidates:
    def test_every_runnable_vendor_with_its_backend(self, monkeypatch):
        monkeypatch.setattr(sr, "effective_tiers", _fake_tiers)
        cands = sr.all_candidates("claude", backends=BACKENDS)
        by_key = {c["key"]: c for c in cands}
        assert by_key["claude/small/0"]["backend"] == ""
        assert by_key["antigravity/small/0"] == {
            "key": "antigravity/small/0",
            "vendor": "antigravity",
            "tier": "small",
            "model": "gemini-4-hydrogen-medium",
            "backend": "antigravity",
        }
        assert by_key["codex/large/0"]["backend"] == "codex"
        # metered: never offered to a parent of another vendor
        assert not any(c["vendor"] == "deepseek" for c in cands)
        # a vendor with no backend on this host is not offered
        assert not any(c["vendor"] == "local" for c in cands)

    def test_local_roles_are_offered_when_a_seat_carries_them(self, monkeypatch):
        monkeypatch.setattr(sr, "effective_tiers", _fake_tiers)
        backends = {
            "local/subagent": {
                "backend": "local-cpu-example",
                "runtime_agent": "kirocrew-lite",
                "native": "",
            },
            "local/agent": {
                "backend": "local-gpu-example",
                "runtime_agent": "crew-local",
                "native": "",
            },
        }
        cands = [
            c for c in sr.all_candidates("claude", backends=backends) if c["vendor"] == "local"
        ]
        assert cands == [
            {
                "key": "local/subagent/0",
                "vendor": "local",
                "tier": "subagent",
                "model": "subagent",
                "backend": "local-cpu-example",
            },
            {
                "key": "local/agent/0",
                "vendor": "local",
                "tier": "agent",
                "model": "agent",
                "backend": "local-gpu-example",
            },
        ]

    def test_a_local_parent_gets_its_roles_on_its_own_seat(self, monkeypatch):
        monkeypatch.setattr(sr, "effective_tiers", _fake_tiers)
        cands = sr.all_candidates("local", cross_vendor=False)
        assert [(c["key"], c["backend"]) for c in cands] == [
            ("local/subagent/0", ""),
            ("local/agent/0", ""),
        ]

    def test_a_pinned_vendor_is_offered_alone(self, monkeypatch):
        monkeypatch.setattr(sr, "effective_tiers", _fake_tiers)
        cands = sr.all_candidates("claude", cross_vendor=False, backends=BACKENDS)
        assert {c["vendor"] for c in cands} == {"claude"}

    def test_backends_from_seats_then_native(self, monkeypatch):
        import kiro_crew.execution_seats as es

        monkeypatch.setattr(
            es,
            "declared_execution_seats",
            lambda cfg=None: {
                "antigravity": {
                    "id": "antigravity",
                    "runtime_agent": "crew-antigravity",
                    "runtime": "Antigravity",
                },
                "local-cpu-example": {
                    "id": "local-cpu-example",
                    "runtime_agent": "kirocrew-lite",
                    "vendor": "local",
                    "role": "subagent",
                },
                "local-gpu-example": {
                    "id": "local-gpu-example",
                    "runtime_agent": "crew-local",
                    "vendor": "local",
                    "role": "agent",
                },
            },
        )
        b = sr.route_backends("claude")
        assert b["antigravity"] == {
            "backend": "antigravity",
            "runtime_agent": "crew-antigravity",
            "native": "",
        }
        assert b["local/subagent"]["backend"] == "local-cpu-example"
        assert b["local/agent"]["backend"] == "local-gpu-example"
        assert b["codex"] == {"backend": "codex", "runtime_agent": "", "native": "codex"}
        assert "claude" not in b  # the parent's own vendor runs on its own seat
        assert "deepseek" not in b

    def test_unreadable_seats_still_offer_native(self, monkeypatch):
        import kiro_crew.execution_seats as es

        def boom(cfg=None):
            raise ValueError("bad seat")

        monkeypatch.setattr(es, "declared_execution_seats", boom)
        assert set(sr.route_backends("codex")) == {"claude"}

    @pytest.mark.parametrize(
        "model,vendor", [("opus", "claude"), ("gemini-4-hydrogen-medium", "antigravity")]
    )
    def test_vendor_from_model_family(self, model, vendor):
        assert sr.vendor_of_seat("derrick", model) == vendor


# ---------------------------------------------------------------------------
# Health in the state, the answer, the receipt
# ---------------------------------------------------------------------------


def test_routing_health_keeps_unknown_absent():
    limits = {
        "claude": {
            "out": False,
            "used_pct": 42.0,
            "window": "five_hour",
            "resets_at": NOW + 10,
            "source": "claude_rate_limit_event",
            "as_of": NOW,
        },
        "codex": {
            "out": True,
            "used_pct": 100.0,
            "window": "weekly",
            "resets_at": NOW + 99,
            "source": "codex_rollout",
        },
    }
    h = sr._routing_health(limits)
    state = sr.build_state("b", vendor="claude", parent_model="", cands=[], health=h)["health"]
    assert set(state) == {"claude", "codex"}
    assert state["claude"]["used_pct"] == 42.0 and state["claude"]["out"] is False
    assert state["codex"]["out"] is True and state["codex"]["until"] == NOW + 99
    assert "used_pct" not in state.get("deepseek", {})


class _Oracle:
    def __init__(self, value, note="read/simple"):
        self.value, self.note, self.states = value, note, []

    async def ask(self, state, questions):
        self.states.append(state)
        return {q.id: Answer(id=q.id, value=self.value, p=0.8, note=self.note) for q in questions}


@pytest.fixture
def routed_env(monkeypatch):
    import kiro_crew.decisions.gate as gate_mod

    monkeypatch.setattr(
        gate_mod, "_snapshot", lambda: SimpleNamespace(decisions=DecisionsConfig(bucket=100))
    )
    monkeypatch.setattr(sr, "effective_tiers", _fake_tiers)
    monkeypatch.setattr(sr, "route_backends", lambda parent_vendor, cfg=None: dict(BACKENDS))
    monkeypatch.setattr(
        sr,
        "limit_health",
        lambda models=(), now=None: {
            "antigravity": {
                "out": False,
                "used_pct": 30.0,
                "window": "per_model",
                "per_model": {"gemini-4-hydrogen-medium": 30.0},
                "source": "agy_quota",
            },
            "codex": {
                "out": False,
                "used_pct": 87.0,
                "window": "weekly",
                "source": "codex_rollout",
            },
        },
    )

    def install(oracle):
        monkeypatch.setattr(gate_mod, "_oracle", lambda *a, **k: oracle)
        return oracle

    return install


class TestRoutedAcrossVendors:
    @pytest.mark.parametrize(
        ("selected", "old_server", "worker_uses_code"),
        [
            ("claude/small/0", False, True),
            ("claude/small/0", True, False),
            ("codex/large/0", False, False),
        ],
    )
    def test_worker_code_mode_is_advisory(
        self, routed_env, monkeypatch, selected, old_server, worker_uses_code
    ):
        routed_env(_Oracle(selected))
        cfg = SimpleNamespace(decisions=DecisionsConfig(bucket=100))
        cfg.decisions.provider.endpoint = "http://127.0.0.1:8790"
        asked = []

        async def decide(point, state, questions, **kwargs):
            assert point == "spawn.route"
            assert state["brief"] == "Read the fixture files."
            assert "message" not in state
            ids = [q.id for q in questions]
            asked.append(ids)
            if old_server and "code_mode" in ids:
                return None
            answers = {"spawn": Answer(id="spawn", value=selected, p=0.8)}
            if "code_mode" in ids:
                answers["code_mode"] = Answer(id="code_mode", value="code", p=0.7)
            return answers

        monkeypatch.setattr(sr.core, "decide", decide)
        route = asyncio.run(
            sr.routed_spawn(
                "Read the fixture files.", agent="crew-claude", config=cfg, worker_code_mode=True
            )
        )
        assert route["worker_code_mode"] is worker_uses_code
        assert asked == (
            [["spawn", "code_mode"], ["spawn"]] if old_server else [["spawn", "code_mode"]]
        )

    @pytest.mark.parametrize(
        "route_kwargs,pinned,expected",
        [
            ({}, {}, "max"),
            ({"allow_default_effort": False}, {}, "medium"),
            ({}, {"codex": {"small": ["gpt-6.1-terra[medium]"]}}, "medium"),
        ],
    )
    def test_advertised_max_is_a_separate_option_for_an_unpinned_route(
        self, routed_env, monkeypatch, route_kwargs, pinned, expected
    ):
        from kiro_crew import model_registry

        model = "gpt-6.1-terra"
        offered_max = expected == "max"
        oracle = routed_env(_Oracle("codex/small/0-max" if offered_max else "codex/small/0"))
        monkeypatch.setattr(sr, "effective_tiers", lambda *args: {"small": [f"{model}[medium]"]})
        monkeypatch.setattr(sr, "tier_map", lambda config: pinned)
        monkeypatch.setattr(
            model_registry,
            "advertised_models",
            lambda namespace: [f"{model}[medium]", f"{model}[max]"],
        )
        got = asyncio.run(
            sr.routed_spawn(
                "Build task for Plumb.",
                agent="crew-codex",
                start_vendor="codex",
                cross_vendor=False,
                **route_kwargs,
            )
        )
        assert got is not None and got["model"] == f"{model}[{expected}]"
        candidates = oracle.states[0]["candidates"]
        assert candidates[0]["model"] == f"{model}[medium]"
        assert [c["default_for"] for c in candidates[1:]] == (
            ["codex/small/0"] if offered_max else []
        )

    def test_generic_tombstone_rate_limit_does_not_block_a_vendor(self, routed_env, monkeypatch):
        oracle = routed_env(_Oracle("claude/small/0"))
        monkeypatch.setattr(
            sr,
            "cached_health",
            lambda: {"claude": {"out": True, "until": NOW + 100}},
            raising=False,
        )
        assert asyncio.run(sr.routed_spawn("x", agent="crew-claude", session_key="s1"))
        assert not oracle.states[0]["health"].get("claude", {}).get("out")

    def test_another_vendor_comes_back_with_its_seat(self, routed_env):
        oracle = routed_env(_Oracle("antigravity/small/0"))
        got = asyncio.run(
            sr.routed_spawn(
                "READ-ONLY: trace callers.",
                agent="crew-claude-example",
                parent_model="claude-opus-5",
                session_key="s1",
            )
        )
        assert got is not None
        assert (got["vendor"], got["model"], got["backend"], got["runtime_agent"]) == (
            "antigravity",
            "gemini-4-hydrogen-medium",
            "antigravity",
            "crew-antigravity",
        )
        state = oracle.states[0]
        assert state["parent_vendor"] == "claude"
        assert {c["vendor"] for c in state["candidates"]} == {"claude", "codex", "antigravity"}
        assert state["health"]["codex"]["used_pct"] == 87.0
        line = sr.reason_line(got)
        assert line.startswith(
            "spawn.route: read/simple -> antigravity small (gemini-4-hydrogen-medium) on antigravity"
        )
        assert "30% of its quota" in line and "low: codex" in line

    def test_a_native_backend_route(self, routed_env):
        routed_env(_Oracle("codex/large/0", note="trace/complex"))
        got = asyncio.run(sr.routed_spawn("x", agent="crew-claude", session_key="s1"))
        assert (got["backend"], got["native_backend"], got["runtime_agent"]) == (
            "codex",
            "codex",
            "",
        )
        assert "87% of weekly" in sr.reason_line(got)

    def test_own_vendor_stays_on_its_seat(self, routed_env):
        routed_env(_Oracle("claude/small/0"))
        got = asyncio.run(sr.routed_spawn("x", agent="crew-claude", session_key="s1"))
        assert got["backend"] == "" and got["model"] == "claude-sonnet-5"
        assert " on " not in sr.reason_line(got)

    def test_pinned_vendor_offers_only_its_own(self, routed_env):
        oracle = routed_env(_Oracle("claude/small/0"))
        asyncio.run(sr.routed_spawn("x", agent="crew-claude", session_key="s1", cross_vendor=False))
        assert {c["vendor"] for c in oracle.states[0]["candidates"]} == {"claude"}

    def test_explicit_transport_sets_the_vendor_instead_of_the_template(self, routed_env):
        oracle = routed_env(_Oracle("codex/large/0"))
        got = asyncio.run(
            sr.routed_spawn(
                "x", agent="crew-claude", session_key="s1", cross_vendor=False, start_vendor="codex"
            )
        )
        assert got["vendor"] == "codex"
        assert {candidate["vendor"] for candidate in oracle.states[0]["candidates"]} == {"codex"}

    def test_member_candidates_exclude_transports_without_capabilities(
        self, routed_env, monkeypatch
    ):
        from kiro_crew.agent_sdk import backend_install
        from kiro_crew.execution_seats import ExecutionSeatError

        def refuse(agent, execution):
            raise ExecutionSeatError("worker kit unavailable")

        monkeypatch.setattr(
            backend_install,
            "probe_backend",
            lambda backend: SimpleNamespace(
                installed=backend_install.INSTALLED, restart_required=False
            ),
        )
        monkeypatch.setattr("kiro_crew.execution_seats.validate_member_execution_seat", refuse)
        oracle = routed_env(_Oracle("codex/large/0"))
        got = asyncio.run(
            sr.routed_spawn(
                "x",
                agent="crew-claude",
                session_key="s1",
                start_vendor="claude",
                execution=SimpleNamespace(member_id="member"),
            )
        )
        assert got["vendor"] == "codex"
        assert {c["vendor"] for c in oracle.states[0]["candidates"]} == {"claude", "codex"}


class TestApply:
    def _info(self, **kw):
        base = dict(backend=None, runtime_agent="", crew="", agent="", conversation_key="")
        base.update(kw)
        return SimpleNamespace(**base)

    def test_own_seat_needs_nothing(self):
        info = self._info()
        assert sr.apply_route_backend(info, {"backend": ""}) is True
        assert info.backend is None and info.runtime_agent == ""

    def test_execution_seat_sets_runtime_agent_after_the_member_check(self, monkeypatch):
        import kiro_crew.execution_seats as es

        checked = []
        monkeypatch.setattr(
            es, "validate_member_execution_seat", lambda ra, ex: checked.append((ra, ex))
        )
        info = self._info()
        routed = {"backend": "antigravity", "runtime_agent": "crew-antigravity"}
        assert sr.apply_route_backend(info, routed, execution="EX") is True
        assert info.runtime_agent == "crew-antigravity" and info.backend is None
        assert checked == [("crew-antigravity", "EX")]

    def test_a_seat_that_cannot_carry_the_member_refuses_the_route(self, monkeypatch):
        import kiro_crew.execution_seats as es

        def refuse(ra, ex):
            raise es.ExecutionSeatError("runtime_member_capabilities_unverified")

        monkeypatch.setattr(es, "validate_member_execution_seat", refuse)
        info = self._info()
        routed = {"backend": "antigravity", "runtime_agent": "crew-antigravity"}
        assert sr.apply_route_backend(info, routed, execution="EX") is False
        assert info.runtime_agent == ""

    def test_native_backend(self):
        info = self._info()
        assert sr.apply_route_backend(info, {"backend": "codex", "native_backend": "codex"})
        assert info.backend == "codex"

    def test_routed_seat_replaces_inherited_backend(self):
        info = self._info(
            backend="claude", agent="worker", delegation={sr.INHERITED_BACKEND: "true"}
        )
        assert sr.apply_route_backend(info, {"backend": "other", "runtime_agent": "other"})
        assert (info.backend, info.runtime_agent, info.delegation) == (None, "other", {})

    def test_same_vendor_keeps_inherited_backend(self):
        info = self._info(backend="claude", delegation={sr.INHERITED_BACKEND: "true"})
        assert sr.apply_route_backend(info, {"backend": ""})
        assert info.backend == "claude"
        assert not sr.pins_vendor(info)

    @pytest.mark.parametrize(
        "pin",
        [
            {"backend": "claude"},
            {"backend": ""},
            {"runtime_agent": "x"},
            {"conversation_key": "k"},
        ],
    )
    def test_a_pin_is_never_overridden(self, pin):
        info = self._info(**pin)
        assert sr.pins_vendor(info) is True
        before = dict(vars(info))
        assert (
            sr.apply_route_backend(info, {"backend": "codex", "native_backend": "codex"}) is False
        )
        assert vars(info) == before

    def test_own_worker_pins(self):
        assert sr.pins_vendor(self._info(), own_worker=True) is True
        assert sr.pins_vendor(self._info()) is False

    def test_names_for_identity_leave_the_transport_open(self):
        assert not sr.pins_vendor(self._info(crew="member", agent="template"))

    @pytest.mark.parametrize("agent", ["kirocrew", "kirocrew-lite"])
    def test_generic_names_do_not_pin_even_when_mapped(self, monkeypatch, agent):
        monkeypatch.setattr(sr, "vendor_of_seat", lambda _: "local")
        assert not sr.pins_vendor(self._info(agent=agent))

    def test_members_own_template_does_not_pin(self, monkeypatch):
        from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig

        member = KiroCrewAgentConfig(kiro_agent="crew-codex-example", member_id="member-id")
        config = KiroCrewConfig(agents={"member": member})
        monkeypatch.setattr(KiroCrewConfig, "load", lambda: config)
        execution = SimpleNamespace(member_id="member-id", template_id="crew-codex-example")
        assert not sr.pins_vendor(
            self._info(agent="crew-codex-example", execution_context=execution)
        )
        assert sr.pins_vendor(self._info(agent="crew-claude-example", execution_context=execution))


class TestCompanionSeats:
    """Exercise seat routing with the same generic records any companion can supply."""

    @pytest.fixture
    def companion_cfg(self, monkeypatch):
        from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig
        from kiro_crew.platform import context

        rows = [
            {"id": "claude-example", "runtime_agent": "crew-claude", "vendor": "claude"},
            {"id": "codex-example", "runtime_agent": "crew-codex", "vendor": "codex"},
            {
                "id": "local-gpu-example",
                "runtime_agent": "crew-local",
                "vendor": "local",
                "role": "agent",
            },
            {
                "id": "local-cpu-example",
                "runtime_agent": "kirocrew-heartbeat",
                "vendor": "local",
                "role": "subagent",
            },
        ]
        registry = SimpleNamespace(execution_seats=lambda cfg: rows)
        monkeypatch.setattr(context, "current_context", lambda: SimpleNamespace(providers=registry))
        cfg = KiroCrewConfig()
        for row in rows:
            alias = row["runtime_agent"]
            cfg.agents[alias] = KiroCrewAgentConfig(kiro_agent=alias)
        return cfg

    def test_every_cross_vendor_role_resolves_to_its_seat(self, companion_cfg):
        b = sr.route_backends("antigravity", companion_cfg)
        assert {k: (v["backend"], v["runtime_agent"], v["native"]) for k, v in b.items()} == {
            "claude": ("claude-example", "crew-claude", ""),
            "codex": ("codex-example", "crew-codex", ""),
            "local/agent": ("local-gpu-example", "crew-local", ""),
            "local/subagent": ("local-cpu-example", "kirocrew-heartbeat", ""),
        }

    def test_a_seat_wins_over_the_native_backend_of_its_vendor(self, companion_cfg):
        b = sr.route_backends("claude", companion_cfg)
        assert b["codex"]["backend"] == "codex-example" and b["codex"]["native"] == ""
        assert "claude" not in b and "deepseek" not in b

    def test_ordinary_runs_are_admitted_onto_every_seat(self, companion_cfg):
        from kiro_crew.execution_seats import validate_member_execution_seat

        for alias in ("crew-claude", "crew-codex", "crew-local", "kirocrew-heartbeat"):
            validate_member_execution_seat(alias, SimpleNamespace(member_id=None))


class TestDeepSeekRoutedEffort:
    """dsh takes effort on the session, not the model id: the router names it.

    Every DeepSeek candidate carries ``high``; each Pro rung also offers a ``max``
    variant and each Flash rung a ``low`` one (``default_for`` its base key), which
    the router takes only when it chooses to.
    A caller's own effort pin turns the router's effort off.
    """

    @pytest.fixture
    def ds_env(self, routed_env, monkeypatch):
        monkeypatch.setattr(
            sr,
            "effective_tiers",
            lambda *args: {"large": ["deepseek-v4-pro"], "small": ["deepseek-flash"]},
        )
        monkeypatch.setattr(sr, "tier_map", lambda config: {})
        return routed_env

    def _route(self, **kw):
        return asyncio.run(
            sr.routed_spawn(
                "Deep trace of the scheduler.",
                agent="crew-deepseek",
                start_vendor="deepseek",
                cross_vendor=False,
                **kw,
            )
        )

    def test_candidates_carry_high_and_pro_offers_max(self, ds_env):
        oracle = ds_env(_Oracle("deepseek/large/0"))
        got = self._route()
        assert got is not None and got["model"] == "deepseek-v4-pro"
        assert got["effort"] == "high"
        offered = {c["key"]: c for c in oracle.states[0]["candidates"]}
        assert offered["deepseek/large/0"]["effort"] == "high"
        assert offered["deepseek/small/0"]["effort"] == "high"
        assert offered["deepseek/large/0-max"]["effort"] == "max"
        assert offered["deepseek/large/0-max"]["default_for"] == "deepseek/large/0"
        assert "deepseek/small/0-max" not in offered
        assert offered["deepseek/small/0-low"]["effort"] == "low"
        assert offered["deepseek/small/0-low"]["default_for"] == "deepseek/small/0"
        assert "deepseek/large/0-low" not in offered

    def test_the_low_variant_routes_flash_at_low(self, ds_env):
        ds_env(_Oracle("deepseek/small/0-low"))
        got = self._route()
        assert (got["model"], got["effort"]) == ("deepseek-flash", "low")

    def test_the_max_variant_routes_pro_at_max(self, ds_env):
        ds_env(_Oracle("deepseek/large/0-max"))
        got = self._route()
        assert (got["model"], got["effort"]) == ("deepseek-v4-pro", "max")
        assert "(deepseek-v4-pro, max)" in sr.reason_line(got)

    def test_a_caller_effort_pin_turns_routed_effort_off(self, ds_env):
        oracle = ds_env(_Oracle("deepseek/large/0"))
        got = self._route(allow_default_effort=False)
        assert got["effort"] == ""
        assert all("effort" not in c for c in oracle.states[0]["candidates"])


class TestCarbonStaysBehindNeon:
    """Carbon is never a default, a fallback or offered while Neon is usable."""

    @staticmethod
    def _carbon_tiers(vendor, config=None):
        tiers = _fake_tiers(vendor, config)
        if vendor == "antigravity":
            tiers = {**tiers, "top": ["gemini-4-carbon-high"]}
        return tiers

    @staticmethod
    def _route(
        brief="Read-only census of the brief.", agent="crew-antigravity", vendor="antigravity"
    ):
        return asyncio.run(
            sr.routed_spawn(brief, agent=agent, start_vendor=vendor, cross_vendor=False)
        )

    def test_unpinned_antigravity_with_no_pick_runs_hydrogen_medium(self, routed_env, monkeypatch):
        routed_env(_Oracle("nonexistent/key"))
        monkeypatch.setattr(sr, "effective_tiers", self._carbon_tiers)
        got = self._route()
        assert got is not None and got["default"] is True
        assert (got["vendor"], got["model"], got["backend"]) == (
            "antigravity",
            "gemini-4-hydrogen-medium",
            "",
        )
        assert "antigravity default" in sr.reason_line(got)

    def test_no_candidates_still_takes_the_default(self, routed_env, monkeypatch):
        routed_env(_Oracle("antigravity/top/0"))
        monkeypatch.setattr(sr, "effective_tiers", lambda vendor, config=None: {})
        assert self._route()["model"] == "gemini-4-hydrogen-medium"

    def test_other_vendors_keep_the_seat_default(self, routed_env):
        routed_env(_Oracle("nonexistent/key"))
        assert self._route(agent="crew-claude", vendor="claude") is None

    def test_carbon_is_not_offered_while_neon_is(self, routed_env, monkeypatch):
        oracle = routed_env(_Oracle("antigravity/large/0"))
        monkeypatch.setattr(sr, "effective_tiers", self._carbon_tiers)
        got = self._route("Deep trace across modules.")
        offered = [c["model"] for c in oracle.states[0]["candidates"]]
        assert "gemini-4-carbon-high" not in offered
        assert got["model"] == "gemini-4-neon-high"

    def test_carbon_is_offered_once_neon_is_out(self, routed_env, monkeypatch):
        oracle = routed_env(_Oracle("antigravity/top/0", note="deep/complex"))
        monkeypatch.setattr(sr, "effective_tiers", self._carbon_tiers)
        neon_out = {"gemini-4-neon-high": NOW, "gemini-4-neon-medium": NOW}
        monkeypatch.setattr(vl, "quota_outs", lambda: {"antigravity": {"models": neon_out}})
        got = self._route("Deep trace across modules.")
        assert "gemini-4-carbon-high" in [c["model"] for c in oracle.states[0]["candidates"]]
        assert got["model"] == "gemini-4-carbon-high" and not got.get("default")

    def test_a_fall_through_never_lands_on_carbon(self):
        carbon = {"key": "antigravity/top/0", "vendor": "antigravity", "tier": "top"}
        carbon["model"] = "gemini-4-carbon-high"
        assert sr.fallback_choice(sr.without_gated([carbon])) is None
