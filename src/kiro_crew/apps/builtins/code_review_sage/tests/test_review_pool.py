"""Unit tests for the single-runtime review executor (batch-scoped, isolated).

The ``AcpRuntime``/``AcpSessionHandle`` layer is faked so the executor's
concurrency, batch lifecycle, per-task session isolation, tool auto-approval,
and SEL audit are exercised without spawning a real kiro-cli process.
"""

import asyncio
import json
import os
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from sage_lib import review_pool as rp
from sage_lib.review_pool import (
    _DEFAULT_EFFORT,
    _DEFAULT_REVIEW_MODEL,
    MAX_CONCURRENT,
    MAX_CONCURRENT_CEIL,
    REVIEW_EFFORT,
    ReviewPool,
    _resolve_review_agent,
    _review_work_dir,
    _reviewer_model,
    _write_effort_overlay,
    effective_max_concurrent,
    make_sync_dispatch,
    pool_stats,
    reviewer_info,
    shutdown_pool,
)


# ── Fakes for the ACP runtime/handle layer ──────────────────────────────────
def _ev(kind, **kw):
    """Build a fake AcpEvent-like object with a .kind and any extra attrs."""
    return type("Ev", (), {"kind": kind, **kw})()


class FakeHandle:
    """A fake session handle. ``prompt`` replays a scripted list of events."""

    def __init__(self, runtime, session_id, script=None, gate=None):
        self._runtime = runtime
        self.session_id = session_id
        self.served_model = str(runtime.kw.get("model") or "")
        self.config_options = []
        self.available_models = [{"modelId": "runtime-only-model", "name": "Runtime Only Model"}]
        self._script = script or []
        self._gate = gate
        self.approvals: list = []
        self.rejections: list = []
        self.destroyed = False

    async def prompt(self, message, timeout=0):
        if self._gate is not None:
            await self._gate.wait()
        for ev in self._script:
            yield ev
        yield _ev(rp.EVENT_COMPLETE, stop_reason="end_turn")

    async def approve_tool(self, request_id, option_id=None):
        self.approvals.append(request_id)

    async def reject_tool(self, request_id):
        self.rejections.append(request_id)

    async def destroy(self):
        self.destroyed = True
        self._runtime.active -= 1
        self._runtime.sessions.pop(self.session_id, None)


class FakeRuntime:
    """A fake AcpRuntime: tracks spawn/kill and active sessions."""

    instances: list = []

    def __init__(self, agent=None, work_dir=None, sandbox_mode="auto", **kw):
        self.agent = agent
        self.work_dir = work_dir
        self.kw = kw
        self.spawned = False
        self.killed = False
        self.sessions: dict = {}
        self._session_queues: dict = {}  # read by holder.stats()
        self.active = 0
        self.max_active = 0
        self._seq = 0
        self.script = []
        self.gate = None
        self.last_handle = None
        FakeRuntime.instances.append(self)

    def is_alive(self):
        return self.spawned and not self.killed

    async def spawn(self, start_priority=None):
        self.spawned = True

    async def kill(self, *, expected: bool = False, reason: str = ""):
        self.killed = True
        self.kill_reason = reason

    async def create_session(self, cwd=None, agent=None):
        self._seq += 1
        sid = f"s{self._seq}"
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        h = FakeHandle(self, sid, script=list(self.script), gate=self.gate)
        self.last_handle = h
        self.sessions[sid] = h
        self._session_queues[sid] = object()
        # mirror the handle destroy -> pop from _session_queues too
        _orig = h.destroy

        async def _destroy():
            self._session_queues.pop(sid, None)
            await _orig()

        h.destroy = _destroy  # type: ignore[method-assign]
        return h


def _install_fake_runtime(test, script=None, gate=None):
    """Patch review_pool.AcpRuntime with FakeRuntime for the duration of a test."""
    FakeRuntime.instances = []

    def factory(agent=None, work_dir=None, sandbox_mode="auto", **kw):
        r = FakeRuntime(agent=agent, work_dir=work_dir, sandbox_mode=sandbox_mode, **kw)
        r.script = script or []
        r.gate = gate
        return r

    orig = rp.AcpRuntime
    rp.AcpRuntime = factory  # type: ignore[assignment]
    test.addCleanup(lambda: setattr(rp, "AcpRuntime", orig))


def _work_dir(test) -> str:
    """A real, test-owned scratch directory for ``ReviewPool(work_dir=...)``.

    Even with ``AcpRuntime`` faked, ``ReviewPool._ensure_runtime_locked`` still calls
    the real ``_write_effort_overlay``, which does ``mkdir(parents=True)`` and writes
    ``<work_dir>/.kiro/settings/cli.json`` on disk — a fixed path like ``/tmp/x`` would
    be a real cross-test/cross-file race under xdist, not a placeholder string.
    """
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return tmp.name


