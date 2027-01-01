"""Conductor agent installer + bundled acceptance evaluator.

``kirocrew-conductor`` IS the work-ledger conductor: it mounts ``kirocrew-work``,
dispatches bind-before-seed, and settles every ``done`` claim with the bundled
``scripts/accept_eval.py``. ``kirocrew-ledger-conductor`` is a deprecated alias
emitting this same spec under its old name for one release, and the proof that
the two cannot drift lives in ``test_ledger_conductor_agent.py``.

The installer test mirrors the research-agent installer test's shape: stub the
agents dir and ``build_agent_config``, run the installer, assert on the JSON it
wrote. The evaluator tests pin the product module's JSON interface and run the
real generic-Python skill adapter end to end. It is the deterministic half of
the conductor's patrol, so its verdict vocabulary is pinned here.

The ``cmd`` fixtures deliberately use ``git`` rather than ``sys.executable``:
bare interpreters are NOT on the evaluator's allowlist (a spec could otherwise
name ``python -c <payload>``), and pinning that is one of the tests below.
"""

import inspect
import json
import os
import re
import subprocess
import sys
from io import StringIO
from pathlib import Path

import conductor_agent_checks
import pytest
from skill_script_helpers import load_skill_script, skill_text

from kiro_crew import agent, work_acceptance
from kiro_crew.agent_files import CONDUCTOR_AGENT_FILENAME, OWNED_KIRO_AGENT_FILES
from kiro_crew.agent_sdk.drivers.acp import derived_agent_permissions
from kiro_crew.kiro_cli import SPEC_PERMISSIONS_MIN_VERSION
from kiro_crew.skills import _BUILTIN_SKILLS_DIR

SKILL_DIR = (
    Path(__file__).resolve().parents[1] / "src" / "kiro_crew" / "builtin_skills" / "goal-conductor"
)
SCRIPT = SKILL_DIR / "scripts" / "accept_eval.py"
PRODUCT_SOURCE = Path(work_acceptance.__file__).resolve()
PRODUCT_SRC_ROOT = PRODUCT_SOURCE.parents[1]


def test_accept_eval_admitted_batch_uses_product_evaluator(monkeypatch):
    from kiro_crew import mcp_work

    monkeypatch.setattr(mcp_work, "_strict_caller", lambda: ("chat-test", None))
    monkeypatch.setattr(mcp_work, "_get", lambda *a, **kw: {"items": []})
    result = json.loads(
        mcp_work._call_tool_inner(
            "accept_eval", {"items": [{"id": "review", "accept": {"kind": "human_approval"}}]}
        )
    )
    assert result["results"][0]["verdict"] == "pending"


def test_accept_eval_published_ledger_waits_for_checks(monkeypatch):
    from kiro_crew import mcp_work

    calls = []
    monkeypatch.setattr(mcp_work, "_strict_caller", lambda: ("channel-test", None))

    def get(path, **kwargs):
        calls.append((path, kwargs))
        if len(calls) == 1:
            return {"published_fields_only": True, "items": [{"state": "done"}]}
        return {"results": [{"id": "review", "verdict": "pending"}]}

    monkeypatch.setattr(mcp_work, "_get", get)
    result = json.loads(mcp_work._call_tool_inner("accept_eval", {}))
    assert result["results"][0]["verdict"] == "pending"
    assert calls[1][1]["timeout"] == 930


def test_channel_permission_prompts_contain_private_tools():
    from kiro_crew.channel_policy import _blocked_tool_named

    for name in (
        "dismiss_notification",
        "session_set_note",
        "read_slack_history",
        "session_queue",
        "accept_eval",
    ):
        assert _blocked_tool_named(f"kirocrew-work___{name}")


#: A release that accepts a spec ``permissions`` block, and one that refuses it.
#: Expressed against the floor rather than as literals so raising the floor
#: cannot leave a test asserting the old boundary.
_ACCEPTS = SPEC_PERMISSIONS_MIN_VERSION
_REFUSES = (SPEC_PERMISSIONS_MIN_VERSION[0], SPEC_PERMISSIONS_MIN_VERSION[1] - 1, 0)
_INHERITED_PERMISSIONS = {"rules": [{"capability": "web_fetch", "effect": "deny"}]}


def _pin_spec_permissions_cli(monkeypatch, which):
    """Pin what the writer's version gate believes the installed kiro-cli is.

    The generated spec writers share one gate (``_write_derived_permissions``), which
    reads ``installed_kiro_cli_version`` function-locally from
    ``kiro_crew.kiro_cli``, so the patch lands in the owning module. Without it
    the answer is whatever the test HOST has, which on CI is nothing and reads
    as "unknown" -- the refusing case -- so a writer test asserting a
    ``permissions`` block would fail for a host reason rather than a code one.
    ``which`` is one of ``"accepts"``, ``"refuses"`` or ``"unknown"``.
    """
    version = {"accepts": _ACCEPTS, "refuses": _REFUSES, "unknown": None}[which]
    monkeypatch.setattr("kiro_crew.kiro_cli.installed_kiro_cli_version", lambda: version)