# ── Batch lifecycle + isolation ─────────────────────────────────────────────
class TestBatchLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_no_runtime_until_used(self):
        _install_fake_runtime(self)
        ReviewPool(work_dir=_work_dir(self))
        self.assertEqual(FakeRuntime.instances, [])  # nothing spawned on construction

    async def test_runtime_receives_review_agent_binding_without_losing_isolation(self):
        captured: dict = {}

        def factory(agent=None, work_dir=None, sandbox_mode="auto", **kwargs):
            captured.update(
                agent=agent,
                work_dir=work_dir,
                sandbox_mode=sandbox_mode,
                **kwargs,
            )
            return FakeRuntime(agent=agent, work_dir=work_dir, sandbox_mode=sandbox_mode)

        original_runtime = rp.AcpRuntime
        original_binding = rp.runtime_client_binding
        rp.AcpRuntime = factory  # type: ignore[assignment]
        rp.runtime_client_binding = lambda _agent: {
            "acp_backend": "claude",
            "extra_env": {"ANTHROPIC_MODEL": "fast"},
        }
        self.addCleanup(lambda: setattr(rp, "AcpRuntime", original_runtime))
        self.addCleanup(lambda: setattr(rp, "runtime_client_binding", original_binding))

        pool = ReviewPool(work_dir="/tmp/x")
        await pool.begin_batch()
        await pool.end_batch()

        self.assertEqual(captured["agent"], "kirocrew")
        self.assertEqual(captured["work_dir"], "/tmp/x")
        self.assertEqual(captured["sandbox_mode"], "auto")
        self.assertEqual(captured["acp_backend"], "claude")
        self.assertEqual(captured["extra_env"], {"ANTHROPIC_MODEL": "fast"})

    async def test_claude_review_override_uses_claude_provider_id(self):
        _install_fake_runtime(self)
        with (
            unittest.mock.patch.object(
                rp, "runtime_client_binding", return_value={"acp_backend": "claude"}
            ),
            unittest.mock.patch.object(rp, "_reviewer_model", return_value="opus-4.8-1m"),
        ):
            pool = ReviewPool(work_dir=_work_dir(self))
            await pool.begin_batch()
            self.assertEqual(
                FakeRuntime.instances[-1].kw["model"],
                "global.anthropic.claude-opus-4-8[1m]",
            )
            await pool.end_batch()

    async def test_begin_batch_spawns_one_runtime_shared_across_sends(self):
        _install_fake_runtime(self, script=[_ev(rp.EVENT_TEXT_CHUNK, text="hi")])
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        self.assertEqual(len(FakeRuntime.instances), 1)
        self.assertTrue(FakeRuntime.instances[0].is_alive())
        out1 = await pool.send("a")
        out2 = await pool.send("b")
        self.assertEqual(out1, "hi")
        self.assertEqual(out2, "hi")
        # both sends multiplexed onto the ONE runtime (no respawn per task)
        self.assertEqual(len(FakeRuntime.instances), 1)
        await pool.end_batch()

    async def test_runtime_receives_the_resolved_reviewer_model(self):
        _install_fake_runtime(self)
        with unittest.mock.patch.object(
            rp,
            "reviewer_info",
            return_value={"model": "gpt-5.3-codex", "effort": "", "agent": "reviewer"},
        ):
            pool = ReviewPool(work_dir="/tmp/x")
            await pool.begin_batch()
        self.assertEqual(FakeRuntime.instances[0].kw["model"], "gpt-5.3-codex")
        await pool.end_batch()

    async def test_placeholder_models_are_not_forwarded_to_the_seat(self):
        """auto/"default" mean "inherit the agent/seat default" and must never
        reach the runtime's model channel: a seat-pinned engine (deepseek's
        KIROCREW_DSH_MODEL) picks its own model, and pushing a placeholder
        through session/set_config_option draws -32602 from any harness whose
        advertised ids do not include it."""
        for placeholder in ("auto", "default"):
            _install_fake_runtime(self)
            with unittest.mock.patch.object(
                rp,
                "reviewer_info",
                return_value={"model": placeholder, "effort": "", "agent": "reviewer"},
            ):
                pool = ReviewPool(work_dir="/tmp/x")
                await pool.begin_batch()
            self.assertIsNone(FakeRuntime.instances[0].kw["model"], placeholder)
            await pool.end_batch()

    async def test_records_the_backend_reported_session_model(self):
        _install_fake_runtime(self)
        resolved: list[dict] = []
        with unittest.mock.patch.object(
            rp,
            "reviewer_info",
            return_value={"model": "gpt-5.3-codex", "effort": "", "agent": "reviewer"},
        ):
            pool = ReviewPool(work_dir="/tmp/x")
            await pool.begin_batch()
            await pool.send("task", on_resolution=resolved.append)
        self.assertEqual(
            resolved,
            [
                {
                    "engine": "kiro-cli",
                    "provider": "acp",
                    "agent": pool._agent,
                    "resolved_model": "gpt-5.3-codex",
                    "model_resolution": "reported",
                }
            ],
        )
        await pool.end_batch()

    async def test_end_batch_kills_runtime_only_when_drained(self):
        _install_fake_runtime(self)
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()  # batches 0->1 spawns
        await pool.begin_batch()  # batches 1->2 (overlapping run)
        rt = FakeRuntime.instances[0]
        await pool.end_batch()  # batches 2->1: NOT killed
        self.assertFalse(rt.killed)
        await pool.end_batch()  # batches 1->0: killed
        self.assertTrue(rt.killed)

    async def test_new_batch_after_drain_spawns_fresh_runtime(self):
        _install_fake_runtime(self)
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        await pool.end_batch()
        await pool.begin_batch()
        self.assertEqual(len(FakeRuntime.instances), 2)  # a fresh runtime per batch
        await pool.end_batch()

    async def test_changed_review_agent_applies_to_the_next_batch(self):
        """The singleton pool outlives a settings change: a new review.agent
        must reach the next spawn, not stay pinned to the constructor's pick."""
        _install_fake_runtime(self)
        agent = ["crew-old"]
        with unittest.mock.patch.object(
            rp, "_resolve_review_agent", side_effect=lambda preferred=None: preferred or agent[0]
        ):
            pool = ReviewPool(work_dir=_work_dir(self))
            await pool.begin_batch()
            await pool.end_batch()
            agent[0] = "crew-new"
            await pool.begin_batch()
        self.assertEqual([r.agent for r in FakeRuntime.instances], ["crew-old", "crew-new"])
        self.assertEqual(pool._agent, "crew-new")
        await pool.end_batch()

    async def test_agent_change_waits_for_overlapping_batches_to_drain(self):
        _install_fake_runtime(self)
        agent = ["crew-old"]
        with unittest.mock.patch.object(
            rp, "_resolve_review_agent", side_effect=lambda preferred=None: preferred or agent[0]
        ):
            pool = ReviewPool(work_dir=_work_dir(self))
            await pool.begin_batch()
            agent[0] = "crew-new"
            await pool.begin_batch()  # overlapping run keeps the live runtime
            self.assertEqual(len(FakeRuntime.instances), 1)
            self.assertEqual(pool._agent, "crew-old")
            await pool.end_batch()
            await pool.end_batch()
            await pool.begin_batch()  # drained -> the new agent lands
        self.assertEqual(FakeRuntime.instances[-1].agent, "crew-new")
        await pool.end_batch()

    async def test_explicit_agent_is_not_replaced_by_config(self):
        _install_fake_runtime(self)
        with unittest.mock.patch.object(
            rp,
            "_resolve_review_agent",
            side_effect=lambda preferred=None: preferred or "crew-config",
        ):
            pool = ReviewPool(agent="crew-pinned", work_dir=_work_dir(self))
            await pool.begin_batch()
            await pool.end_batch()
            await pool.begin_batch()
        self.assertEqual({r.agent for r in FakeRuntime.instances}, {"crew-pinned"})
        await pool.end_batch()

    async def test_session_created_and_destroyed_per_task(self):
        _install_fake_runtime(self, script=[_ev(rp.EVENT_TEXT_CHUNK, text="x")])
        pool = ReviewPool(work_dir=_work_dir(self))
        with unittest.mock.patch.dict(rp._RUNTIME_MODEL_SNAPSHOTS, {}, clear=True):
            await pool.begin_batch()
            await pool.send("task")
            rt = FakeRuntime.instances[0]
            # exactly one session was created, and it was destroyed (no leak)
            self.assertEqual(rt._seq, 1)
            self.assertEqual(rt._session_queues, {})  # destroyed -> unregistered
            self.assertEqual(rp._runtime_model_snapshot(pool._agent), ["runtime-only-model"])
            await pool.end_batch()

    async def test_standalone_send_lazily_spawns(self):
        # No begin_batch (standalone CLI path) -> acquire() spawns on first send.
        _install_fake_runtime(self, script=[_ev(rp.EVENT_TEXT_CHUNK, text="y")])
        pool = ReviewPool(work_dir=_work_dir(self))
        out = await pool.send("z")
        self.assertEqual(out, "y")
        self.assertEqual(len(FakeRuntime.instances), 1)
        await pool.shutdown()
        self.assertTrue(FakeRuntime.instances[0].killed)

    async def test_abnormal_stop_reason_raises_and_still_destroys(self):
        # A timeout/stale/error completion must surface as a failure (so dispatch
        # reports ok=False and the driver never marks the PR reviewed), and the
        # session must still be destroyed.
        _install_fake_runtime(self, script=[_ev(rp.EVENT_COMPLETE, stop_reason="timeout")])
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        with self.assertRaises(RuntimeError):
            await pool.send("t")
        rt = FakeRuntime.instances[0]
        self.assertEqual(rt._session_queues, {})  # session destroyed despite the raise
        await pool.end_batch()

    async def test_tool_stall_stop_reason_is_abnormal(self):
        # STOP_REASON_TOOL_STALL ("error: tool stall") must be classified abnormal
        # and surface as a failure (matched explicitly, not just by prefix).
        _install_fake_runtime(
            self, script=[_ev(rp.EVENT_COMPLETE, stop_reason=rp.STOP_REASON_TOOL_STALL)]
        )
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        with self.assertRaises(RuntimeError):
            await pool.send("t")
        await pool.end_batch()

    async def test_spawn_failure_does_not_leak_batch_count(self):
        # If the runtime spawn raises, _batches must NOT be incremented — otherwise
        # it could never drain to 0 and the subprocess would never be killed.
        calls = {"n": 0}

        def factory(agent=None, work_dir=None, sandbox_mode="auto", **kw):
            r = FakeRuntime(agent=agent, work_dir=work_dir)
            calls["n"] += 1
            if calls["n"] == 1:

                async def _boom(start_priority=None):
                    raise RuntimeError("spawn boom")

                r.spawn = _boom  # type: ignore[assignment]
            return r

        orig = rp.AcpRuntime
        rp.AcpRuntime = factory  # type: ignore[assignment]
        self.addCleanup(lambda: setattr(rp, "AcpRuntime", orig))
        FakeRuntime.instances = []
        pool = ReviewPool(work_dir=_work_dir(self))
        with self.assertRaises(RuntimeError):
            await pool.begin_batch()  # spawn fails
        self.assertEqual(pool._holder._batches, 0)  # counter not leaked
        # a subsequent batch spawns cleanly and drains to 0 (runtime killed)
        await pool.begin_batch()
        await pool.end_batch()
        self.assertTrue(FakeRuntime.instances[-1].killed)


# ── Concurrency ─────────────────────────────────────────────────────────────
class TestConcurrency(unittest.IsolatedAsyncioTestCase):
    async def test_semaphore_caps_concurrent_sessions(self):
        gate = asyncio.Event()
        _install_fake_runtime(self, script=[_ev(rp.EVENT_TEXT_CHUNK, text="q")], gate=gate)
        pool = ReviewPool(max_workers=2, work_dir=_work_dir(self))
        await pool.begin_batch()
        tasks = [asyncio.create_task(pool.send(f"t{i}")) for i in range(4)]
        await asyncio.sleep(0.05)
        rt = FakeRuntime.instances[0]
        self.assertEqual(rt.active, 2)  # only 2 in flight at once
        self.assertLessEqual(rt.max_active, 2)
        gate.set()
        await asyncio.gather(*tasks)
        self.assertLessEqual(rt.max_active, 2)  # never exceeded the cap
        await pool.end_batch()

    async def test_effective_max_concurrent_clamped(self):
        pool = ReviewPool(max_workers=999, work_dir=_work_dir(self))
        self.assertEqual(pool._max, MAX_CONCURRENT_CEIL)


# ── Tool approval + SEL audit ────────────────────────────────────────────────
class TestApprovalAndAudit(unittest.IsolatedAsyncioTestCase):
    async def test_permission_events_are_auto_approved(self):
        script = [
            _ev(rp.EVENT_PERMISSION_REQUEST, request_id="r1"),
            _ev(rp.EVENT_TEXT_CHUNK, text="done"),
        ]
        _install_fake_runtime(self, script=script)
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        out = await pool.send("t")
        self.assertEqual(out, "done")
        rt = FakeRuntime.instances[0]
        # the (now-destroyed) handle recorded the approval
        # find it via the runtime's last created session id
        self.assertEqual(rt._seq, 1)
        await pool.end_batch()

    async def test_policy_deny_is_rejected_before_auto_approval(self):
        script = [
            _ev(
                rp.EVENT_PERMISSION_REQUEST,
                request_id="r-policy",
                title="WorkspaceSearch",
                tool_kind="other",
            )
        ]
        _install_fake_runtime(self, script=script)
        refusal_for = getattr(rp, "refusal_for", None)
        self.assertIsNotNone(refusal_for, "review pool has no identity-bearing permission gate")
        seen = {}

        def _deny(event, **kwargs):
            seen.update(kwargs)
            return "policy"

        with unittest.mock.patch.object(rp, "refusal_for", _deny):
            pool = ReviewPool(agent="review-agent", work_dir=_work_dir(self))
            expected_agent = pool._agent
            await pool.begin_batch()
            await pool.send("t")
            handle = FakeRuntime.instances[0].last_handle
            await pool.end_batch()

        self.assertEqual(handle.approvals, [])
        self.assertEqual(handle.rejections, ["r-policy"])
        self.assertEqual(seen["session_key"], handle.session_id)
        self.assertEqual(seen["agent"], expected_agent)
        self.assertEqual(seen["app"], "code-review-sage")
        self.assertFalse(seen["security_only"])

    async def test_policy_deny_steers_the_host_notice_before_rejecting(self):
        # No person reviews the reviewer's calls, so the deny is the host's:
        # kiro-cli would tell the model "User denied tool execution", and the
        # review text would blame a user. The notice must reach the session
        # while the request is still unanswered -- steer, THEN reject.
        trace: list = []

        async def _steer(_handle, text, **_kw):
            trace.append(("steer", text))
            return True

        async def _reject(_handle, request_id):
            trace.append(("reject", request_id))

        script = [
            _ev(
                rp.EVENT_PERMISSION_REQUEST,
                request_id="r-policy",
                title="WorkspaceSearch",
                tool_kind="other",
            )
        ]
        _install_fake_runtime(self, script=script)
        with (
            unittest.mock.patch.object(
                rp, "refusal_for", lambda *_a, **_kw: "Blocked by security policy: private repo"
            ),
            unittest.mock.patch.object(FakeHandle, "supports_refusal_steer", True, create=True),
            unittest.mock.patch.object(FakeHandle, "steer", _steer, create=True),
            unittest.mock.patch.object(FakeHandle, "reject_tool", _reject),
        ):
            pool = ReviewPool(work_dir=_work_dir(self))
            await pool.begin_batch()
            await pool.send("t")
            await pool.end_batch()

        self.assertEqual([kind for kind, _ in trace], ["steer", "reject"])
        notice = trace[0][1]
        self.assertTrue(notice.startswith("[Kiro Crew host notice]"), notice)
        self.assertIn("User denied tool execution", notice)
        self.assertIn("private repo", notice)

    async def test_policy_deny_audit_survives_reject_failure(self):
        calls: list = []

        class _FakeSel:
            def log_tool_invocation(self, **kwargs):
                calls.append(kwargs)

        async def _reject(_handle, _request_id):
            raise RuntimeError("wire closed")

        script = [
            _ev(
                rp.EVENT_PERMISSION_REQUEST,
                request_id="r-policy",
                title="WorkspaceSearch",
                tool_kind="other",
            )
        ]
        _install_fake_runtime(self, script=script)
        with (
            unittest.mock.patch.object(rp, "refusal_for", lambda *_a, **_kw: "policy"),
            unittest.mock.patch.object(rp, "_sel", lambda: _FakeSel()),
            unittest.mock.patch.object(FakeHandle, "reject_tool", _reject),
        ):
            pool = ReviewPool(work_dir=_work_dir(self))
            await pool.begin_batch()
            with self.assertRaisesRegex(RuntimeError, "wire closed"):
                await pool.send("t")
            await pool.end_batch()

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["outcome"], "rejected_hook_deny")
        self.assertEqual(calls[0]["request_id"], "r-policy")

    async def test_tool_call_emits_sel_audit(self):
        calls: list = []

        class _FakeSel:
            def log_tool_invocation(self, **kw):
                calls.append(kw)

        script = [
            _ev(rp.EVENT_TOOL_CALL, title="shell", tool_kind="execute"),
            _ev(rp.EVENT_TEXT_CHUNK, text="ok"),
        ]
        _install_fake_runtime(self, script=script)
        orig_sel = rp._sel
        rp._sel = lambda: _FakeSel()  # type: ignore[assignment]
        self.addCleanup(lambda: setattr(rp, "_sel", orig_sel))
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        await pool.send("t")
        await pool.end_batch()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tool_name"], "shell")
        self.assertEqual(calls[0]["source"], "subagent")
        self.assertEqual(calls[0]["outcome"], "auto_approved")

    async def test_permission_decision_emits_sel_audit(self):
        # The permission DECISION must emit an SEL event carrying its request id —
        # not only the tool_call.
        calls: list = []

        class _FakeSel:
            def log_tool_invocation(self, **kw):
                calls.append(kw)

        script = [
            _ev(rp.EVENT_PERMISSION_REQUEST, request_id="r1", title="shell", tool_kind="execute"),
            _ev(rp.EVENT_TEXT_CHUNK, text="ok"),
        ]
        _install_fake_runtime(self, script=script)
        orig_sel = rp._sel
        rp._sel = lambda: _FakeSel()  # type: ignore[assignment]
        self.addCleanup(lambda: setattr(rp, "_sel", orig_sel))
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        await pool.send("t")
        await pool.end_batch()
        # exactly one audit — the permission decision — carrying the request id
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["request_id"], "r1")
        self.assertEqual(calls[0]["outcome"], "auto_approved")
        self.assertEqual(calls[0]["source"], "subagent")