class TestConductorInstaller(conductor_agent_checks.PromptDoesNotCarryTheRetiredVerbosityToken):
    def _install(self, tmp_path, monkeypatch, *, may_auto_approve=None, cli_version="accepts"):
        monkeypatch.setattr(agent, "kiro_agents_dir_path", lambda: tmp_path)
        _pin_spec_permissions_cli(monkeypatch, cli_version)
        monkeypatch.setattr(
            agent,
            "build_agent_config",
            lambda: {
                "name": "kirocrew",
                "prompt": "file://x",
                "mcpServers": {
                    "kirocrew-core": {"command": "/resolved/kirocrew", "args": ["mcp-core"]},
                    "builder-mcp": {"command": "/x/builder", "args": []},
                },
                "tools": ["fs_write", "@kirocrew-core"],
                "allowedTools": ["@kirocrew-core"],
                "permissions": _INHERITED_PERMISSIONS,
            },
        )
        monkeypatch.setattr(
            agent,
            "_kirocrew_mcp_invocation",
            lambda sub: ("/resolved/kirocrew", [sub]),
        )
        # Pin the ceiling predicate: the default is an ungoverned host (keep every
        # grant), and the governed case gets its own test below.
        monkeypatch.setattr(agent, "_may_auto_approve", may_auto_approve or (lambda ref: True))
        agent._install_conductor_agent()
        return json.loads((tmp_path / CONDUCTOR_AGENT_FILENAME).read_text(encoding="utf-8"))

    def test_identity_and_charter(self, tmp_path, monkeypatch):
        data = self._install(tmp_path, monkeypatch)
        assert data["name"] == "kirocrew-conductor"
        assert "work item" in data["prompt"]

    def test_prompt_drives_patrol_with_monitor_start_not_wait(self, tmp_path, monkeypatch):
        """A patrol round outlives a turn, so the loop must own the turn boundary.

        An in-turn ``wait`` loop dies at the turn cap mid-round; ``wait`` is only the
        fallback for a refused arm. Whitespace is normalised so re-wrapping cannot fail it.
        """
        data = self._install(tmp_path, monkeypatch)
        prompt = " ".join(data["prompt"].split())
        assert "arm a loop on your own session with `monitor_start`" in prompt
        assert "If arming is refused outright" in prompt
        assert "drive that one round with `wait`" in prompt
        assert "autonudge_stop" in prompt
        assert "Patrol with `monitor_start`, never with `wait`" in prompt
        assert "a worker's report cannot wake a busy turn" in prompt

    def test_prompt_arms_nothing_over_a_kept_stop(self, tmp_path, monkeypatch):
        """A kept stop refuses every re-arm, so the patrol rule must not ask for one."""
        data = self._install(tmp_path, monkeypatch)
        prompt = " ".join(data["prompt"].split())
        assert (
            "When it is `refused (user-stopped)`, your loop was stopped and is kept: "
            "arm nothing and do not `wait` on the round" in prompt
        )

    def test_prompt_names_the_tools_it_expects_to_be_used(self, tmp_path, monkeypatch):
        """The charter mounts whole servers, so the prompt must name what it wants.

        Pins both the tools the four jobs need and the four that would run the work
        here; those four are why the core grant is per-verb, not server-wide.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        for named in (
            "session_create",
            "session_ledger_record",
            "monitor_update",
            "resource_status",
            "ask_question",
            "skill_search",
            "[TOOL NAMES]",
        ):
            assert named in prompt, named
        for forbidden in ("spawn_run", "spawn_sub_agents", "workflow_run", "task_run"):
            assert forbidden in prompt, forbidden
        assert "never goes to" in prompt

    def test_no_write_tool_and_shell_not_preapproved(self, tmp_path, monkeypatch):
        """The security properties of the spec, in one place.

        No ``fs_write``: the conductor cannot do a work item's work itself.
        ``@kirocrew-core`` and ``@kirocrew-dashboard`` are MOUNTED whole but never
        granted whole — the auto-approve list names verbs, so the destructive ones
        keep prompting. ``execute_bash`` is mounted and never granted, because
        ``allowedTools`` has no argument matching and trusting the one bundled
        script cannot be told apart from trusting arbitrary shell.
        """
        data = self._install(tmp_path, monkeypatch)
        assert "fs_write" not in data["tools"]
        assert "@kirocrew-dashboard" in data["tools"]
        assert "@kirocrew-dashboard" not in data["allowedTools"]
        assert "@kirocrew-core" in data["tools"]
        assert "@kirocrew-core" not in data["allowedTools"]
        assert "execute_bash" in data["tools"]
        assert "execute_bash" not in data["allowedTools"]

    def test_only_create_and_read_verbs_are_auto_approved(self, tmp_path, monkeypatch):
        """The grant invariant: create or read, never mutate someone else's thing.

        Every auto-approved verb is reachable by content the conductor ingested
        (its charter reads issue text; it holds ``web_fetch`` for that), with no
        human in the loop on a nudge-driven cycle. So a granted verb may make a
        NEW folder or session, or read — never write a resource the user already
        arranged, because that destroys state no prompt asked about.

        Pinned as literal names rather than by importing the tuple: the point is
        that WIDENING the tuple fails a test, which a tautological assertion
        against the tuple itself could never catch. Each withheld verb below is
        withheld for a reason recorded next to it in ``agent_parts/spec_grants.py``:
        ``chat_folder_move_session`` PATCHes another session's ``folder_id``
        (target comes from the arguments, not the caller), ``session_send`` runs
        text as a peer's turn, ``session_stop`` discards a peer's in-flight work,
        and ``chat_folder_move`` reparents an existing tree.
        """
        granted = self._install(tmp_path, monkeypatch)["allowedTools"]
        for verb in (
            "chat_folder_move_session",
            "chat_folder_move",
            # Renames or restyles an existing folder, which may be the person's.
            "chat_folder_update",
            # A dispatcher does not manage folders at all
            # (rfc-crewmate-workers-under-the-crewmate.md, Design 6).
            "chat_folder_tree",
            "chat_folder_create",
            "chat_folder_delete",
            "chat_folder_file_self",
            "session_send",
            # The fan-out write, withheld on `session_send`'s reason multiplied by
            # the fleet: one call runs ingested text as a user-role turn in every
            # session this agent created, and nothing bounds what is sent.
            "session_broadcast",
            "session_stop",
        ):
            assert f"@kirocrew-dashboard/{verb}" not in granted, verb
        for verb in (
            "session_create",
            "session_read_message",
            # A pure read, narrower than `session_read_message` beside it (a
            # liveness word per child, no transcript content), and asked on every
            # unattended patrol cycle -- so gating it would put an approval prompt
            # in a loop with nobody at the keyboard.
            "session_status",
            # A read of the caller's own next worker's server names, the check
            # made before a dispatch.
            "worker_capabilities",
        ):
            assert f"@kirocrew-dashboard/{verb}" in granted, verb

    def test_no_dashboard_verb_is_granted_outside_the_named_set(self, tmp_path, monkeypatch):
        """Nothing reaches ``allowedTools`` that the audit above did not rule on.

        Guards the gap the per-verb lists cannot: a NEW tool added to the
        dashboard server, or a stray entry added to the grant tuple, would
        otherwise be auto-approved without anyone deciding it should be. The
        expected set is spelled out so adding a grant is a deliberate edit here.
        """
        granted = self._install(tmp_path, monkeypatch)["allowedTools"]
        dashboard = {g for g in granted if g.startswith("@kirocrew-dashboard")}
        assert dashboard == {
            "@kirocrew-dashboard/session_create",
            "@kirocrew-dashboard/session_read_message",
            "@kirocrew-dashboard/session_status",
            "@kirocrew-dashboard/worker_capabilities",
        }
        # The bare server must never appear: it would grant every verb, including
        # the four the test above withholds.
        assert "@kirocrew-dashboard" not in granted

    def test_core_grants_are_named_verbs_never_the_whole_server(self, tmp_path, monkeypatch):
        """Both directions of the core narrowing, because only one of them can rot.

        The positive half — the verbs the charter needs are granted — passes
        just as well against the server-wide ``@kirocrew-core`` this replaced, so
        on its own it is vacuous on the thing being changed. The negative half is
        the real assertion: the verbs the charter never names must be DENIED, and
        it is the half a future edit can silently undo by restoring the bare
        server or widening the tuple.

        The denied set carries a representative per family rather than one token
        case, because they reach ``allowed_tools_to_permissions`` as separate
        patterns and a family could classify differently: persistent work
        (``task_run``, the ``workflow_*`` group), agent fan-out (the ``spawn_*``
        group), workspace mutation (``set_project``), egress (``deploy_artifact``, ``browser``,
        ``ops_mission_control_api``) and the ``artifact_*`` writes.

        Spelled as literals, deliberately: deriving the expectation from
        ``agent._CONDUCTOR_CORE_GRANTS`` would let the tuple and its test drift
        together and assert nothing.
        """
        granted = self._install(tmp_path, monkeypatch)["allowedTools"]
        core = {g for g in granted if g.startswith("@kirocrew-core")}
        assert core == {
            "@kirocrew-core/monitor_start",
            "@kirocrew-core/monitor_update",
            "@kirocrew-core/monitor_watch",
            "@kirocrew-core/monitor_inspect",
            "@kirocrew-core/monitor_stop",
            "@kirocrew-core/autonudge_stop",
            "@kirocrew-core/wait",
            "@kirocrew-core/schedule",
            "@kirocrew-core/list",
            "@kirocrew-core/cancel",
            "@kirocrew-core/resource_status",
            "@kirocrew-core/list_sessions",
            "@kirocrew-core/session_ledger_read",
            "@kirocrew-core/session_ledger_record",
            "@kirocrew-core/skill_search",
            "@kirocrew-core/skill_fetch",
            "@kirocrew-core/select_crew",
            "@kirocrew-core/send_message",
            "@kirocrew-core/send_notification",
            "@kirocrew-core/ask_question",
            "@kirocrew-core/nothing_to_do",
            # Granted on purpose: the conductor drops its own chat at a round
            # close. The directive consumer still refuses it from any wake it
            # cannot vouch for (test_conductor_wake_reset.py).
            "@kirocrew-core/reset_conversation",
        }
        # The bare server is what this test exists to keep out: it would re-grant
        # all 74 registered core tools, including every verb named below.
        assert "@kirocrew-core" not in granted
        for denied in (
            # Persistent work — the three the prompt PROHIBITS by name.
            "task_run",
            "workflow_run",
            "workflow_author",
            "workflow_rerun_subtree",
            "workflow_cancel",
            # Agent fan-out with no human in the loop.
            "spawn_run",
            "spawn_sub_agents",
            "spawn_steer",
            "spawn_continue",
            # Mutating the caller's own project out from under it.
            # (``reset_conversation`` moved to the granted set above, on purpose.)
            "set_project",
            # Egress and machine reach.
            "deploy_artifact",
            "browser",
            "ops_mission_control_api",
            "file_send",
            # Artifact and memory writes.
            "artifact_save",
            "artifact_update",
            "artifact_delete",
            "learn_add",
            "knowledge_add_document",
        ):
            assert f"@kirocrew-core/{denied}" not in granted, denied
        # And the projected KAS policy must deny them too, not just the kiro-cli
        # allowlist: a ``kirocrew-core/*`` pattern here would re-grant every one
        # of them on the KAS backend while the list above still looked narrow.
        match = self._install(tmp_path, monkeypatch)["permissions"]["rules"][0]["match"]
        assert "kirocrew-core/*" not in match
        for denied in ("task_run", "spawn_run", "set_project", "browser", "artifact_save"):
            assert f"kirocrew-core/{denied}" not in match, denied

    def test_template_grants_never_leak_into_the_conductor_list(self, tmp_path, monkeypatch):
        """No-op proof: the conductor replaces ``allowedTools``
        wholesale with its own filtered ``granted`` list, so the ceiling filter
        moving into ``build_agent_config`` changes nothing here — and template
        grants (filtered or not) can never leak through.
        """
        monkeypatch.setattr(agent, "kiro_agents_dir_path", lambda: tmp_path)
        monkeypatch.setattr(
            agent,
            "build_agent_config",
            lambda: {
                "name": "kirocrew",
                "prompt": "file://x",
                "mcpServers": {
                    "kirocrew-core": {"command": "/resolved/kirocrew", "args": ["mcp-core"]}
                },
                "tools": ["fs_read", "@kirocrew-core"],
                # A template list carrying floor builtins — as if the build-time
                # filter did not exist. None of it may survive the replacement.
                "allowedTools": ["fs_read", "code", "glob", "grep", "@kirocrew-core"],
            },
        )
        monkeypatch.setattr(
            agent, "_kirocrew_mcp_invocation", lambda sub: ("/resolved/kirocrew", [sub])
        )
        monkeypatch.setattr(agent, "_may_auto_approve", lambda ref: True)
        agent._install_conductor_agent()
        data = json.loads((tmp_path / CONDUCTOR_AGENT_FILENAME).read_text(encoding="utf-8"))
        for template_grant in ("fs_read", "code", "glob", "grep"):
            assert template_grant not in data["allowedTools"], template_grant

    def test_mounts_no_tool_the_charter_never_names(self, tmp_path, monkeypatch):
        """An unused grant is surface the charter cannot account for.

        `web_fetch` serves the skill's worked example (reading an issue list
        during triage). `web_search`, `grep` and `glob` appeared in neither the
        prompt nor the skill and were dropped — `fs_read` covers every read the
        charter describes. `tool_search` stays, and the prompt says to load a
        deferred tool as the `[TOOL NAMES]` block says: with MCP Tool Search
        active the session-control specs are deferred, so without it the
        conductor cannot reach `session_create` at all.
        """
        data = self._install(tmp_path, monkeypatch)
        for absent in ("web_search", "grep", "glob"):
            assert absent not in data["tools"], absent
        assert "web_fetch" in data["tools"]
        assert "tool_search" in data["tools"]
        assert "[TOOL NAMES]" in data["prompt"]

    def test_mounts_no_tool_that_can_write_a_file(self, tmp_path, monkeypatch):
        """The no-write property must hold against the tool list, not the prose.

        `fs_write` is the obvious one, but `code` is the trap: governance maps it
        to `filesystem.write` because it "writes files AND can shell out"
        (`platform/governance.py` BUILTIN_TOOL_SCOPES), and it sits in
        `WITHHELD_FROM_AUTO_APPROVE` for the same reason. Mounting it would make
        "never does a work item's work itself" false while the docstring still
        claimed it, so both are pinned here together.
        """
        data = self._install(tmp_path, monkeypatch)
        for writer in ("fs_write", "code"):
            assert writer not in data["tools"], writer

    def test_mcp_surface_is_core_plus_dashboard_plus_work(self, tmp_path, monkeypatch):
        """Exactly three servers, and inherited ones the charter has no use for go.

        ``kirocrew-work`` is one of them now: this spec IS the ledger conductor,
        so the mount is the charter rather than an addition to it. Pinned
        positively AND as an exact set, so a fourth inherited server cannot ride
        in unnoticed.
        """
        data = self._install(tmp_path, monkeypatch)
        assert set(data["mcpServers"]) == {
            "kirocrew-core",
            "kirocrew-dashboard",
            "kirocrew-work",
        }
        assert data["mcpServers"]["kirocrew-dashboard"]["args"] == ["mcp-dashboard"]
        assert data["mcpServers"]["kirocrew-work"]["args"] == ["mcp-work"]
        assert "builder-mcp" not in data["mcpServers"]
        # Never auto-approved at the SERVER level: an autoApproved MCP tool is
        # approved inside kiro-cli and emits no permission request, so
        # ``hooks.on_tool_call`` — the deny floor, the sensitive-path check, the
        # governance ceiling — is never reached for it.
        assert "autoApprove" not in data["mcpServers"]["kirocrew-work"]

    def test_the_work_mount_lands_on_all_four_surfaces(self, tmp_path, monkeypatch):
        """A mount is four separate facts: tools, mcpServers, allowedTools, rules[].match.

        KAS reads ``permissions.rules[].match`` instead of ``allowedTools``; missing it
        grants nothing there, and every patrol cycle stalls on an unanswered approval.
        """
        data = self._install(tmp_path, monkeypatch)
        assert "@kirocrew-work" in data["tools"]
        assert "kirocrew-work" in data["mcpServers"]
        assert "@kirocrew-work/work_ledger_read" in data["allowedTools"]
        assert "@kirocrew-work/work_ledger_record" in data["allowedTools"]
        assert "@kirocrew-work/work_brief" in data["allowedTools"]
        match = data["permissions"]["rules"][0]["match"]
        assert "kirocrew-work/work_ledger_read" in match
        assert "kirocrew-work/work_ledger_record" in match
        assert "kirocrew-work/work_brief" in match
        # ``work_report``, the grant every worker holds, so a nested conductor's
        # round-boundary report wakes its parent without a prompt, on both backends.
        assert "@kirocrew-work/work_report" in data["allowedTools"]
        assert "kirocrew-work/work_report" in match
        # And never the whole server, which would hand over the worker half by
        # the back door on either backend.
        assert "@kirocrew-work" not in data["allowedTools"]
        assert "kirocrew-work/*" not in match

    def test_prompt_carries_the_work_ledger_procedure(self, tmp_path, monkeypatch):
        """The charter has to describe the flow the mount makes reachable.

        The four rules that make this procedure what it is: bind before seed, a
        ``done`` is a claim the evaluator settles, the batch is filtered to
        ``done`` before it is piped, and a claimed ``pr`` is promoted by an
        explicit ``action=accept`` rather than read as the bar.
        """
        prompt = self._install(tmp_path, monkeypatch)["prompt"]
        for token in (
            "work_ledger_read",
            "work_ledger_record",
            "work_brief",
            "work_report",
            "@kirocrew-work",
            "action=create",
            "action=bind",
            "action=verdict",
            "action=accept",
            "action=close",
            "Bind before you seed",
            "accept_batch",
            "CLAIM",
        ):
            assert token in prompt, token
        # In dispatch order, not merely all present.
        assert prompt.index("action=create") < prompt.index("session_create")
        assert prompt.index("session_create") < prompt.index("action=bind")
        assert prompt.index("action=bind") < prompt.index("session_send")
        # The codec this flow replaced must not be named: there is a store now,
        # and two records that can disagree is what the ledger removed.
        assert "ledger_entry" not in prompt

    def test_prompt_and_skill_filter_the_batch_to_done_items(self, tmp_path, monkeypatch):
        """Only a ``done`` item may be evaluated. A ``progress`` worker whose stub
        already satisfies a ``file`` condition would earn a genuine ``pass`` and be
        closed under itself. Called with no document, ``accept_eval`` applies that
        rule itself, and both the prompt and the skill say so. ``accept_batch`` is
        status-blind by design (it is the promotion seam), so the skill still states
        the filter for a document the conductor hands over itself.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        assert "Call the `accept_eval` tool with no arguments" in prompt
        assert "It never evaluates an item that is not `done`" in prompt
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "Call the `accept_eval` tool with NO arguments" in body
        assert "It evaluates `done` items only" in body
        assert "Never hand the evaluator an unfiltered `accept_batch`" in body
        assert "references/accept-eval-fallback.md` first" in body
        ref = " ".join(
            (SKILL_DIR / "references" / "accept-eval-fallback.md")
            .read_text(encoding="utf-8")
            .split()
        )
        assert "keep only the entries whose item is currently `status: done`" in ref
        assert "Never pipe the unfiltered document" in ref
        assert "(no `compact`, `item_id`, `state` or `since`)" in ref
        assert "Keep an entry only when a row in that read has its `item_id`" in ref

    def test_prompt_and_skill_settle_a_pass_with_one_write(self, tmp_path, monkeypatch):
        """A pass is recorded and closed by one ``close`` that carries the verdict,
        and a ``done`` wake goes straight to the evaluator. Both texts have to say
        it, because the agent copies whichever it read last."""
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        one_write = "`action=close` `state=accepted` `verdict=pass`"
        assert one_write in prompt
        assert "A wake naming a `done` item needs no read" in prompt
        assert "Each answer carries `reported`" in prompt
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert one_write in body
        assert "A wake that names a `done` item is the one exception" in body
        assert "returns the worker's report beside the verdict" in body
        assert "A `done` whose report (`reported.summary` beside its verdict)" in body

    def test_prompt_and_skill_make_a_nested_conductor_report_upward(self, tmp_path, monkeypatch):
        """A second-level conductor is bound as its parent's worker, and the parent
        reads its OWN ledger — so a nested conductor that never calls
        ``work_report`` leaves its parent's item statusless forever, which the
        parent reads as a stall. The worker half is mounted on this spec for
        exactly this caller; the text has to tell it to use it. The root case is
        named too, so a root conductor does not read ``not_bound`` as a failure.
        """
        prompt = self._install(tmp_path, monkeypatch)["prompt"]
        assert "If a conductor dispatched you" in prompt
        assert "`work_brief` before you plan" in prompt
        assert "`work_report` `status: progress`" in prompt
        assert "not_bound" in prompt
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "When a conductor dispatched you" in body
        assert "`work_brief` before Round 0" in body
        assert "`work_report` at round boundaries" in body
        assert "root conductor gets `not_bound`" in body

    def test_prompt_and_skill_require_the_ledger_watch_and_the_interval_band(
        self, tmp_path, monkeypatch
    ):
        """A loop without ``watch="work-ledger"`` is a plain timer that pays a turn
        every interval, and a 30-minute interval leaves a worker's report unread
        for half an hour. Both the prompt and the skill must make the watch
        mandatory and fix the interval at 300 s, the gateway's one patrol interval.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert 'Always pass `watch="work-ledger"`' in prompt
        assert '`watch="work-ledger"` is mandatory' in body
        for text in (prompt, body):
            assert 'monitor_update(watch="work-ledger")' in text
            assert "300 seconds" in text
            assert "300..900" not in text
            assert "interval_secs=1800" not in text
            assert "on a timer today" not in text

    def test_prompt_and_skill_run_rounds_back_to_back_and_stop_on_two_signals(
        self, tmp_path, monkeypatch
    ):
        """A finished round must not wait on the user: the Round-0 go-ahead covers
        every round. Patrol ends only when every item is terminal or the user
        stops it, and a question parks one item instead of stopping the loop.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "Rounds run back to back" in prompt
        assert "Do not wait for the user between rounds" in body
        assert "propose the next round. Then wait." not in body
        assert "Patrol ends on two signals only" in prompt
        assert "Patrol ends on exactly two signals" in body
        assert "Needs-human checklist" in body
        for text in (prompt, body):
            assert "Round-0 go-ahead" in text
            assert "7 days with no ledger activity" in text
            assert "Is it one of the ask cases (a)-(e)?" in text
            assert "Park just this item" in text

    def test_needs_human_checklist_puts_the_risk_check_before_the_default(
        self, tmp_path, monkeypatch
    ):
        """A model stops at the first step that applies. If "pick a default"
        came first, a spend, delete or force-overwrite choice with an obvious
        default would be taken unattended, so the risk check must lead.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        for text in (prompt, body):
            assert text.index("Is it one of the ask cases") < text.index(
                "Not risky? Pick a default"
            )
            assert "Can you pick a default?" not in text
            assert "Can I pick a default?" not in text

    def test_back_to_back_rounds_keep_a_spend_bound(self, tmp_path, monkeypatch):
        """Without a pause between rounds, resource_status sizes each wave, a bound the
        user set is the concurrency cap, and a no-progress back-off stops the loop. The
        item total has no cap and no notice; it stays readable as ``goal_items_used``.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        for text in (prompt, body):
            assert "they are bounded" in text
            assert "two rounds in a row" in text
            assert "goal_concurrency_cap_reached" in text
            assert "concurrency_cap=<N>" in text
            assert "`resource_status` decides the wave" in text
            # Whole words.
            words = [w.strip(".,;:()`*") for w in text.split()]
            triples = {tuple(words[i : i + 3]) for i in range(len(words) - 2)}
            assert ("at", "most", "6") not in triples
            assert ("more", "than", "6") not in triples
            assert "goal_items_used" in text
            # The advisory item cap and its one-time notice are gone
            # (rfc-drop-goal-item-cap.md).
            assert "item_cap" not in text
            assert "cap_exceeded" not in text
            assert "keep going?" not in text.lower()
            assert "goal_item_cap_reached" not in text

    def test_the_conductor_sizes_the_wave_and_backfills_a_finished_line(
        self, tmp_path, monkeypatch
    ):
        """The prompt has no default toward fewer workers. The conductor counts the
        independent lines left against ``resource_status``, the ledger's cap is the
        only hard bound, and a line that lands is replaced at once. A prompt that says
        "Do not split by default" or "Unsure: do not split" fails here.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        assert "Do not split by default" not in prompt
        assert "do not split" not in prompt.lower()
        assert "You decide how many workers run" in prompt
        assert "start every line it has room for" in prompt
        assert "open the next line in that same turn" in prompt

    def test_lines_are_counted_by_two_questions_and_dispatched_together(
        self, tmp_path, monkeypatch
    ):
        """One worker per independent line: a line is split by whether one part needs
        the other's result and whether they change one file, the length check runs per
        line after the count, and different items' dispatches share a block. The
        sentences that sent one worker for several lines are gone."""
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "neither needs the other's result and they do not change the same file" in prompt
        assert "**Count the lines first**, with your prompt's split rule's two questions" in body
        assert "judged per line, after the count" in body
        assert "dispatch them together, in one block" in prompt
        assert "several `work_dispatch` calls, sent together in one block" in prompt
        assert "the `seed` described below, all in one block" in body
        for text in (prompt, body):
            assert "a worker cannot dispatch" not in text
            assert "Fewer than two qualifying" not in text

    def test_read_only_parts_are_separate_lines_and_the_reviewer_goes_first(
        self, tmp_path, monkeypatch
    ):
        """Independent read-only parts are lines of their own, so the "Which agent"
        table keeps one worker only for parts that land in one pull request. A report
        the conductor picks to collect them does not join them, and a round's opening
        block of dispatches still waits for the plan reviewer."""
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "a line whose independent parts are read-only" not in prompt
        assert "| a line whose independent parts all land in one pull request |" in prompt
        assert "independent parts are read-only" not in body
        assert "| a line whose independent parts all land in one PR |" in body
        assert "A report you choose to collect them in is not a shared file" in prompt
        assert "at a round's start, that block follows the plan reviewer's report" in prompt

    def test_a_landed_line_is_backfilled_after_a_board_read_without_locking_the_plan(
        self, tmp_path, monkeypatch
    ):
        """Backfill reads the whole board and checks the plan first, and is the default
        move, not the only one. No sentence holds a re-plan to a round boundary: the
        conductor decides what follows a round and re-plans on new evidence at once."""
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        close = " ".join(skill_text((SKILL_DIR / "references" / "round-close.md")).split())
        assert "read the whole board with `work_ledger_read`" in prompt
        assert "That is the default move, not the only one" in prompt
        assert "decide yourself what comes next" in prompt
        for text in (body, close):
            assert (
                "Re-planning is expected at any point, mid-round as well as between rounds" in text
            )
        assert "re-plan what it touches at once" in close
        for text in (prompt, body, close):
            assert "round boundary" not in text
            assert "waits for the round" not in text
            assert "only one item at a time" not in text
            assert "only the plan text moves now" not in text

    def test_the_worker_splits_independent_parts_and_reports_a_large_line(self):
        """A worker hands independent parts to sub-agents and hands a line that needs
        its own PR back as a ``question`` the conductor decides, never as a person's
        ask. Parts are independent by the result question; readers run freely, and no
        two writers share a file or a checkout (one checkout is one git index, under
        either sub-agent tool). The rule names no tool: under the ``kas_subagents``
        preview the worker's ``spawn_run`` is switched off for the engine's own tool,
        and each tool's own description carries how to call it."""
        rule = agent._LEDGER_WORKER_RULES["split_line"]
        flat = " ".join(rule.split())
        assert (
            "neither needs the other's result; readers run freely,"
            " no two writers share a file or a checkout." in flat
        )
        assert "Hand such parts to sub-agents at once" in flat
        assert "report `question` without `needs_human`" in flat
        for tool in ("spawn_run", "spawn_sub_agents", "invoke_sub_agent"):
            assert tool not in rule, tool
        assert rule in agent._WORKER_SYSTEM_PROMPT

    def test_prompt_names_its_own_skill_and_not_the_deprecated_alias(self, tmp_path, monkeypatch):
        """The procedure lives in ``goal-conductor``. ``goal-ledger-conductor`` is a
        deprecation pointer kept for one release, so naming it here would send the
        agent to a paragraph instead of to the procedure.
        """
        prompt = self._install(tmp_path, monkeypatch)["prompt"]
        assert "`goal-conductor`" in prompt
        assert "goal-ledger-conductor" not in prompt

    def test_skill_body_matches_the_prompt_on_the_load_bearing_rules(self, tmp_path, monkeypatch):
        """Prompt and skill must agree on the load-bearing rules, or the model picks one.

        Read-first is checked on both sides: a wake carries a pointer to the ledger,
        not the board, so neither may say a turn arrives holding the board.
        """
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        assert "Bind BEFORE you seed" in body
        assert "Never leave `agent` unset" in body
        assert "action=accept" in body
        for surface, text in (("skill", body), ("prompt", prompt)):
            assert "Read the ledger first, every cycle" in text, surface
            assert "already carries the board" not in text, (
                f"the {surface} still tells the conductor a turn can arrive holding "
                "the board; a wake carries a pointer to work_ledger_read"
            )

    def test_prompt_and_skill_name_the_template_dispatch_for_a_shadowed_worker(
        self, tmp_path, monkeypatch
    ):
        """Where ``kirocrew-worker`` is enrolled as a member with private memory, a
        member dispatch is refused ``memory_delegation_denied``. Both texts name
        ``agent_kind: "template"`` for every dispatch and say no setting changes it.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        for text in (prompt, body):
            assert 'Always dispatch `kirocrew-worker` with `agent_kind: "template"`' in text
            assert "Re-send" not in text
            assert "memory_delegation_denied" in text
            assert "needs no memory of its own" in text
        assert "no setting can change" in prompt
        assert "immutable and Settings offers no control" in body

    def test_prompt_and_skill_close_a_child_once_its_item_is_terminal(self, tmp_path, monkeypatch):
        """A conductor that stops an item's loop and leaves its session open leaves a
        finished worker parked in the sidebar with nothing to re-arm. The prompt
        names the verb in the child-session tool line, and the skill ties it to
        ``action=close`` so ending the item and ending its session are one step.
        """
        prompt = " ".join(self._install(tmp_path, monkeypatch)["prompt"].split())
        assert "`session_close` (close a child once its item is terminal;" in prompt
        body = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "Closing the item and closing its session happen together" in body
        assert "`session_close` archives (reopenable); it never deletes" in body
        assert "`session_close` each one whose item is terminal" in body
        assert (
            "leave open any child still holding a pending human question or driving an"
            " unmerged PR" in body
        )

    def test_skill_feeds_the_evaluator_through_a_quoted_heredoc(self):
        """The acceptance document is built from ingested text, and the skill's
        example is what the agent copies. A ``printf '%s' '<json>'`` form ends its
        string at the first single quote inside a path and hands the remainder to
        the shell, which ``execute_bash`` then runs after one approval. A quoted
        heredoc is the one form the shell copies to stdin without interpreting.
        """
        skill = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "a quoted heredoc only, never `printf` or `echo`" in skill
        body = (SKILL_DIR / "references" / "accept-eval-fallback.md").read_text(encoding="utf-8")
        assert "<<'ACCEPT_BATCH'" in body
        for text in (skill, body):
            assert "printf '%s' '<" not in text
            assert "printf '%s' '{" not in text

    def test_dashboard_entry_omits_managed_metadata_on_a_default_install(
        self, tmp_path, monkeypatch
    ):
        """Neither helper contributes by default, so the emitted entry stays minimal.

        Pinned explicitly rather than read off the ambient environment: the
        repo-root conftest pins ``KIROCREW_HOME`` for every test, so the real
        ``_managed_mcp_env()`` legitimately returns a pin in-suite.
        """
        monkeypatch.setattr(agent, "_mcp_registry_mode", lambda: False)
        monkeypatch.setattr(agent, "_managed_mcp_env", dict)
        dash = self._install(tmp_path, monkeypatch)["mcpServers"]["kirocrew-dashboard"]
        assert dash == {"command": "/resolved/kirocrew", "args": ["mcp-dashboard"]}

    def test_dashboard_entry_carries_managed_server_metadata(self, tmp_path, monkeypatch):
        """The hand-built dashboard entry is enriched like every managed server.

        Without ``"type": "registry"`` a registry-mode client silently drops the
        entry, so the conductor's session-control tools never launch. Without the
        ``KIROCREW_HOME`` pin the shim reads the default data home while the
        gateway runs under an override, so session control acts on a different
        session store than it reports on.
        """
        monkeypatch.setattr(agent, "_mcp_registry_mode", lambda: True)
        monkeypatch.setattr(agent, "_managed_mcp_env", lambda: {"KIROCREW_HOME": "/tmp/override"})
        data = self._install(tmp_path, monkeypatch)
        dash = data["mcpServers"]["kirocrew-dashboard"]
        assert dash["type"] == "registry"
        assert dash["env"] == {"KIROCREW_HOME": "/tmp/override"}

    def test_grants_pass_through_the_governance_ceiling(self, tmp_path, monkeypatch):
        """``allowedTools`` never reaches the PreToolUse gate, so it is filtered.

        A ceiling with an opinion about a granted ref must not be silently
        bypassed by a static grant list: the server stays MOUNTED (still in
        ``tools``) but the governed VERB loses its auto-approve, so its calls
        prompt and the gate applies the real per-tool rule.

        Governs one core verb rather than the whole server, which is what the
        ceiling now has to be able to reach: after the per-verb narrowing there is
        no bare ``@kirocrew-core`` entry left for it to have an opinion about.
        """
        data = self._install(
            tmp_path,
            monkeypatch,
            may_auto_approve=lambda ref: ref != "@kirocrew-core/monitor_start",
        )
        assert "@kirocrew-core" in data["tools"]
        assert "@kirocrew-core" not in data["allowedTools"]
        assert "@kirocrew-core/monitor_start" not in data["allowedTools"]
        # Every sibling grant survives — the ceiling removed one verb, not the set.
        assert "@kirocrew-core/monitor_update" in data["allowedTools"]
        assert data["allowedTools"] == [
            "session",
            "report",
            "tool_search",
            "@kirocrew-core/monitor_update",
            "@kirocrew-core/monitor_watch",
            "@kirocrew-core/monitor_inspect",
            "@kirocrew-core/monitor_stop",
            "@kirocrew-core/autonudge_stop",
            "@kirocrew-core/wait",
            "@kirocrew-core/schedule",
            "@kirocrew-core/list",
            "@kirocrew-core/cancel",
            "@kirocrew-core/resource_status",
            "@kirocrew-core/list_sessions",
            "@kirocrew-core/session_ledger_read",
            "@kirocrew-core/session_ledger_record",
            "@kirocrew-core/skill_search",
            "@kirocrew-core/skill_fetch",
            "@kirocrew-core/select_crew",
            "@kirocrew-core/send_message",
            "@kirocrew-core/send_notification",
            "@kirocrew-core/ask_question",
            "@kirocrew-core/nothing_to_do",
            "@kirocrew-core/reset_conversation",
            "@kirocrew-dashboard/session_create",
            "@kirocrew-dashboard/session_read_message",
            "@kirocrew-dashboard/session_status",
            "@kirocrew-dashboard/worker_capabilities",
            "@kirocrew-work/work_ledger_read",
            "@kirocrew-work/work_ledger_record",
            "@kirocrew-work/work_ask_record",
            "@kirocrew-work/work_ledger_rebuild",
            "@kirocrew-work/work_brief",
            "@kirocrew-work/work_report",
            "@kirocrew-work/accept_eval",
        ]

    def test_kas_permissions_are_derived_from_the_filtered_grants(self, tmp_path, monkeypatch):
        """The KAS block is derived, not restated — so the ceiling reaches it too.

        Ungoverned: the per-tool grants project to EXACT ``server/tool`` resources
        rather than ``kirocrew-core/*`` / ``kirocrew-dashboard/*`` wildcards, which
        is what makes the narrowing real on the KAS backend as well as on kiro-cli
        — a wildcard here would re-grant the ``task_run`` / ``spawn_run`` and the
        ``session_stop`` / ``session_send`` that ``allowedTools`` deliberately
        withholds. Governed against one core verb: that pattern is gone while
        every sibling survives, which is the property a rule list restated as a
        literal would have lost.
        """
        core_resources = [
            "kirocrew-core/ask_question",
            "kirocrew-core/autonudge_stop",
            "kirocrew-core/cancel",
            "kirocrew-core/list",
            "kirocrew-core/list_sessions",
            "kirocrew-core/monitor_inspect",
            "kirocrew-core/monitor_start",
            "kirocrew-core/monitor_stop",
            "kirocrew-core/monitor_update",
            "kirocrew-core/monitor_watch",
            "kirocrew-core/nothing_to_do",
            "kirocrew-core/reset_conversation",
            "kirocrew-core/resource_status",
            "kirocrew-core/schedule",
            "kirocrew-core/select_crew",
            "kirocrew-core/send_message",
            "kirocrew-core/send_notification",
            "kirocrew-core/session_ledger_read",
            "kirocrew-core/session_ledger_record",
            "kirocrew-core/skill_fetch",
            "kirocrew-core/skill_search",
            "kirocrew-core/wait",
        ]
        dashboard_resources = [
            "kirocrew-dashboard/session_create",
            "kirocrew-dashboard/session_read_message",
            "kirocrew-dashboard/session_status",
            "kirocrew-dashboard/worker_capabilities",
        ]
        work_resources = [
            "kirocrew-work/accept_eval",
            "kirocrew-work/work_ask_record",
            "kirocrew-work/work_brief",
            "kirocrew-work/work_ledger_read",
            "kirocrew-work/work_ledger_rebuild",
            "kirocrew-work/work_ledger_record",
            "kirocrew-work/work_report",
        ]
        data = self._install(tmp_path, monkeypatch)
        assert data["permissions"] == {
            "rules": [
                {
                    "capability": "mcp",
                    "match": [*core_resources, *dashboard_resources, *work_resources],
                    "effect": "allow",
                }
            ]
        }
        assert "kirocrew-core/*" not in data["permissions"]["rules"][0]["match"]
        assert "kirocrew-dashboard/*" not in data["permissions"]["rules"][0]["match"]
        # The work server is narrowed the same way: a ``kirocrew-work/*`` wildcard
        # would grant verbs the tuple does not name, on the backend where nobody
        # reads ``allowedTools``.
        assert "kirocrew-work/*" not in data["permissions"]["rules"][0]["match"]

        governed = self._install(
            tmp_path,
            monkeypatch,
            may_auto_approve=lambda ref: ref != "@kirocrew-core/monitor_start",
        )
        assert governed["permissions"] == {
            "rules": [
                {
                    "capability": "mcp",
                    "match": [
                        *(r for r in core_resources if r != "kirocrew-core/monitor_start"),
                        *dashboard_resources,
                        *work_resources,
                    ],
                    "effect": "allow",
                }
            ]
        }

    def test_a_fully_governed_host_still_emits_the_permissions_key(self, tmp_path, monkeypatch):
        """``{"rules": []}`` when nothing qualifies — the key's PRESENCE loads the spec.

        Split from the test above once the dashboard grant meant a ceiling on one
        ref alone does not empty the rule list: without this, the empty-policy
        branch would have silently lost its coverage.
        """
        data = self._install(tmp_path, monkeypatch, may_auto_approve=lambda ref: False)
        assert data["permissions"] == {"rules": []}
        assert data["allowedTools"] == []

    def test_the_permissions_field_ignores_the_installed_kiro_cli(self, tmp_path, monkeypatch):
        """Written on an accepting release, withheld on a refusing or unknown one.

        The generated conductor spec gates its ``permissions`` write on the
        installed kiro-cli, sharing the default spec's gate: a kiro-cli whose
        schema predates the field would otherwise refuse the WHOLE spec and fall
        back to broader default grants. ``allowedTools`` is untouched either way
        -- it is the KAS-only projection that is withheld, not the grant list
        kiro-cli reads.
        """
        accepting = self._install(tmp_path, monkeypatch, cli_version="accepts")
        assert accepting.get("permissions"), "an accepting CLI must get the block"
        assert accepting["permissions"] != _INHERITED_PERMISSIONS
        assert accepting["permissions"] == derived_agent_permissions(
            accepting["allowedTools"], CONDUCTOR_AGENT_FILENAME
        )
        assert accepting["allowedTools"], "the grant list is never withheld"

        # No harness runs kiro-cli, so an old or unknown one left installed is not
        # a reader: the block is written whatever it reports.
        for refusing in ("refuses", "unknown"):
            data = self._install(tmp_path, monkeypatch, cli_version=refusing)
            assert data["permissions"] == accepting["permissions"]
            assert data["allowedTools"], "the grant list is never withheld"

    def test_withholding_a_grant_is_audit_logged(self, tmp_path, monkeypatch):
        """A withheld grant is a permission DECISION and must leave a record.

        Every other writer of an ``allowedTools`` list emits this event;
        ``strip_ungoverned_auto_approve`` names a silent pop as the one withhold
        path with no audit trail. Filtering silently here would make this
        installer exactly that path.

        The withheld ref must be named in the record, which after the per-verb
        narrowing means the VERB and not just the server — an operator reading
        "@kirocrew-core was withheld" could not tell which of 14 grants he lost.
        """
        calls: list[dict] = []

        class _Recorder:
            def log_api_access(self, **kw):
                calls.append(kw)

        monkeypatch.setattr(agent, "sel", lambda: _Recorder())
        self._install(
            tmp_path, monkeypatch, may_auto_approve=lambda ref: ref != "@kirocrew-core/select_crew"
        )
        withheld = [c for c in calls if c.get("operation") == "mcp_auto_approve_withheld"]
        assert len(withheld) == 1
        assert "@kirocrew-core/select_crew" in withheld[0]["resources"]
        assert withheld[0]["source"] == "_install_conductor_agent"

    def test_no_audit_event_when_nothing_is_withheld(self, tmp_path, monkeypatch):
        """An ungoverned host withholds nothing, so it records no decision."""
        calls: list[dict] = []

        class _Recorder:
            def log_api_access(self, **kw):
                calls.append(kw)

        monkeypatch.setattr(agent, "sel", lambda: _Recorder())
        self._install(tmp_path, monkeypatch)
        assert [c for c in calls if c.get("operation") == "mcp_auto_approve_withheld"] == []

    def test_audit_failure_does_not_break_the_install(self, tmp_path, monkeypatch):
        """The spec still lands when the audit sink is unavailable."""

        class _Broken:
            def log_api_access(self, **kw):
                raise RuntimeError("sel down")

        monkeypatch.setattr(agent, "sel", lambda: _Broken())
        data = self._install(
            tmp_path, monkeypatch, may_auto_approve=lambda ref: ref != "@kirocrew-core/select_crew"
        )
        assert "@kirocrew-core/select_crew" not in data["allowedTools"]
        assert data["allowedTools"] == [
            "session",
            "report",
            "tool_search",
            "@kirocrew-core/monitor_start",
            "@kirocrew-core/monitor_update",
            "@kirocrew-core/monitor_watch",
            "@kirocrew-core/monitor_inspect",
            "@kirocrew-core/monitor_stop",
            "@kirocrew-core/autonudge_stop",
            "@kirocrew-core/wait",
            "@kirocrew-core/schedule",
            "@kirocrew-core/list",
            "@kirocrew-core/cancel",
            "@kirocrew-core/resource_status",
            "@kirocrew-core/list_sessions",
            "@kirocrew-core/session_ledger_read",
            "@kirocrew-core/session_ledger_record",
            "@kirocrew-core/skill_search",
            "@kirocrew-core/skill_fetch",
            "@kirocrew-core/send_message",
            "@kirocrew-core/send_notification",
            "@kirocrew-core/ask_question",
            "@kirocrew-core/nothing_to_do",
            "@kirocrew-core/reset_conversation",
            "@kirocrew-dashboard/session_create",
            "@kirocrew-dashboard/session_read_message",
            "@kirocrew-dashboard/session_status",
            "@kirocrew-dashboard/worker_capabilities",
            "@kirocrew-work/work_ledger_read",
            "@kirocrew-work/work_ledger_record",
            "@kirocrew-work/work_ask_record",
            "@kirocrew-work/work_ledger_rebuild",
            "@kirocrew-work/work_brief",
            "@kirocrew-work/work_report",
            "@kirocrew-work/accept_eval",
        ]

    def test_skill_gates_the_plan_once_instead_of_interrogating(self):
        """The opening round must be ONE plan message, not a round of questions.

        The first live run opened with a clarification round: the previous
        wording ("restate the plan, wait for the user") left room for one ahead
        of the plan, and every question spent there is latency on work the
        conductor could have assumed and let the user correct. Pinned as a doc
        ratchet because the instruction, not the code, is what would drift.
        """
        text = skill_text((SKILL_DIR / "SKILL.md"))
        # What the conductor can settle itself is an assumption, not a question.
        assert "Decide, do not ask" in text
        assert "Assumptions" in text
        # And a goal that already authorizes execution must not be re-gated.
        assert "Skip the gate when the user already gave one" in text
        # A turn nobody typed has nobody to give the go-ahead, so it is not gated.
        assert "[cron notification" in text and "[sent by session" in text
        assert "Then stop and wait for exactly one go-ahead" not in text

    def test_skill_states_the_real_approval_cost(self):
        """The cost note must match the spec, or patrol plans for wrong prompts.

        The granted verbs run silently while `session_send` / `session_stop` and
        the bundled scripts prompt, so a skill that claimed either "everything
        prompts" or "nothing prompts" would have the conductor sizing its nudge
        interval around approvals it does not pay — or walking into ones it does.
        """
        text = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "**What prompts.** Granted by name" in text
        # Own-child sends and closes are auto-approved (tool_approval._conductor_own_child_call).
        assert (
            "`session_send` and `session_close` into a session you created do not prompt"
            " either (`agent.conductor_own_child_verbs`, on by default)"
        ) in text
        assert "aimed at any other session they prompt" in text
        assert "`work_dispatch` prompts once per item" in text
        assert (
            "`session_stop` (it discards the target's in-flight work), `execute_bash`"
            " and every other core tool prompt"
        ) in text
        # Its list of core verbs is the spec's own, name for name.
        verbs = re.search(r"these `@kirocrew-core` verbs only: (.+?)\. ", text)
        assert verbs is not None
        assert {f"@kirocrew-core/{verb}" for verb in re.findall(r"`(\w+)`", verbs[1])} == set(
            agent._CONDUCTOR_CORE_GRANTS
        )
        # The checks run as granted tools; only their shell fallback prompts.
        assert "`accept_eval` tool" in text
        assert "so every shell call prompts" in text

    def test_skill_never_blocks_a_wake_on_a_question_card(self):
        """A patrol wake has nobody at the keyboard, so a blocking card there stalls
        the loop for up to 30 minutes; an unassertable item gets a report to check
        instead of an invented ask.
        """
        skill = " ".join(skill_text((SKILL_DIR / "SKILL.md")).split())
        assert "references/rare-cases.md` before you act on it" in skill
        text = " ".join(
            (SKILL_DIR / "references" / "rare-cases.md").read_text(encoding="utf-8").split()
        )
        assert (
            "In a turn nobody typed (it opens with `[auto-nudge cycle`, `[work-ledger wake]`,"
            " `[sent by session` or `[headless run`, or a cron fired it), never call"
            " `ask_question`"
        ) in text
        assert "In a turn the user typed, ask with `ask_question`." in text
        assert "make it a `file` item (a report the worker writes)" in skill
        assert "treat it as a needs-human item" not in skill

    def test_skill_keeps_item_state_in_the_store_and_not_in_artifacts(self):
        """One record per item, in the one place the evaluator batch reads.

        Items also encoded into ``session_ledger`` artifacts would be a second record
        that can disagree with the one ``work_ledger_read`` returns.
        """
        text = skill_text((SKILL_DIR / "SKILL.md"))
        assert "Do not encode items into `session_ledger` artifacts" in text
        assert "ledger_entry" not in text
        # ``session_ledger`` still holds the conductor's OWN goal/phase/next, so
        # the skill has to keep naming it for that.
        assert "session_ledger_record" in text

    def test_spec_is_registered_as_kirocrew_owned(self):
        """Every managed spec registers in ``OWNED_KIRO_AGENT_FILES``.

        Three consumers key off that tuple (the Playwright convergence sweep,
        ``doctor``'s dead-path repair, connection minting). Absent from it, a
        conductor spec whose resolved MCP command path dies is classified as a
        foreign file and reported as unfixable instead of being repaired.
        """
        assert CONDUCTOR_AGENT_FILENAME in OWNED_KIRO_AGENT_FILES

    def test_builtin_skill_does_not_collide_with_the_delegation_skill(self):
        """The packaged skill must NOT be named ``conductor``.

        ``<skills>/conductor/SKILL.md`` was the delegation skill the retired
        ``agent.conductor_skill`` flag generated, and ``kirocrew setup`` still
        removes a file there whose bytes it wrote on old installs. A packaged
        skill sharing the name would be erased on an upgraded install.
        """
        assert SKILL_DIR.is_dir()
        assert not (_BUILTIN_SKILLS_DIR / "conductor").exists()
        assert "name: goal-conductor" in skill_text((SKILL_DIR / "SKILL.md"))

    def test_skill_gives_no_folder_guidance(self):
        """Dispatchers stop managing folders (rfc-crewmate-workers-under-the-crewmate.md,
        Design 6): the skill names no folder verb and dispatch passes no ``folder``.

        A doc ratchet, because the instruction, not the code, is what would drift
        back: a skill that told the conductor to file itself or its workers would
        call a verb its spec does not auto-approve, on a patrol cycle with nobody
        at the keyboard.
        """
        text = skill_text((SKILL_DIR / "SKILL.md"))
        assert "chat_folder_" not in text
        assert "<goal folder>" not in text and "<goal>/<agent>" not in text
        dispatch = (SKILL_DIR / "references" / "manual-dispatch.md").read_text(encoding="utf-8")
        assert "manual-dispatch.md" in text.split("### Dispatch a round")[1].split("### Patrol")[0]
        assert "2. `session_create`" in dispatch, "dispatch must reach the create"
        assert "and no `folder`" in dispatch, "dispatch must say it passes no folder"
        opening = text.split("### Round 0")[1].split("### Dispatch a round")[0]
        assert "**Do not manage folders.**" in opening

    def test_conductor_prompts_give_no_folder_guidance(self):
        """No dispatcher system prompt names a folder verb or a folder path."""
        from kiro_crew.agent_parts import spec_prompts

        for name in (
            "_CONDUCTOR_SYSTEM_PROMPT",
            "_PIPELINE_CONDUCTOR_SYSTEM_PROMPT",
            "_SECURITY_CONDUCTOR_SYSTEM_PROMPT",
            "_TEAM_LEAD_SYSTEM_PROMPT",
        ):
            prompt = getattr(spec_prompts, name)
            assert "chat_folder_" not in prompt, name
            assert "<goal folder>" not in prompt and "<audit>/<agent>" not in prompt, name

    def test_pr_checks_seed_may_name_the_prepare_pr_skill_by_path(self):
        """A ``pr_checks`` seed can point the worker at kirocrew-prepare-pr's SKILL.md.

        ``kirocrew-worker`` matches triggers only over a list its conductor passed
        (``session_create(skills=...)``), so a seed cannot rely on its wording to load
        ``kirocrew-prepare-pr`` in the worker session. The conductor naming the file is
        what makes the worker follow it. Pinned as an OPTIONAL hint, not a mandate: a user
        who does not want kirocrew-prepare-pr must not have it forced on every worker.
        """
        text = skill_text((SKILL_DIR / "SKILL.md"))
        dispatch = text.split("### Dispatch a round")[1].split("### Patrol")[0]
        flat = " ".join(dispatch.split())
        assert "`<crew-home>/skills/kirocrew-dev/kirocrew-prepare-pr/SKILL.md`" in flat
        assert "may name the PR procedure" in flat
        # Optional, by design.
        assert "Optional" in flat
        assert "must read" not in flat and "MUST read" not in flat


def _load_adapter():
    """Load the stdlib-only adapter without leaving bytecode in the skill tree.

    The script lives inside the checked-in skill dir (no package import path);
    loading it by file location is what lets a test assert on its internals.
    ``load_skill_script`` is the residue-guarded loader — a hand-rolled
    ``exec_module`` here would drop ``__pycache__`` beside the checked-in
    script, the exact side effect ``no-test-side-effects`` forbids.
    """
    return load_skill_script("_accept_eval_adapter_under_test", SCRIPT)


class TestAcceptEvaluatorInvariant:
    """No model-authored argv may reach subprocess.

    Constraining a spec-supplied argv (allowlist, basename check) never closes
    the class, because the script runs as an approved wrapper and Kiro Crew's
    denied-command floor cannot see the argv it receives on stdin. So the
    evaluator accepts no argv at all.
    """

    def test_pr_checks_builds_its_own_argv(self, monkeypatch):
        """The only exec path constructs argv from narrowly-typed fields."""
        mod = work_acceptance
        seen = []
        monkeypatch.setattr(mod, "_pr_is_draft", lambda pr, repo=None: False)
        monkeypatch.setattr(mod, "_pr_head", lambda pr, repo=None: None)
        monkeypatch.setattr(
            mod, "_run", lambda argv, cwd=None: (seen.append((argv, cwd)), ("pass", "ok"))[1]
        )
        verdict, _ = mod.evaluate(
            {"accept": {"kind": "pr_checks", "pr": 123, "repo": "owner/name"}}
        )
        assert verdict == "pass"
        assert seen == [(["gh", "pr", "checks", "123", "--repo", "owner/name"], None)]

    def test_run_refuses_a_command_it_did_not_build(self):
        """The internal guard fails closed if a handler ever leaks spec input."""
        mod = work_acceptance
        verdict, evidence = mod._run(["python3", "--version"])
        assert verdict == "refused"
        assert "not a command this script builds" in evidence
        assert mod._SELF_BUILT_COMMANDS == {"gh", "kirocrew", "git"}

    def test_the_draft_probe_refuses_a_command_it_did_not_build(self):
        """Same guard, reached through the probe's own seam."""
        mod = work_acceptance
        problem, proc = mod._exec(["python3", "--version"])
        assert proc is None
        assert problem[0] == "refused"
        assert "not a command this script builds" in problem[1]

    def test_no_spec_field_can_name_a_command(self):
        """Source ratchet: no handler may read an argv/command/shell spec field.

        A behavioural test only covers the kinds that exist today; this one fails
        if a future kind re-introduces the shape, which is the actual regression
        to prevent.
        """
        src = PRODUCT_SOURCE.read_text(encoding="utf-8")
        for banned in ('accept.get("argv")', 'accept.get("command")', 'accept.get("shell")'):
            assert banned not in src, f"a spec field must never name a command: {banned}"

    def test_pr_checks_rejects_a_non_integer_pr(self):
        """Including bool, which is an int subclass and would render as 'True'."""
        mod = work_acceptance
        for bad in ("123", True, None, 12.5):
            verdict, evidence = mod.evaluate({"accept": {"kind": "pr_checks", "pr": bad}})
            assert verdict == "error", bad
            assert "integer pr" in evidence


class TestAcceptEvaluator:
    def _run(self, items):
        stdout = StringIO()
        assert work_acceptance.main(StringIO(json.dumps({"items": items})), stdout) == 0
        return {r["id"]: r for r in json.loads(stdout.getvalue())["results"]}

    def test_verdict_vocabulary_across_kinds(self, tmp_path):
        exists = tmp_path / "made"
        exists.write_text("x", encoding="utf-8")
        out = self._run(
            [
                {"id": "have", "accept": {"kind": "file", "path": str(exists), "exists": True}},
                {
                    "id": "miss",
                    "accept": {"kind": "file", "path": str(tmp_path / "no"), "exists": True},
                },
                {"id": "human", "accept": {"kind": "human_approval"}},
                {"id": "junk", "accept": {"kind": "wat"}},
                {"id": "nopath", "accept": {"kind": "file"}},
            ]
        )
        assert out["have"]["verdict"] == "pass"
        assert out["miss"]["verdict"] == "fail"
        assert out["human"]["verdict"] == "pending"
        assert out["junk"]["verdict"] == "error"
        assert out["nopath"]["verdict"] == "error"

    def test_file_rejects_a_non_boolean_exists(self, tmp_path):
        """``bool()`` coercion would read ``{"exists": "false"}`` as ``True``.

        A truthy ``"false"`` turns an absence check into a presence check. ``1``/``0``
        are refused too, matching the ``pr`` guard that refuses ``bool`` as ``int``.
        """
        mod = work_acceptance
        present = tmp_path / "made"
        present.write_text("x", encoding="utf-8")
        for bad in ("false", "true", 1, 0, None):
            verdict, evidence = mod.evaluate(
                {"accept": {"kind": "file", "path": str(present), "exists": bad}}
            )
            assert verdict == "error", bad
            assert "boolean exists" in evidence

    def test_file_absent_exists_key_still_defaults_to_presence_check(self, tmp_path):
        """The default is unchanged: no ``exists`` key means ``exists: true``."""
        mod = work_acceptance
        present = tmp_path / "made"
        present.write_text("x", encoding="utf-8")
        verdict, _ = mod.evaluate({"accept": {"kind": "file", "path": str(present)}})
        assert verdict == "pass"
        verdict, _ = mod.evaluate({"accept": {"kind": "file", "path": str(tmp_path / "no")}})
        assert verdict == "fail"

    def test_file_real_booleans_still_work(self, tmp_path):
        """Regression floor: genuine ``True``/``False`` keep their semantics."""
        mod = work_acceptance
        present = tmp_path / "made"
        present.write_text("x", encoding="utf-8")
        missing = tmp_path / "no"
        cases = [
            (present, True, "pass"),
            (present, False, "fail"),
            (missing, True, "fail"),
            (missing, False, "pass"),
        ]
        for path, want, expected in cases:
            verdict, _ = mod.evaluate(
                {"accept": {"kind": "file", "path": str(path), "exists": want}}
            )
            assert verdict == expected, (path.name, want)

    def test_the_cmd_kind_is_refused_and_says_what_to_use(self):
        """A conductor carrying an older skill gets guidance, not 'unknown kind'.

        `cmd` is a removed kind, so it is named explicitly: the refusal
        points at `pr_checks` and notes it already covers "the tests pass",
        since CI runs them.
        """
        out = self._run(
            [{"id": "old", "accept": {"kind": "cmd", "argv": ["git", "reset", "--hard"]}}]
        )
        assert out["old"]["verdict"] == "refused"
        assert "may not name a command" in out["old"]["evidence"]
        assert "pr_checks" in out["old"]["evidence"]

    def test_a_non_object_item_does_not_abort_the_run(self):
        """ID extraction is inside the per-item guard.

        ``{"items": [1, {...}]}`` raises on ``.get`` before the handler runs; if
        that raise escaped, every sibling verdict would be lost.
        """
        out = self._run([1, "nope", {"id": "fine", "accept": {"kind": "human_approval"}}])
        assert out["fine"]["verdict"] == "pending"
        assert out["#0"]["verdict"] == "error"
        assert out["#1"]["verdict"] == "error"
        assert "JSON object" in out["#0"]["evidence"]

    def test_malformed_stdin_is_a_clean_exit_2(self):
        stdout = StringIO()
        assert work_acceptance.main(StringIO("not json"), stdout) == 2
        assert json.loads(stdout.getvalue())["error"].startswith("stdin must be JSON")

    def test_internal_evaluator_defect_is_not_misreported_as_bad_stdin(self, monkeypatch):
        def _boom(_payload):
            raise RuntimeError("sentinel evaluator defect")

        monkeypatch.setattr(work_acceptance, "evaluate_payload", _boom)
        with pytest.raises(RuntimeError, match="sentinel evaluator defect"):
            work_acceptance.main(StringIO('{"items": []}'), StringIO())


class TestDraftPullRequest:
    """A draft PR whose checks stay PENDING is ``refused``, and only then.

    The probe explains a pending verdict rather than pre-empting the check, so a
    draft whose checks resolve is judged on them and pass/fail cost no probe.
    """

    def _wire(self, monkeypatch, script):
        seen: list[list[str]] = []

        def _fake_run(argv, **kwargs):
            if "headRefOid" in argv:  # the head probes: test_accept_eval_binding.py
                return subprocess.CompletedProcess(argv, 0, "a" * 40, "")
            seen.append(list(argv))
            rc, out, err = script[len(seen) - 1]
            return subprocess.CompletedProcess(argv, rc, out, err)

        monkeypatch.setattr(work_acceptance.subprocess, "run", _fake_run)
        return seen

    def test_a_pending_draft_is_refused(self, monkeypatch):
        seen = self._wire(monkeypatch, [(8, "3 checks still running", ""), (0, "true\n", "")])
        verdict, evidence = work_acceptance.evaluate(
            {"accept": {"kind": "pr_checks", "pr": 123, "repo": "owner/name"}}
        )
        assert verdict == "refused"
        assert "PR #123 is a draft" in evidence
        assert "mark it ready for review" in evidence
        assert seen[0] == ["gh", "pr", "checks", "123", "--repo", "owner/name"]
        assert seen[1] == [
            "gh",
            "pr",
            "view",
            "123",
            "--repo",
            "owner/name",
            "--json",
            "isDraft",
            "-q",
            ".isDraft",
        ]

    @pytest.mark.parametrize("first", [(0, "all checks pass", ""), (1, "2 checks failing", "")])
    def test_a_resolved_run_is_never_probed(self, monkeypatch, first):
        seen = self._wire(monkeypatch, [first])
        verdict, _ = work_acceptance.evaluate({"accept": {"kind": "pr_checks", "pr": 123}})
        assert verdict == ("pass" if first[0] == 0 else "fail")
        assert len(seen) == 1

    def test_a_non_draft_pr_still_reports_pending(self, monkeypatch):
        seen = self._wire(monkeypatch, [(8, "still running", ""), (0, "false", "")])
        verdict, evidence = work_acceptance.evaluate({"accept": {"kind": "pr_checks", "pr": 7}})
        assert (verdict, "still running" in evidence) == ("pending", True)
        assert seen[1] == ["gh", "pr", "view", "7", "--json", "isDraft", "-q", ".isDraft"]

    @pytest.mark.parametrize(
        "probe", [(1, "", "no pull requests found"), (0, "", ""), (0, "null", "")]
    )
    def test_a_probe_that_cannot_answer_leaves_the_pending_standing(self, monkeypatch, probe):
        self._wire(monkeypatch, [(8, "still running", ""), probe])
        verdict, _ = work_acceptance.evaluate({"accept": {"kind": "pr_checks", "pr": 9}})
        assert verdict == "pending"


class TestAcceptEvaluatorAdapter:
    def _wire(self, monkeypatch, script):
        """Feed work_acceptance's subprocess.run scripted results, newest call
        last; record the argvs. Same shape as TestDraftPullRequest._wire — the
        ratchet test below evaluates through work_acceptance, not the script."""
        seen: list[list[str]] = []

        def _fake_run(argv, **kwargs):
            if "headRefOid" in argv:
                return subprocess.CompletedProcess(argv, 0, "a" * 40, "")
            seen.append(list(argv))
            rc, out, err = script[len(seen) - 1]
            return subprocess.CompletedProcess(argv, rc, out, err)

        monkeypatch.setattr(work_acceptance.subprocess, "run", _fake_run)
        return seen

    def test_adapter_invokes_only_the_fixed_product_command(self, monkeypatch):
        adapter = _load_adapter()
        seen = {}

        class _Result:
            returncode = 23

        def _run(argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            return _Result()

        monkeypatch.setattr(adapter.subprocess, "run", _run)
        assert adapter.main() == 23
        assert seen["argv"] == ("kirocrew", "_acceptance-evaluate")
        assert seen["kwargs"]["stdin"] is sys.stdin
        assert seen["kwargs"]["stdout"] is sys.stdout
        assert seen["kwargs"]["stderr"] is sys.stderr
        assert seen["kwargs"]["shell"] is False
        assert seen["kwargs"]["check"] is False

    def test_generic_python_adapter_reaches_the_product_cli(self, tmp_path):
        """The installed skill cannot import the package, so exercise its real seam."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        launcher = bin_dir / "kirocrew"
        launcher.write_text(
            "#!" + sys.executable + "\n"
            "import os, sys\n"
            "os.execv(sys.executable, [sys.executable, '-m', 'kiro_crew', "
            "'_acceptance-evaluate'])\n",
            encoding="utf-8",
        )
        launcher.chmod(0o700)
        env = {
            **os.environ,
            "PATH": str(bin_dir),
            "PYTHONPATH": str(PRODUCT_SRC_ROOT),
            "KIROCREW_HOME": str(tmp_path / "home"),
        }
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps({"items": [{"id": "human", "accept": {"kind": "human_approval"}}]}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)["results"] == [
            {
                "id": "human",
                "verdict": "pending",
                "evidence": "awaiting human approval - not machine-checkable",
            }
        ]

    def test_the_skill_prose_names_the_verdict_this_evaluator_returns(self, monkeypatch):
        """Doc ratchet: ``SKILL.md`` and this script must agree on a pending draft.

        The conductor acts on the prose, so the verdict word comes from RUNNING the
        evaluator and the skill's draft sentences are held to it.
        """
        mod = work_acceptance
        self._wire(monkeypatch, [(8, "still running", ""), (0, "true", "")])
        verdict, _ = mod.evaluate({"accept": {"kind": "pr_checks", "pr": 9}})
        assert verdict == "refused", "the ratchet below pins the doc to THIS word"

        body = skill_text((SKILL_DIR / "SKILL.md")) + (
            SKILL_DIR / "references" / "acceptance-kinds.md"
        ).read_text(encoding="utf-8")
        draft_sentences = [
            " ".join(s.split()) for s in re.split(r"(?<=[.!?])\s+", body) if "draft" in s.lower()
        ]
        assert draft_sentences, "the skill says nothing about a draft PR"
        assert any(
            f"`{verdict}`" in s for s in draft_sentences
        ), f"no draft sentence in SKILL.md names the `{verdict}` verdict the script returns"
        for sentence in draft_sentences:
            assert not re.search(
                r"(?:stays|remains|answers?|comes back|returns|waits for)\s+`pending`",
                sentence,
            ), f"SKILL.md still promises a pending wait on a draft: {sentence}"
            assert "never pass" not in sentence, (
                "a draft whose checks RESOLVE is judged on them, so it can pass: " + sentence
            )
        # The other half of the fact, which drifted with the first: a draft whose
        # checks RESOLVE is judged on them, so it can pass. Matched loosely - the
        # ratchet is on the fact surviving a rewrite, not on one phrasing of it.
        assert any(
            "resolved" in s.lower() and "pass" in s.lower() for s in draft_sentences
        ), "SKILL.md must keep the exception: a draft whose checks resolve green passes"


class TestUsageInsteadOfBlockingOnStdin:
    """No input means print usage and exit 2, never a read that hangs.

    Run on a terminal or with ``--help``, the product evaluator's stdin read
    blocks until the caller's tool timeout: an approval spent, no output, and
    nothing that says the input goes on stdin.
    """

    def test_help_exits_2_with_usage_on_stderr(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            input="",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert proc.returncode == 2
        assert proc.stdout == ""
        assert "Usage:" in proc.stderr
        assert "accept_eval.py < items.json" in proc.stderr
        # Usage, not the module's rationale paragraph.
        assert "The adapter is stdlib-only" not in proc.stderr

    def test_help_runs_no_subprocess_and_reads_no_stdin(self, monkeypatch):
        mod = _load_adapter()

        def _forbidden(*args, **kwargs):
            raise AssertionError("--help must not run a subprocess")

        monkeypatch.setattr(mod.subprocess, "run", _forbidden)
        stdin = _RefusingStdin()
        monkeypatch.setattr(mod.sys, "stdin", stdin)
        for flag in ("-h", "--help"):
            monkeypatch.setattr(mod.sys, "argv", ["accept_eval.py", flag])
            assert mod.main() == 2
        assert stdin.read_calls == 0

    def test_a_tty_stdin_prints_usage_instead_of_reading(self, monkeypatch):
        mod = _load_adapter()
        stdin = _RefusingStdin(tty=True)
        monkeypatch.setattr(mod.sys, "stdin", stdin)
        monkeypatch.setattr(mod.sys, "argv", ["accept_eval.py"])
        assert mod.main() == 2
        assert stdin.read_calls == 0

    def test_a_stdin_that_cannot_answer_isatty_is_not_treated_as_a_tty(self, monkeypatch):
        """Piped input must keep working when ``isatty`` raises (closed stdin)."""
        mod = _load_adapter()

        class _Broken:
            def isatty(self):
                raise ValueError("I/O operation on closed file")

        monkeypatch.setattr(mod.sys, "stdin", _Broken())
        assert mod._stdin_is_a_tty() is False

    def test_main_takes_no_injected_argv(self):
        """``main`` reads ``sys.argv`` like the entry point that calls it.

        An ``argv`` parameter had zero non-test consumers - the tests were its
        only caller, and a parameter that exists to be passed by its own tests
        is a seam the shipped script does not have.
        """
        mod = _load_adapter()
        assert list(inspect.signature(mod.main).parameters) == []

    def test_usage_is_sliced_from_the_docstring_not_duplicated(self):
        """One source for the contract, so help cannot drift from the module."""
        mod = _load_adapter()
        usage = mod._usage_text()
        assert usage in (mod.__doc__ or "")
        # The anchors the slice depends on must both stay present, and the
        # opening one must stay unique inside the docstring or the slice moves.
        doc = mod.__doc__ or ""
        assert doc.count("Usage:") == 1
        assert "The adapter is stdlib-only" in doc


class _RefusingStdin:
    """A stdin that counts reads. ``isatty`` is configurable.

    It returns "" rather than raising, because ``main`` catches every
    ``Exception`` around ``json.load`` and would convert a raise into the same
    exit 2 the usage path returns - hiding a gate that stopped working. The
    count is what the assertion reads.
    """

    def __init__(self, tty=False):
        self._tty = tty
        self.read_calls = 0

    def isatty(self):
        return self._tty

    def read(self, *args, **kwargs):
        self.read_calls += 1
        return ""