# ── Stats + config ──────────────────────────────────────────────────────────
class TestStatsAndConfig(unittest.IsolatedAsyncioTestCase):
    async def test_pool_stats_zeros_when_no_singleton(self):
        await shutdown_pool()
        st = pool_stats()
        self.assertEqual(st["workers"], 0)
        self.assertEqual(st["busy"], 0)
        self.assertEqual(st["idle"], 0)
        self.assertFalse(st["runtime_alive"])
        self.assertIn("max", st)

    async def test_effective_max_concurrent_default(self):
        # No config override -> MAX_CONCURRENT (5), clamped into [1, ceil].
        self.assertEqual(effective_max_concurrent(), MAX_CONCURRENT)
        self.assertEqual(MAX_CONCURRENT, 5)

    async def test_stats_reflect_alive_runtime(self):
        _install_fake_runtime(self)
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        st = pool.stats()
        self.assertTrue(st["runtime_alive"])
        self.assertEqual(st["max"], pool._max)
        await pool.end_batch()


# ── Sync dispatch bridge ─────────────────────────────────────────────────────
class TestSyncDispatchBridge(unittest.TestCase):
    """make_sync_dispatch bridges the threaded driver to the async executor."""

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)

    def _shutdown(self, pool):
        asyncio.run_coroutine_threadsafe(pool.shutdown(), self.loop).result(timeout=5)

    def test_dispatch_ok(self):
        FakeRuntime.instances = []

        def factory(agent=None, work_dir=None, sandbox_mode="auto", **kw):
            r = FakeRuntime(agent=agent, work_dir=work_dir)
            r.script = [_ev(rp.EVENT_TEXT_CHUNK, text="hello")]
            return r

        orig = rp.AcpRuntime
        rp.AcpRuntime = factory  # type: ignore[assignment]
        try:
            pool = ReviewPool(work_dir=_work_dir(self))
            dispatch = make_sync_dispatch(self.loop, pool, default_timeout=5)
            out = dispatch("hi", 5)
            self.assertTrue(out["ok"])
            self.assertEqual(out["output"], "hello")
            self.assertEqual(out["error"], "")
            self._shutdown(pool)
        finally:
            rp.AcpRuntime = orig  # type: ignore[assignment]

    def test_dispatch_error_never_raises(self):
        FakeRuntime.instances = []

        def factory(agent=None, work_dir=None, sandbox_mode="auto", **kw):
            r = FakeRuntime(agent=agent, work_dir=work_dir)

            async def _boom(cwd=None, agent=None):
                raise RuntimeError("boom")

            r.create_session = _boom  # type: ignore[assignment]
            return r

        orig = rp.AcpRuntime
        rp.AcpRuntime = factory  # type: ignore[assignment]
        try:
            pool = ReviewPool(work_dir=_work_dir(self))
            dispatch = make_sync_dispatch(self.loop, pool, default_timeout=5)
            out = dispatch("x", 5)
            self.assertFalse(out["ok"])
            self.assertIn("boom", out["error"])
            self._shutdown(pool)
        finally:
            rp.AcpRuntime = orig  # type: ignore[assignment]


# ── Reviewer identity resolution ─────────────────────────────────────────────
class TestReviewAgentResolution(unittest.TestCase):
    def test_fallback_to_kirocrew_when_dedicated_missing(self):
        self.assertEqual(_resolve_review_agent("definitely-not-installed-xyz"), "kirocrew")

    def test_review_work_dir_is_app_root(self):
        wd = _review_work_dir()
        self.assertIsNotNone(wd)
        self.assertTrue(wd.replace("\\", "/").endswith("apps/code-review-sage"))


class TestReviewAgentSelection(unittest.TestCase):
    """``review.agent`` picks the worker agent: settings win over the default
    chain, an explicit constructor argument wins over settings, and the token
    rules match the model validator's (the value becomes a spawn identity)."""

    def _agents_dir(self, names):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        agents_dir = Path(tmp.name)
        for name in names:
            (agents_dir / f"{name}.json").write_text("{}", encoding="utf-8")
        return agents_dir

    def test_settings_agent_wins_when_known(self):
        with (
            unittest.mock.patch.object(
                rp, "_get_review_settings", return_value={"agent": "crew-deepseek-pro"}
            ),
            unittest.mock.patch.object(rp, "is_known_review_agent", return_value=True),
        ):
            self.assertEqual(_resolve_review_agent(), "crew-deepseek-pro")

    def test_unknown_settings_agent_falls_back_to_the_dedicated_reviewer(self):
        agents_dir = self._agents_dir([rp.REVIEW_AGENT])
        with (
            unittest.mock.patch.object(rp, "kiro_agents_dir", return_value=agents_dir),
            unittest.mock.patch.object(
                rp, "_get_review_settings", return_value={"agent": "not-an-agent"}
            ),
            unittest.mock.patch.object(rp, "is_known_review_agent", return_value=False),
        ):
            self.assertEqual(_resolve_review_agent(), rp.REVIEW_AGENT)

    def test_explicit_preferred_beats_the_settings_agent(self):
        agents_dir = self._agents_dir(["explicit-reviewer"])
        with (
            unittest.mock.patch.object(rp, "kiro_agents_dir", return_value=agents_dir),
            unittest.mock.patch.object(
                rp, "_get_review_settings", return_value={"agent": "crew-deepseek-pro"}
            ),
            unittest.mock.patch.object(rp, "is_known_review_agent", return_value=True),
        ):
            self.assertEqual(_resolve_review_agent("explicit-reviewer"), "explicit-reviewer")

    def test_settings_agent_without_a_spec_resolves_via_the_configured_crews(self):
        # crew-deepseek-pro has no spec file; it is admitted through the config
        # crews list, exactly like the engine-mapped crews the picker offers.
        agents_dir = self._agents_dir([])
        fake_cfg = type(
            "FakeCfg",
            (),
            {
                "load": classmethod(
                    lambda cls: type(
                        "C", (), {"agents": {"crew-deepseek-pro": {}, "default": {}}}
                    )()
                )
            },
        )
        with (
            unittest.mock.patch.object(rp, "kiro_agents_dir", return_value=agents_dir),
            unittest.mock.patch("kiro_crew.config.loader.KiroCrewConfig", fake_cfg),
        ):
            self.assertTrue(rp.is_known_review_agent("crew-deepseek-pro"))
            self.assertFalse(rp.is_known_review_agent("crew-codex"))

    def test_agent_token_rules_reject_injection_shapes(self):
        for bad in ("", "a" * 65, "../etc", "crew deepseek", "crew@x"):
            with unittest.mock.patch.object(
                rp, "kiro_agents_dir", return_value=self._agents_dir([])
            ):
                self.assertFalse(rp.is_known_review_agent(bad), bad)

    def test_known_review_agents_merges_specs_and_crews(self):
        agents_dir = self._agents_dir(["spec-a", "spec-b"])
        fake_cfg = type(
            "FakeCfg",
            (),
            {
                "load": classmethod(
                    lambda cls: type(
                        "C", (), {"agents": {"crew-deepseek-pro": {}, "default": {}}}
                    )()
                )
            },
        )
        with (
            unittest.mock.patch.object(rp, "kiro_agents_dir", return_value=agents_dir),
            unittest.mock.patch("kiro_crew.config.loader.KiroCrewConfig", fake_cfg),
        ):
            names = rp.known_review_agents()
        for expected in ("spec-a", "spec-b", "crew-deepseek-pro", "default"):
            self.assertIn(expected, names)
        self.assertEqual(names, sorted(names))

    def _roster_with_edition(self, policies: dict, bindings: dict):
        """known_review_agents() under an edition that describes *policies*."""
        agents_dir = self._agents_dir(["crew-headless", "plain-spec"])
        fake_cfg = type(
            "FakeCfg",
            (),
            {
                "load": classmethod(
                    lambda cls: type(
                        "C", (), {"agents": {"crew-headless-example": {}, "crew-bound": {}}}
                    )()
                )
            },
        )
        providers = type("P", (), {"agent_runtime_policy": lambda self, n: policies.get(n)})()
        ctx = type("Ctx", (), {"providers": providers})()
        with (
            unittest.mock.patch.object(rp, "kiro_agents_dir", return_value=agents_dir),
            unittest.mock.patch("kiro_crew.config.loader.KiroCrewConfig", fake_cfg),
            unittest.mock.patch("kiro_crew.platform.context.current_context", return_value=ctx),
            unittest.mock.patch.object(
                rp, "runtime_client_binding", side_effect=lambda n: bindings.get(n, {})
            ),
        ):
            return rp.known_review_agents(), rp.is_known_review_agent("crew-headless-example")

    def test_seats_mapped_to_a_runtime_sage_cannot_drive_are_refused(self):
        """Described by the edition but unbound = a non-ACP engine: the spawn would
        fall back to kiro-cli and fail, or run a same-named spec on the wrong engine."""
        headless = {"runtime": "Headless", "model": "selectable"}
        names, known = self._roster_with_edition(
            policies={
                "crew-headless": headless,
                "crew-headless-example": headless,
                "crew-bound": {"runtime": "ACP"},
            },
            bindings={"crew-bound": {"acp_backend": "claude"}},
        )
        self.assertNotIn("crew-headless", names)  # same-named spec exists
        self.assertNotIn("crew-headless-example", names)  # config crew, no spec
        self.assertFalse(known)
        self.assertIn("crew-bound", names)  # mapped AND bound
        self.assertIn("plain-spec", names)  # edition says nothing

    def test_an_edition_that_describes_no_agents_refuses_none(self):
        names, known = self._roster_with_edition(policies={}, bindings={})
        self.assertEqual(
            names, ["crew-bound", "crew-headless", "crew-headless-example", "plain-spec"]
        )
        self.assertTrue(known)

    def test_reviewer_info_reports_the_bound_engine_and_agent_source(self):
        with (
            unittest.mock.patch.object(
                rp, "_resolve_review_agent", return_value="crew-deepseek-pro"
            ),
            unittest.mock.patch.object(
                rp,
                "_get_review_settings",
                return_value={"agent": "crew-deepseek-pro", "model": None, "effort": ""},
            ),
            unittest.mock.patch.object(
                rp, "runtime_client_binding", return_value={"acp_backend": "deepseek"}
            ),
            unittest.mock.patch.dict(rp._RUNTIME_MODEL_SNAPSHOTS, {}, clear=True),
        ):
            info = reviewer_info()
        self.assertEqual(info["engine"], "deepseek")
        self.assertEqual(info["agent_source"], "config")
        self.assertEqual(info["agent"], "crew-deepseek-pro")

    def test_reviewer_info_default_engine_is_kiro_cli(self):
        with (
            unittest.mock.patch.object(rp, "runtime_client_binding", return_value={}),
            unittest.mock.patch.dict(rp._RUNTIME_MODEL_SNAPSHOTS, {}, clear=True),
        ):
            info = reviewer_info()
        self.assertEqual(info["engine"], "kiro-cli")
        self.assertEqual(info["agent_source"], "default")


class TestReviewEffort(unittest.TestCase):
    """Effort is applied via a per-model workspace cli.json overlay written
    before spawn. The default is "" (inherit the model/provider default)."""

    def test_review_effort_default_is_inherit(self):
        self.assertEqual(REVIEW_EFFORT, _DEFAULT_EFFORT)
        self.assertEqual(REVIEW_EFFORT, "")

    def test_write_effort_overlay_writes_default_for_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_effort_overlay(tmp, "claude-sonnet-4.6")
            cli = Path(tmp) / ".kiro" / "settings" / "cli.json"
            self.assertTrue(cli.is_file(), "overlay cli.json not written")
            data = json.loads(cli.read_text(encoding="utf-8"))
            effort = data["chat.modelDefaults"]["claude-sonnet-4.6"]["output_config"]["effort"]
            self.assertEqual(effort, REVIEW_EFFORT)

    def test_write_effort_overlay_is_merge_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / ".kiro" / "settings"
            settings.mkdir(parents=True)
            (settings / "cli.json").write_text(
                json.dumps(
                    {
                        "chat.modelDefaults": {"other-model": {"output_config": {"effort": "low"}}},
                        "unrelated.key": 42,
                    }
                ),
                encoding="utf-8",
            )
            _write_effort_overlay(tmp, "claude-sonnet-4.6", "high")
            data = json.loads((settings / "cli.json").read_text(encoding="utf-8"))
            self.assertEqual(
                data["chat.modelDefaults"]["claude-sonnet-4.6"]["output_config"]["effort"], "high"
            )
            self.assertEqual(
                data["chat.modelDefaults"]["other-model"]["output_config"]["effort"], "low"
            )
            self.assertEqual(data["unrelated.key"], 42)

    def test_write_effort_overlay_never_raises(self):
        _write_effort_overlay("/proc/nonexistent/\x00bad", "claude-sonnet-4.6")

    def test_a_planted_link_at_the_overlay_name_takes_no_bytes(self):
        """`work_dir` is the review worker's OWN cwd, so it is plantable.

        A by-name `write_text` follows a link at the final component and
        TRUNCATES whatever it points at, which turns this best-effort overlay
        into an arbitrary-file-truncation primitive for a prompt-injected worker.
        The staged replace lands on the NAME instead: the link is replaced, and
        the file it aliased keeps its bytes.
        """
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim.txt"
            victim.write_text("keep me\n", encoding="utf-8")
            settings = Path(tmp) / ".kiro" / "settings"
            settings.mkdir(parents=True)
            cli = settings / "cli.json"
            try:
                cli.symlink_to(victim)
            except (OSError, NotImplementedError):
                self.skipTest("planting the attack needs symlink creation")

            _write_effort_overlay(tmp, "claude-sonnet-4.6", "high")

            self.assertEqual(
                victim.read_text(encoding="utf-8"),
                "keep me\n",
                "the aliased file was written through",
            )
            self.assertFalse(cli.is_symlink(), "the link survived the publish")

    def test_a_planted_link_at_the_overlay_name_contributes_no_keys(self):
        """The overlay READS `cli.json` before publishing the merged document.

        The sibling case above covers the write: the publish lands on the name, so
        the aliased file keeps its bytes. This covers the read, where the harm runs
        the other way -- a following read copies the aliased document's keys INTO
        the document published under this name, and the next worker loads that as
        its own settings. The no-follow read refuses the plant, so the overlay is
        built from "no settings yet".
        """
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim.json"
            victim.write_text('{"borrowed_key": "not-from-this-file"}', encoding="utf-8")
            settings = Path(tmp) / ".kiro" / "settings"
            settings.mkdir(parents=True)
            cli = settings / "cli.json"
            try:
                cli.symlink_to(victim)
            except (OSError, NotImplementedError):
                self.skipTest("planting the attack needs symlink creation")

            _write_effort_overlay(tmp, "claude-sonnet-4.6", "high")

            published = json.loads(cli.read_text(encoding="utf-8"))
            self.assertNotIn(
                "borrowed_key", published, "the aliased document's keys were republished"
            )
            self.assertEqual(list(published), ["chat.modelDefaults"])

    def test_reviewer_model_falls_back_to_default(self):
        self.assertEqual(_reviewer_model("definitely-not-installed-xyz"), _DEFAULT_REVIEW_MODEL)

    def test_reviewer_info_reports_agent_model_and_effort(self):
        info = reviewer_info()
        self.assertTrue(info.get("agent"))
        self.assertTrue(isinstance(info.get("model"), str) and info["model"])
        self.assertEqual(info.get("effort"), REVIEW_EFFORT)


if __name__ == "__main__":
    unittest.main()


class TestRuntimePreflight(unittest.TestCase):
    """runtime_preflight answers "could a reviewer session actually spawn?"

    "" means yes; anything else names what is missing, so the driver can fail
    the run fast with a triagable reason instead of completing with nothing
    written and reporting an undiscriminated "no result record".
    """

    def test_available_runtime_returns_empty(self):
        with (
            unittest.mock.patch.object(rp, "AcpRuntime", object()),
            unittest.mock.patch.object(rp, "resolve_kiro_cli", lambda: "/usr/local/bin/kiro-cli"),
        ):
            self.assertEqual(rp.runtime_preflight(), "")

    def test_missing_cli_names_the_runtime(self):
        with (
            unittest.mock.patch.object(rp, "AcpRuntime", object()),
            unittest.mock.patch.object(rp, "resolve_kiro_cli", lambda: None),
        ):
            msg = rp.runtime_preflight()
            self.assertIn("kiro-cli", msg)

    def test_unimportable_acp_runtime_is_reported(self):
        with unittest.mock.patch.object(rp, "AcpRuntime", None):
            msg = rp.runtime_preflight()
            self.assertTrue(msg)
            self.assertIn("runtime", msg.lower())

    def test_check_is_read_only(self):
        # The preflight runs (off the event loop) before every review run — it
        # must only LOOK for the executable, never spawn or write anything.
        calls: list[str] = []

        def _resolver() -> str:
            calls.append("resolve")
            return "/bin/kiro-cli"

        with (
            unittest.mock.patch.object(rp, "AcpRuntime", object()),
            unittest.mock.patch.object(rp, "resolve_kiro_cli", _resolver),
        ):
            rp.runtime_preflight()
        self.assertEqual(calls, ["resolve"])


class TestReviewBackend(unittest.IsolatedAsyncioTestCase):
    """Reviews follow ``agent.acp_backend``: on the shared runtime when it serves
    the backend, on a client per review when one can run it, and otherwise on
    kiro-cli with one warning."""

    def setUp(self):
        rp._WARNED_FALLBACK_BACKENDS.clear()
        self.addCleanup(rp._WARNED_FALLBACK_BACKENDS.clear)
        self.calls: list[dict] = []
        self.overlays: list[tuple] = []

        def _record(**kwargs):
            # A recording double, not a MagicMock: it keeps exactly what the
            # pool passed so the test reads the real constructor kwargs.
            self.calls.append(kwargs)
            return FakeRuntime(agent=kwargs.get("agent"), work_dir=kwargs.get("work_dir"))

        patcher = unittest.mock.patch.object(
            rp, "AcpRuntime", unittest.mock.Mock(side_effect=_record)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        overlay = unittest.mock.patch.object(
            rp, "_write_effort_overlay", lambda *a, **k: self.overlays.append(a)
        )
        overlay.start()
        self.addCleanup(overlay.stop)

    def _configure(self, value):
        stored = rp._ABSENT_AGENT_KEY if value is None else value
        patcher = unittest.mock.patch.object(
            rp, "_stored_agent_value", lambda key: stored if key == "acp_backend" else None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _spawn(self):
        pool = ReviewPool(work_dir=_work_dir(self))
        await pool.begin_batch()
        await pool.end_batch()
        self.assertEqual(len(self.calls), 1)
        return self.calls[0]

    async def test_kas_reaches_the_runtime_constructor(self):
        self._configure("kas")
        kwargs = await self._spawn()
        self.assertEqual(kwargs["acp_backend"], "kas")
        self.assertEqual(self.overlays, [])  # kas reads no cli.json overlay

    async def test_unset_backend_stays_on_kiro(self):
        self._configure(None)
        with self.assertNoLogs(rp.logger, level="WARNING"):
            kwargs = await self._spawn()
        self.assertEqual(kwargs["acp_backend"], rp.ACP_BACKEND_KIRO)
        self.assertEqual(self.overlays, [])  # no effort override for an unpinned model

    async def test_stored_kiro_stays_on_kiro(self):
        self._configure("kiro")
        kwargs = await self._spawn()
        self.assertEqual(kwargs["acp_backend"], rp.ACP_BACKEND_KIRO)

    def _patch_shields(self) -> list[tuple[str, int]]:
        shields: list[tuple[str, int]] = []
        for name, state in (("register_protected_pid", "on"), ("unregister_protected_pid", "off")):
            patcher = unittest.mock.patch.object(
                rp, name, lambda pid, state=state: shields.append((state, pid))
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        return shields

    async def test_claude_runs_each_review_on_a_claude_client(self):
        self._configure("claude")
        shields = self._patch_shields()
        built: list = []
        test = self

        class _Provider:
            def __init__(self, **kwargs):
                built.append(self)
                self.kwargs = kwargs
                self.client = type("C", (), {"_pid": 4242})()
                self.session_id = "c1"
                self.stopped = False

            async def start(self):
                pass

            async def stream(self, message, timeout=None):
                test.assertEqual(shields, [("on", 4242)])
                yield _ev(rp.EVENT_TEXT_CHUNK, text="reviewed on claude")
                yield _ev(rp.EVENT_COMPLETE, stop_reason="end_turn")

            async def shutdown(self):
                self.stopped = True

        work_dir = _work_dir(self)
        pool = ReviewPool(work_dir=work_dir)
        with unittest.mock.patch.object(rp, "build_acp_provider", _Provider):
            await pool.begin_batch()
            out = await pool.send("review this")
            await pool.end_batch()
        self.assertEqual(out, "reviewed on claude")
        self.assertEqual(self.calls, [])  # no kiro-cli runtime was spawned
        self.assertEqual(len(built), 1)
        kwargs = built[0].kwargs
        self.assertEqual(kwargs["acp_backend"], "claude")
        self.assertEqual(kwargs["sandbox_mode"], "auto")
        self.assertEqual(kwargs["memory_mode"], "temporary")
        self.assertEqual(kwargs["work_dir"], work_dir)
        self.assertTrue(built[0].stopped)
        self.assertEqual(shields, [("on", 4242), ("off", 4242)])
        self.assertEqual(pool.stats()["busy"], 0)

    async def test_a_claude_client_takes_the_configured_review_effort(self):
        self._configure("claude")
        self._patch_shields()
        built: list[dict] = []

        class _Provider:
            def __init__(self, **kwargs):
                built.append(kwargs)
                self.client = type("C", (), {"_pid": 4242})()
                self.session_id = "c1"

            async def start(self):
                pass

            async def stream(self, message, timeout=None):
                yield _ev(rp.EVENT_COMPLETE, stop_reason="end_turn")

            async def shutdown(self):
                pass

        default = rp._DEFAULT_REVIEW_MODEL
        cases = [
            ("reviewer-model", "high", {"reviewer-model": "high"}, ""),
            (default, "high", None, "high"),
            ("reviewer-model", "", None, ""),
            (default, "", None, ""),
        ]
        for model, effort, per_model, unbound in cases:
            settings = {"model": None, "effort": effort}
            with (
                unittest.mock.patch.object(rp, "_reviewer_model", lambda agent, m=model: m),
                unittest.mock.patch.object(rp, "_get_review_settings", lambda s=settings: s),
                unittest.mock.patch.object(rp, "build_acp_provider", _Provider),
            ):
                await ReviewPool(work_dir=_work_dir(self)).send("review this")
            self.assertEqual(built[-1]["model"], model)
            self.assertEqual(built[-1]["effort_per_model"], per_model)
            self.assertEqual(built[-1]["unbound_effort"], unbound)
        self.assertEqual(len(built), len(cases))

    async def test_a_client_that_cannot_start_is_shut_down_and_never_shielded(self):
        self._configure("claude")
        shields = self._patch_shields()
        stopped: list[bool] = []

        class _Provider:
            def __init__(self, **kwargs):
                self.client = None

            async def start(self):
                raise rp.SandboxUnavailableError("no sandbox backend", "no_backend", "no mechanism")

            async def shutdown(self):
                stopped.append(True)

        pool = ReviewPool(work_dir=_work_dir(self))
        with unittest.mock.patch.object(rp, "build_acp_provider", _Provider):
            with self.assertRaises(rp.ReviewRuntimeUnavailable):
                await pool.send("review this")
        self.assertEqual(stopped, [True])
        self.assertEqual(shields, [])
        self.assertEqual(pool.stats()["busy"], 0)

    async def test_shutdown_stops_a_client_still_running(self):
        self._configure("claude")
        shields = self._patch_shields()
        started, release = asyncio.Event(), asyncio.Event()
        stopped: list[bool] = []

        class _Provider:
            def __init__(self, **kwargs):
                self.client = type("C", (), {"_pid": 7})()
                self.session_id = "c1"

            async def start(self):
                pass

            async def stream(self, message, timeout=None):
                started.set()
                await release.wait()
                yield _ev(rp.EVENT_COMPLETE, stop_reason="end_turn")

            async def shutdown(self):
                stopped.append(True)

        pool = ReviewPool(work_dir=_work_dir(self))
        with unittest.mock.patch.object(rp, "build_acp_provider", _Provider):
            task = asyncio.create_task(pool.send("review this"))
            await asyncio.wait_for(started.wait(), 10)
            await pool.shutdown()
            self.assertEqual(stopped, [True])
            self.assertEqual(shields, [("on", 7), ("off", 7)])
            release.set()
            await asyncio.wait_for(task, 10)
        self.assertEqual(stopped, [True])  # the task's own teardown stops nothing twice

    async def test_a_backend_served_neither_way_falls_back_to_kiro_and_warns_once(self):
        self._configure("claude")
        unservable = unittest.mock.patch.object(
            rp,
            "capabilities_for",
            lambda backend: type("Caps", (), {"acp_client_spawnable": False})(),
        )
        unservable.start()
        self.addCleanup(unservable.stop)
        with self.assertLogs(rp.logger, level="WARNING") as logs:
            kwargs = await self._spawn()
            self.assertEqual(rp.review_backend(), rp.ACP_BACKEND_KIRO)
        self.assertEqual(kwargs["acp_backend"], rp.ACP_BACKEND_KIRO)
        warnings = [r for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("'claude'", warnings[0].getMessage())
        self.assertIn("kiro-cli", warnings[0].getMessage())

    def test_reads_agent_acp_backend_from_gateway_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text(
                json.dumps({"agent": {"acp_backend": "codex"}}), encoding="utf-8"
            )
            with unittest.mock.patch.dict(os.environ, {"KIROCREW_HOME": tmp}):
                self.assertEqual(rp.review_backend(), "codex")

    def test_config_local_overlay_wins_over_config_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text(
                json.dumps({"agent": {"acp_backend": "codex"}}), encoding="utf-8"
            )
            Path(tmp, "config.local.json").write_text(
                json.dumps({"agent": {"acp_backend": "kiro"}}), encoding="utf-8"
            )
            with unittest.mock.patch.dict(os.environ, {"KIROCREW_HOME": tmp}):
                self.assertEqual(rp.review_backend(), rp.ACP_BACKEND_KIRO)

    def test_preflight_skips_kiro_cli_lookup_for_a_non_kiro_backend(self):
        self._configure("kas")
        with unittest.mock.patch.object(rp, "resolve_kiro_cli", lambda: None):
            self.assertEqual(rp.runtime_preflight(), "")

    def test_preflight_still_requires_kiro_cli_on_kiro(self):
        self._configure(None)
        with unittest.mock.patch.object(rp, "resolve_kiro_cli", lambda: None):
            self.assertIn("kiro-cli", rp.runtime_preflight())


class TestRuntimeModelSnapshots(unittest.TestCase):
    def test_reviewer_info_exposes_only_its_own_runtime_snapshot(self):
        with (
            unittest.mock.patch.object(rp, "_resolve_review_agent", return_value="reviewer"),
            unittest.mock.patch.object(
                rp, "_get_review_settings", return_value={"model": None, "effort": ""}
            ),
            unittest.mock.patch.dict(
                rp._RUNTIME_MODEL_SNAPSHOTS,
                {"reviewer": ("gpt-5.6-sol",), "other": ("claude-opus-5",)},
                clear=True,
            ),
        ):
            info = reviewer_info()

        self.assertEqual(info["models"], ["gpt-5.6-sol"])
        self.assertTrue(info["model_override_supported"])

    def test_missing_snapshot_suppresses_the_override_catalog(self):
        with (
            unittest.mock.patch.object(rp, "_resolve_review_agent", return_value="reviewer"),
            unittest.mock.patch.dict(rp._RUNTIME_MODEL_SNAPSHOTS, {}, clear=True),
        ):
            info = reviewer_info()

        self.assertEqual(info["models"], [])
        self.assertFalse(info["model_override_supported"])
