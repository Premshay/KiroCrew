"""Tests for the background history consolidator's memory and lesson writes.

Skill detection and auto-skills are in ``test_history_auto_skills.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from consolidation_lease_helpers import lease_aware_log

from kiro_crew import history
from kiro_crew.history import (
    _CONSOLIDATION_THRESHOLD,
    _HISTORY_LAG_THRESHOLD,
    ConsolidationOutcome,
    ConversationLog,
    HistoryConsolidator,
)
from kiro_crew.testing.clock import ManualClock
from kiro_crew.testing.wait import await_until, default_timeout

#: These tests start background helper turns, which are skipped while the host's
#: memory posture is critical (see ``ample_host_free_memory``).
pytestmark = pytest.mark.usefixtures("ample_host_free_memory")

# Tests for consolidation offset only advances on success


class TestConsolidationToolPolicy:
    """The background consolidation LLM turn must run tool-free on ALL providers.

    The Claude Code backend skips set_mode and injects the full auto-approved toolset,
    so _call_llm itself must reject every tool (send_message, learn_add, ...).
    """

    @pytest.mark.asyncio
    async def test_call_llm_rejects_tools(self):
        from kiro_crew.llm_helpers import ToolApprovalPolicy

        provider = MagicMock()
        sessions = MagicMock()
        sessions.get_or_create = AsyncMock(return_value=(provider, False, False))
        sessions.release = MagicMock()
        sessions.recycle_background = AsyncMock()

        consolidator = HistoryConsolidator(log=MagicMock(), memory=MagicMock(), sessions=sessions)

        captured = {}

        async def _fake_scj(prov, prompt, *, approval_policy=None, **kw):
            captured["approval_policy"] = approval_policy
            return {"ok": True}

        # Patch where it is USED — history.py imports the symbol at module top.
        with patch("kiro_crew.history.stream_and_collect_json", side_effect=_fake_scj):
            result = await consolidator._call_llm("some prompt")

        assert result == {"ok": True}
        assert captured["approval_policy"] == ToolApprovalPolicy.REJECT_ALL, (
            "background consolidation turn must reject tools (parity with kiro's "
            "tool-free lite agent; CC injects the full toolset otherwise)"
        )


class TestInternalHistoryEligibility:
    @pytest.fixture
    def consolidator(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIROCREW_AUTO_CONSOLIDATION_ENABLED", "true")
        monkeypatch.setenv("KIROCREW_CONSOLIDATION_ENDPOINT", "")
        monkeypatch.setenv("KIROCREW_CONSOLIDATION_AUTH_TOKEN", "")
        log = ConversationLog(base_dir=tmp_path / "sessions")
        log.init()
        return HistoryConsolidator(log=log, memory=MagicMock())

    @pytest.mark.asyncio
    async def test_internal_trigger_checks_sensitive_rows_before_the_pending_tail(
        self, consolidator
    ):
        key = "dashboard:internal-sensitive"
        log = consolidator._log
        log.append(key, "assistant", "reading secrets", tools=["cat .aws/credentials"])
        log.mark_consolidated(key, 1)
        log.append(key, "user", "ordinary pending message")
        consolidator._running.add(key)

        with (
            patch.object(log, "derive_messages", wraps=log.derive_messages) as read,
            patch.object(consolidator, "_acquire_consolidation_lease") as acquire,
            patch.object(consolidator, "_call_llm", new_callable=AsyncMock) as llm,
        ):
            outcome = await consolidator._consolidate(key)

        assert outcome == ConsolidationOutcome(
            "skipped", detail="sensitive session", complete=False
        )
        read.assert_called_once_with(key)
        acquire.assert_not_called()
        llm.assert_not_awaited()
        assert log.get_metadata(key)["last_consolidated"] == 1
        assert key not in consolidator._running

    @pytest.mark.asyncio
    @pytest.mark.parametrize("published", [True, False])
    async def test_provider_publication_reports_the_durable_outcome(
        self, consolidator, monkeypatch, published
    ):
        from kiro_crew.memory_provider import chokepoints, consolidation

        key = "dashboard:provider-publication"
        log = consolidator._log
        log.append(key, "user", "Use the alternate memory provider.")

        async def publish(owner, session_key, route, *, attempted, lease, commit_state, **kwargs):
            if published:
                commit_state.mark_committed()
                await owner._advance_history_marker(session_key, attempted, lease)

        monkeypatch.setattr(chokepoints, "session_route", lambda *_: MagicMock(replaces=True))
        monkeypatch.setattr(consolidation, "publish", publish)

        outcome = await consolidator.consolidate_now(key)

        if published:
            assert outcome == ConsolidationOutcome("consolidated", old_offset=0, new_offset=1)
        else:
            assert outcome.failed
            assert not outcome.complete
            assert log.consolidated_offset(key) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["incognito", "temporary"])
    async def test_restriction_between_metadata_and_eligibility_read_is_withheld(
        self, consolidator, mode
    ):
        key = "dashboard:internal-tightened"
        log = consolidator._log
        log.append(key, "user", "private content")
        metadata = log.get_metadata
        tightened = []

        def tighten_after_metadata(session_key):
            observed = metadata(session_key)
            if not tightened:
                tightened.append(session_key)
                log.update_metadata(session_key, {"memory_mode": mode})
            return observed

        consolidator._running.add(key)
        with (
            patch.object(log, "get_metadata", side_effect=tighten_after_metadata),
            patch.object(log, "derive_messages", wraps=log.derive_messages) as read,
            patch.object(consolidator, "_acquire_consolidation_lease") as acquire,
            patch.object(consolidator, "_call_llm", new_callable=AsyncMock) as llm,
        ):
            outcome = await consolidator._consolidate(key)

        assert outcome is history._CONSOLIDATION_REFUSED
        assert tightened == [key]
        read.assert_called_once_with(key)
        acquire.assert_not_called()
        llm.assert_not_awaited()
        assert metadata(key)["memory_mode"] == mode
        assert key not in consolidator._running


class TestConsolidationOffset:
    """Verify _prefs_offset only advances when _consolidate succeeds."""

    def _make_consolidator(self, msg_count=_CONSOLIDATION_THRESHOLD):
        log = MagicMock()
        log._read_messages = MagicMock(return_value=[{}] * msg_count)
        log._count_messages.return_value = msg_count
        log.rotation_generation.return_value = 0
        log.consolidated_offset.return_value = 0
        # A fresh span is eligible; maybe_consolidate's pre-check reads this.
        log.consolidation_retry_state.return_value = (0, 0.0)
        # No recorded prefs position, so the first count starts at the marker.
        log.prefs_position.return_value = None
        return HistoryConsolidator(
            log=log, memory=MagicMock(), sessions=None, auto_consolidation_enabled=True
        )

    def test_offset_advances_on_success(self):
        """When _consolidate succeeds, _prefs_offset should advance."""
        c = self._make_consolidator()

        async def run():
            with patch.object(
                c,
                "_consolidate",
                new_callable=AsyncMock,
                return_value=ConsolidationOutcome("consolidated"),
            ):
                c.maybe_consolidate("k")
                # flake-ok: pre-existing unbounded await of the consolidation tasks, moved verbatim; tracked for a de-flake pass
                await asyncio.gather(*c._tasks, return_exceptions=True)

        asyncio.run(run())
        assert c._prefs_offset.get("k") == _CONSOLIDATION_THRESHOLD

    def test_offset_does_not_advance_on_failure(self):
        """When _consolidate raises, _prefs_offset must NOT advance."""
        c = self._make_consolidator()

        async def run():
            with patch.object(c, "_consolidate", new_callable=AsyncMock) as m:
                m.side_effect = RuntimeError("LLM failed")
                c.maybe_consolidate("k")
                # flake-ok: pre-existing unbounded await of the consolidation tasks, moved verbatim; tracked for a de-flake pass
                await asyncio.gather(*c._tasks, return_exceptions=True)

        asyncio.run(run())
        assert c._prefs_offset.get("k", 0) == 0

    def test_retry_after_failure(self):
        """After failure, next call retries (offset still 0)."""
        c = self._make_consolidator()

        async def run():
            with patch.object(c, "_consolidate", new_callable=AsyncMock) as m:
                m.side_effect = RuntimeError("timeout")
                c.maybe_consolidate("k")
                # flake-ok: pre-existing unbounded await of the consolidation tasks, moved verbatim; tracked for a de-flake pass
                await asyncio.gather(*c._tasks, return_exceptions=True)
                c._running.discard("k")

                m.side_effect = None
                m.return_value = ConsolidationOutcome("consolidated")
                c.maybe_consolidate("k")
                # flake-ok: pre-existing unbounded await of the consolidation tasks, moved verbatim; tracked for a de-flake pass
                await asyncio.gather(*c._tasks, return_exceptions=True)

        asyncio.run(run())
        assert c._prefs_offset["k"] == _CONSOLIDATION_THRESHOLD


class TestConsolidationDoesNotBlockLoop:
    """Structured-memory writes embed synchronously (blocking urllib to Ollama).

    _consolidate runs on the event loop, so it must offload _write_structured_memory
    to a thread; a stalled embedder would freeze the gateway and trip the faulthandler.
    """

    @pytest.mark.asyncio
    async def test_structured_memory_write_runs_off_loop_thread(self):
        import threading

        loop_thread_id = threading.get_ident()
        write_thread_id: dict[str, int] = {}

        log = lease_aware_log()
        log.snapshot_for_consolidation.return_value = ([{"role": "user", "content": "hi"}], 1, 0, 0)
        log.consolidation_retry_state.return_value = (0, 0.0)

        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""

        vector_store = MagicMock()
        vector_store.get_all_semantic.return_value = []

        c = HistoryConsolidator(
            log=log,
            memory=memory,
            sessions=None,
            vector_store=vector_store,
            migrated=True,
        )

        def _fake_write(result, key, vector_store=None, **_):
            # Simulate the blocking embed call; record the executing thread.
            write_thread_id["id"] = threading.get_ident()

        with (
            patch.object(c, "_call_llm", new_callable=AsyncMock) as llm,
            patch.object(c, "_write_structured_memory", side_effect=_fake_write),
        ):
            llm.return_value = {"episodic": [{"text": "x" * 20}]}
            await c._consolidate("k", include_history=False)

        assert write_thread_id.get("id") is not None, "_write_structured_memory was not called"
        assert write_thread_id["id"] != loop_thread_id, (
            "_write_structured_memory ran on the event loop thread — a blocking "
            "embed here freezes the gateway loop. It must be offloaded via "
            "asyncio.to_thread()."
        )

    @pytest.mark.asyncio
    async def test_save_lessons_runs_off_loop_thread(self):
        """_save_lessons calls write_lesson which embeds via blocking urllib.

        Regression guard: 22475ceb offloaded _write_structured_memory but missed
        _save_lessons 15 lines below — the observed ~26s loop stall that causes
        learn_add MCP timeouts (collateral damage from the blocked event loop).
        """
        import threading

        loop_thread_id = threading.get_ident()
        save_thread_id: dict[str, int] = {}

        log = lease_aware_log()
        log.snapshot_for_consolidation.return_value = ([{"role": "user", "content": "hi"}], 1, 0, 0)
        log.consolidation_retry_state.return_value = (0, 0.0)

        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""

        vector_store = MagicMock()
        vector_store.get_all_semantic.return_value = []
        vector_store.write_lesson.return_value = True

        c = HistoryConsolidator(
            log=log,
            memory=memory,
            sessions=None,
            vector_store=vector_store,
            migrated=True,
        )

        original_save = c._save_lessons

        def _instrumented_save(raw, vector_store=None, lesson_store=None, **_):
            save_thread_id["id"] = threading.get_ident()
            original_save(raw)

        with (
            patch.object(c, "_call_llm", new_callable=AsyncMock) as llm,
            patch.object(c, "_write_structured_memory"),
            patch.object(c, "_save_lessons", side_effect=_instrumented_save),
        ):
            llm.return_value = {
                "lessons": [{"rule": "always check return codes", "category": "tool"}],
            }
            await c._consolidate("k", include_history=True)

        assert save_thread_id.get("id") is not None, "_save_lessons was not called"
        assert save_thread_id["id"] != loop_thread_id, (
            "_save_lessons ran on the event loop thread — write_lesson embeds via "
            "blocking urllib here, freezing the gateway loop. It must be offloaded "
            "via asyncio.to_thread()."
        )

    def test_save_lessons_caps_oversized_list(self, caplog):
        """The LLM lessons array is capped like semantic/episodic: each
        write_lesson can perform up to 6 blocking embeds, so an uncapped list
        would occupy a worker thread for minutes."""
        from kiro_crew.vector_memory import _MAX_LESSONS_PER_CONSOLIDATION

        vector_store = MagicMock()
        vector_store.write_lesson.return_value = True

        c = HistoryConsolidator(
            log=MagicMock(),
            memory=MagicMock(),
            sessions=None,
            vector_store=vector_store,
            migrated=True,
        )
        oversized = [
            {"rule": f"lesson number {i}", "category": "tool"}
            for i in range(_MAX_LESSONS_PER_CONSOLIDATION * 3)
        ]
        with caplog.at_level(logging.INFO, logger="kiro_crew.history"):
            c._save_lessons(oversized)

        cap = _MAX_LESSONS_PER_CONSOLIDATION
        assert f"Extracted {cap} lesson(s) from chat (vector store)" in caplog.text
        assert vector_store.write_lesson.call_count == cap


class TestConsolidateSession:
    """Tests for the public consolidate_session() method (session-end trigger)."""

    @pytest.mark.asyncio
    async def test_cold_transcript_is_never_parsed_on_the_event_loop(self, tmp_path):
        """Idle expiry calls this on the loop after the parsed-transcript cache
        has expired, so every transcript read it needs must run in a worker
        thread: a full parse there stalls every other gateway task."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()
        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )
        key = "dashboard:chat-cold-expiry"
        for i in range(5):
            conv_log.append(key, "user", f"m{i}")
        conv_log._msg_cache.clear()  # what the idle TTL leaves at session expiry

        loop_thread = threading.get_ident()
        reads: list[tuple[str, int]] = []
        projection = conv_log._read_projection
        real_read, real_count = projection._read_messages, projection._count_messages

        def spy_read(k, *a, **kw):
            reads.append(("read", threading.get_ident()))
            return real_read(k, *a, **kw)

        def spy_count(k, *a, **kw):
            reads.append(("count", threading.get_ident()))
            return real_count(k, *a, **kw)

        with (
            patch.object(projection, "_read_messages", side_effect=spy_read),
            patch.object(projection, "_count_messages", side_effect=spy_count),
            patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as run,
        ):
            consolidator.consolidate_session(key)
            on_loop = [kind for kind, tid in reads if tid == loop_thread]
            assert on_loop == [], f"transcript read on the event loop: {on_loop}"
            # flake-ok: pre-existing unbounded await of the consolidation tasks, moved verbatim; tracked for a de-flake pass
            await asyncio.gather(*list(consolidator._tasks))

        assert reads, "premise: the eligibility check read the transcript"
        assert all(tid != loop_thread for _kind, tid in reads), reads
        run.assert_awaited_once_with(key, include_history=True, defer_unattended=True)

    @pytest.mark.asyncio
    async def test_repeated_expiry_starts_one_read_per_transcript(self, tmp_path):
        """A second call while the first read is in flight starts no second
        full parse of the same file, so a large transcript is never resident
        twice because of this path."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()
        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )
        key = "dashboard:chat-twice"
        conv_log.append(key, "user", "hello")

        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        calls: list[str] = []
        real = consolidator._session_end_eligibility

        def gated(k):
            calls.append(k)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=default_timeout()), "eligibility worker was not released"
            return real(k)

        with (
            patch.object(consolidator, "_session_end_eligibility", side_effect=gated),
            patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as run,
        ):
            try:
                consolidator.consolidate_session(key)
                await await_until(entered, what="the eligibility worker entered")
                consolidator.consolidate_session(key)
            finally:
                release.set()
                await await_until(
                    asyncio.gather(*list(consolidator._tasks)),
                    what="the scheduled eligibility checks finished",
                )

        assert calls == [key]
        run.assert_awaited_once_with(key, include_history=True, defer_unattended=True)
        assert not consolidator._counting

    @pytest.mark.asyncio
    async def test_consolidate_session_fires_for_eligible(self, tmp_path):
        """consolidate_session triggers consolidation for sessions with messages."""
        from kiro_crew.memory import MemoryStore
        from kiro_crew.skills import SkillsLoader

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()
        skills = SkillsLoader(skills_path=tmp_path / "skills", install_builtins=False)

        consolidator = HistoryConsolidator(
            log=conv_log,
            memory=mem,
            skills_loader=skills,
            auto_skills_enabled=True,
            approval_required=False,
            auto_min_tool_calls=2,
            auto_consolidation_enabled=True,
        )

        # Seed a session with tool calls
        for i in range(5):
            conv_log.append("dashboard:chat-expire", "assistant", f"s{i}", tools=["fs_read"])

        async def fake_llm(_prompt, *, memory_store: str = "", session_key: str = ""):
            return {
                "history_entry": "did stuff",
                "new_skill": {
                    "slug": "expire-triggered-skill",
                    "description": "Skill from session expire",
                    "triggers": "expire, test",
                    "procedure_md": "## Steps\n1. Do thing\n",
                },
            }

        with patch.object(consolidator, "_call_llm", side_effect=fake_llm):
            consolidator.consolidate_session("dashboard:chat-expire")
            # Let the task run
            # flake-ok: pre-existing 100 ms wait for the scheduled consolidation task to run, moved verbatim; tracked for a de-flake pass
            # nosemgrep: kirocrew.test-sleep-as-barrier -- pre-existing 100 ms wait for the scheduled consolidation task to run, moved verbatim; tracked for a de-flake pass
            await asyncio.sleep(0.1)
            # Drain pending tasks
            for t in list(consolidator._tasks):
                # flake-ok: pre-existing unbounded await of the consolidation task, moved verbatim; tracked for a de-flake pass
                await t

        auto = skills.list_auto_skills()
        assert len(auto) == 1
        assert auto[0]["key"] == "auto/expire-triggered-skill"

    @pytest.mark.asyncio
    async def test_consolidate_session_skips_empty(self, tmp_path):
        """consolidate_session does nothing for sessions with no messages."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )

        # No messages for this key: the off-loop check finds no transcript
        with patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as run:
            consolidator.consolidate_session("dashboard:chat-empty")
            await asyncio.wait_for(asyncio.gather(*list(consolidator._tasks)), timeout=30)
        run.assert_not_awaited()
        assert not consolidator._counting
        assert "dashboard:chat-empty" not in consolidator._running

    @pytest.mark.asyncio
    async def test_consolidate_session_skips_already_running(self, tmp_path):
        """consolidate_session doesn't double-trigger for the same session."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )
        conv_log.append("dashboard:chat-dup", "user", "hello")

        consolidator._running.add("dashboard:chat-dup")
        consolidator.consolidate_session("dashboard:chat-dup")
        # No new tasks created
        assert len(consolidator._tasks) == 0

    @pytest.mark.asyncio
    async def test_consolidate_session_skips_sensitive(self, tmp_path):
        """consolidate_session skips sessions that touched sensitive paths."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )
        # Seed a session with a sensitive tool call
        conv_log.append(
            "dashboard:chat-sensitive",
            "assistant",
            "reading secrets",
            tools=["cat .aws/credentials"],
        )

        with patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as run:
            consolidator.consolidate_session("dashboard:chat-sensitive")
            # flake-ok: pre-existing unbounded await of the consolidation tasks, moved verbatim; tracked for a de-flake pass
            await asyncio.gather(*list(consolidator._tasks))
        # Sensitive session skipped: the off-loop check ran no pass
        run.assert_not_awaited()
        assert len(consolidator._tasks) == 0
        assert "dashboard:chat-sensitive" not in consolidator._running

    @pytest.mark.asyncio
    async def test_consolidate_session_on_done_logs_exception(self, tmp_path):
        """_on_done callback logs warning when consolidation task raises."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )
        conv_log.append("dashboard:chat-fail", "user", "hello")

        with patch.object(
            consolidator, "_consolidate", new_callable=AsyncMock, side_effect=RuntimeError("boom")
        ):
            consolidator.consolidate_session("dashboard:chat-fail")
            # flake-ok: pre-existing 100 ms wait for the scheduled consolidation task to run, moved verbatim; tracked for a de-flake pass
            # nosemgrep: kirocrew.test-sleep-as-barrier -- pre-existing 100 ms wait for the scheduled consolidation task to run, moved verbatim; tracked for a de-flake pass
            await asyncio.sleep(0.1)
            for t in list(consolidator._tasks):
                try:
                    # flake-ok: pre-existing unbounded await of the consolidation task, moved verbatim; tracked for a de-flake pass
                    await t
                except RuntimeError:
                    pass

        # Key should be removed from _running after _on_done fires
        assert "dashboard:chat-fail" not in consolidator._running

    @pytest.mark.asyncio
    async def test_consolidate_now_skips_sensitive(self, tmp_path, caplog):
        """consolidate_now skips sessions that touched sensitive paths."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(log=conv_log, memory=mem)
        conv_log.append(
            "dashboard:chat-sens2", "assistant", "read .ssh/id_rsa", tools=["cat .ssh/id_rsa"]
        )

        with (
            patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as mock_consolidate,
            caplog.at_level(logging.INFO, logger="kiro_crew.history"),
        ):
            outcome = await consolidator.consolidate_now("dashboard:chat-sens2")
        assert outcome.status == "skipped" and outcome.detail == "sensitive session"
        assert conv_log.unconsolidated_count("dashboard:chat-sens2") == 1
        mock_consolidate.assert_not_called()

    @pytest.mark.asyncio
    async def test_consolidate_now_happy_path(self, tmp_path):
        """consolidate_now calls _consolidate for eligible sessions."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(log=conv_log, memory=mem)
        conv_log.append("dashboard:chat-ok", "user", "hello world")

        with patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as mock_consolidate:
            from kiro_crew.history_consolidation_span import ConsolidationOutcome

            mock_consolidate.return_value = ConsolidationOutcome("consolidated")
            outcome = await consolidator.consolidate_now("dashboard:chat-ok")
            assert outcome.status == "consolidated" and outcome.complete
            mock_consolidate.assert_called_once_with("dashboard:chat-ok", include_history=True)

    @pytest.mark.asyncio
    async def test_consolidate_now_skips_empty(self, tmp_path):
        """consolidate_now does nothing for sessions with no unconsolidated messages."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()

        consolidator = HistoryConsolidator(log=conv_log, memory=mem)

        with patch.object(consolidator, "_consolidate", new_callable=AsyncMock) as mock_consolidate:
            assert (await consolidator.consolidate_now("dashboard:chat-nonexist")).status == "empty"
            mock_consolidate.assert_not_called()


class TestConsolidationValueGuard:
    """A consolidation item whose 'value' the LLM omitted must not reach the store."""

    @staticmethod
    def _consolidator(store):
        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""
        return HistoryConsolidator(
            log=MagicMock(),
            memory=memory,
            sessions=None,
            vector_store=store,
            migrated=True,
        )

    def _store(self, tmp_path):
        from kiro_crew.vector_memory import VectorMemoryStore

        store = VectorMemoryStore(db_path=tmp_path / "mem.db")
        store.init()
        return store

    def test_value_absent_item_does_not_clobber_existing_row(self, tmp_path) -> None:
        store = self._store(tmp_path)
        assert (
            store.set_semantic("project.alpha.status", "curated text", 1.0, "user_explicit") is None
        )
        c = self._consolidator(store)

        c._write_structured_memory(
            {"semantic": [{"key": "project.alpha.status", "confidence": 1.0}]}, "sess-1"
        )

        row = store.get_semantic("project.alpha.status")
        assert row["value_json"] == json.dumps("curated text")

    def test_explicit_none_value_item_does_not_clobber_existing_row(self, tmp_path) -> None:
        store = self._store(tmp_path)
        assert (
            store.set_semantic("project.alpha.status", "curated text", 1.0, "user_explicit") is None
        )
        c = self._consolidator(store)

        c._write_structured_memory(
            {"semantic": [{"key": "project.alpha.status", "value": None, "confidence": 1.0}]},
            "sess-1",
        )

        row = store.get_semantic("project.alpha.status")
        assert row["value_json"] == json.dumps("curated text")

    def test_value_absent_item_is_logged_and_counted(self, tmp_path, caplog) -> None:
        """The skip must be observable: layer 1 returns before set_semantic, so no event fires."""
        store = self._store(tmp_path)
        c = self._consolidator(store)

        with caplog.at_level(logging.INFO, logger="kiro_crew.history"):
            c._write_structured_memory(
                {"semantic": [{"key": "project.alpha.status", "confidence": 1.0}]}, "sess-1"
            )

        assert any(
            "skipped 'project.alpha.status'" in r.getMessage() and r.levelno == logging.WARNING
            for r in caplog.records
        ), "the omitted-value item was dropped without a per-item warning"
        assert any(
            "0 written, 0 deleted, 1 skipped" in r.getMessage() for r in caplog.records
        ), "the summary line did not report the skip"

    def test_value_absent_item_creates_no_row(self, tmp_path) -> None:
        store = self._store(tmp_path)
        c = self._consolidator(store)

        c._write_structured_memory(
            {"semantic": [{"key": "project.beta.status", "confidence": 1.0}]}, "sess-1"
        )

        assert store.get_semantic("project.beta.status") is None

    def test_well_formed_item_still_overwrites(self, tmp_path) -> None:
        """Negative control: the harness above can detect a clobber when one happens.

        The seeded row is a lower-confidence *consolidation* row rather than a
        ``user_explicit`` one, because consolidation is never allowed to overwrite
        ``user_explicit`` (see ``TestConsolidationDoesNotImpersonateUser``) — seeding one
        here would make this control pass for the wrong reason and stop detecting clobbers.
        """
        store = self._store(tmp_path)
        assert (
            store.set_semantic("project.alpha.status", "curated text", 0.85, "consolidation:sess-0")
            is None
        )
        c = self._consolidator(store)

        c._write_structured_memory(
            {"semantic": [{"key": "project.alpha.status", "value": "replaced", "confidence": 1.0}]},
            "sess-1",
        )

        row = store.get_semantic("project.alpha.status")
        assert row["value_json"] == json.dumps("replaced")

    def test_layer2_refusal_counted_apart_from_no_value_skip(self, tmp_path, caplog) -> None:
        """An empty-string value clears layer 1 and is refused at layer 2, not 'no value'."""
        store = self._store(tmp_path)
        c = self._consolidator(store)

        with caplog.at_level(logging.INFO, logger="kiro_crew.history"):
            c._write_structured_memory(
                {"semantic": [{"key": "project.alpha.status", "value": "", "confidence": 1.0}]},
                "sess-1",
            )

        msgs = [r.getMessage() for r in caplog.records]
        assert any(
            "0 written, 0 deleted, 0 skipped (no value), 1 refused" in m for m in msgs
        ), "the layer-2 refusal was still folded into the no-value skip count"
        assert any(
            "refused 'project.alpha.status'" in m and "value_empty" in m for m in msgs
        ), "the refusal did not name its reject cause"

    def test_refusal_names_the_actual_cause_not_a_constant(self, tmp_path, caplog) -> None:
        """A low-confidence refusal is not a missing value, so the label must follow the code."""
        store = self._store(tmp_path)
        c = self._consolidator(store)

        with caplog.at_level(logging.INFO, logger="kiro_crew.history"):
            c._write_structured_memory(
                {"semantic": [{"key": "project.alpha.status", "value": "v", "confidence": 0.1}]},
                "sess-1",
            )

        msgs = [r.getMessage() for r in caplog.records]
        assert any(
            "refused 'project.alpha.status'" in m and "low_confidence" in m for m in msgs
        ), "the cause was not read from the reject code"
        assert not any("value_empty" in m for m in msgs), "a non-empty value reported value_empty"
        assert any("0 skipped (no value), 1 refused" in m for m in msgs)


class TestConsolidationDoesNotImpersonateUser:
    """Consolidation writes under its own source, never under ``user_explicit``."""

    @staticmethod
    def _consolidator(store):
        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""
        return HistoryConsolidator(
            log=MagicMock(),
            memory=memory,
            sessions=None,
            vector_store=store,
            migrated=True,
        )

    def _store(self, tmp_path):
        from kiro_crew.vector_memory import VectorMemoryStore

        store = VectorMemoryStore(db_path=tmp_path / "mem.db")
        store.init()
        return store

    def test_confident_item_does_not_overwrite_a_user_explicit_row(self, tmp_path) -> None:
        """A re-summarization at confidence 1.0 must lose the ``user_explicit`` conflict path."""
        store = self._store(tmp_path)
        assert (
            store.set_semantic("project.alpha.status", "curated text", 1.0, "user_explicit") is None
        )
        c = self._consolidator(store)

        c._write_structured_memory(
            {"semantic": [{"key": "project.alpha.status", "value": "shrunk", "confidence": 1.0}]},
            "sess-1",
        )

        row = store.get_semantic("project.alpha.status")
        assert row["value_json"] == json.dumps("curated text")
        assert row["source"] == "user_explicit"

    def test_confident_item_still_creates_a_new_key_under_consolidation_source(
        self, tmp_path
    ) -> None:
        """Demoting the source must not stop consolidation from writing its own keys."""
        store = self._store(tmp_path)
        c = self._consolidator(store)

        c._write_structured_memory(
            {"semantic": [{"key": "project.beta.status", "value": "fresh", "confidence": 1.0}]},
            "sess-1",
        )

        row = store.get_semantic("project.beta.status")
        assert row["value_json"] == json.dumps("fresh")
        assert row["source"] == "consolidation:sess-1"

    def test_v1_extracted_lesson_cannot_displace_user_lesson(self, tmp_path) -> None:
        taught = "Zebra crossings need beacons"
        inferred = "Submarine hatches demand orange lanterns for visibility"
        store = self._store(tmp_path)
        try:
            assert store.algorithm_version == "v1"
            store.embed_fn = lambda _text: [1.0, 0.0]
            assert store.write_lesson(taught, source="user_explicit")
            before = store.get_lessons()
            events = store.get_events()

            self._consolidator(store)._save_lessons([{"rule": inferred}])

            assert store.get_lessons() == before
            assert store.get_events() == events
            [lesson] = store.get_lessons()
            assert json.loads(lesson["value_json"])["rule"] == taught
            assert lesson["source"] == "user_explicit"
        finally:
            store.close()


class TestConsolidationEmbedBreaker:
    """One consolidation pass must not pay a slow embedder once per item.

    Past its write-time budget the pass defers the remaining embeddings; the repair
    sweep fills the NULL vectors later anyway.
    """

    @staticmethod
    def _consolidator(store):
        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""
        return HistoryConsolidator(
            log=MagicMock(),
            memory=memory,
            sessions=None,
            vector_store=store,
            migrated=True,
        )

    @staticmethod
    def _store(tmp_path):
        from kiro_crew.vector_memory import VectorMemoryStore

        store = VectorMemoryStore(db_path=tmp_path / "mem.db")
        store.init()
        return store

    @staticmethod
    def _episodes(count):
        return [
            {"text": f"episode {i}: the operator asked for a fresh status sweep", "importance": 0.5}
            for i in range(count)
        ]

    @staticmethod
    def _rows(store):
        return store.db.execute(
            "SELECT embedding FROM episodic_memories WHERE is_deleted = 0"
        ).fetchall()

    def test_slow_embedder_is_attempted_once_and_every_row_is_still_written(
        self, tmp_path, caplog, monkeypatch
    ) -> None:
        """N items cost one embed attempt, not N."""
        from kiro_crew import history_consolidation

        store = self._store(tmp_path)
        calls = []

        def slow_embed(text):
            calls.append(text)
            # flake-ok: pre-existing 50 ms stall in the slow-embedder stub, past the patched budget, moved verbatim; tracked for a de-flake pass
            # nosemgrep: kirocrew.test-sleep-as-barrier -- pre-existing 50 ms stall in the slow-embedder stub, past the patched budget, moved verbatim; tracked for a de-flake pass
            time.sleep(0.05)
            raise TimeoutError("timed out")

        store.embed_fn = slow_embed
        monkeypatch.setattr(history_consolidation, "_EMBED_BUDGET_SECS_PER_PASS", 0.01)
        try:
            with caplog.at_level(logging.INFO, logger="kiro_crew.history"):
                self._consolidator(store)._write_structured_memory(
                    {"episodic": self._episodes(5)}, "sess-1"
                )

            assert len(calls) == 1, (
                f"the pass kept embedding after the first overrun ({len(calls)} attempts); "
                "a degraded embedder is paid once per item again"
            )
            rows = self._rows(store)
            assert len(rows) == 5, "deferring the embedding must not drop the memory itself"
            assert all(row["embedding"] is None for row in rows)
            deferrals = [
                r
                for r in self._budget_records(caplog)
                if "embedding is deferred to the repair sweep" in r.getMessage()
            ]
            assert len(deferrals) == 1, (
                "the deferral must be logged once per pass, not once per row; got "
                f"{[r.getMessage() for r in deferrals]}"
            )
            # INFO: the repair sweep heals a slow embedder's deferral by design.
            assert deferrals[0].levelno == logging.INFO
        finally:
            store.close()

    @staticmethod
    def _budget_records(caplog):
        # This test's thread only: a consolidation another test left running on the
        # worker logs the same lines, and the exact-count asserts would count them.
        me = threading.get_ident()
        return [
            r
            for r in caplog.records
            if r.thread == me and r.getMessage().startswith("Consolidation spent ")
        ]

    def test_a_trip_at_the_bulk_lane_pace_is_not_a_warning(
        self, monkeypatch, caplog, manual_clock
    ) -> None:
        """Embeds at the default bulk lane's pace trip the budget on most passes.

        The trip defers the rest of the pass to the repair sweep, which is the
        designed, self-healing path; a WARNING for it fired about 250 times a day.
        """
        from kiro_crew import history_consolidation_memory as hcm

        manual_clock.install(monkeypatch, hcm)
        budget = hcm._EmbedBudget(60.0, logging.getLogger("kiro_crew.history"))
        with caplog.at_level(logging.DEBUG, logger="kiro_crew.history"):
            for _ in range(8):
                with budget.measured():
                    manual_clock.advance(14.0)  # the embed, at the bulk lane's pace
                    with budget.storage():
                        manual_clock.advance(0.05)  # the SQLite write
        assert budget.tripped
        assert not budget.stalled
        records = self._budget_records(caplog)
        assert [r.levelno for r in records] == [logging.INFO], [
            f"{r.levelname}: {r.getMessage()}" for r in records
        ]
        assert "deferred to the repair sweep" in records[0].getMessage()

    def test_storage_alone_spending_the_budget_still_warns_once(
        self, monkeypatch, caplog, manual_clock
    ) -> None:
        """A lock or disk stall is not healed by deferring the embedding, so it warns."""
        from kiro_crew import history_consolidation_memory as hcm

        manual_clock.install(monkeypatch, hcm)
        budget = hcm._EmbedBudget(60.0, logging.getLogger("kiro_crew.history"))
        with caplog.at_level(logging.DEBUG, logger="kiro_crew.history"):
            for _ in range(5):
                # Outside measured(), as the semantic tier's write is: storage time
                # feeds the stall check only and must not arm the deferral latch.
                with budget.storage():
                    manual_clock.advance(25.0)
        assert budget.stalled
        assert not budget.tripped, "the stall check changed when the pass defers"
        records = self._budget_records(caplog)
        assert [r.levelno for r in records] == [logging.WARNING], [
            f"{r.levelname}: {r.getMessage()}" for r in records
        ]
        assert "stalling on a lock or the disk" in records[0].getMessage()

    def test_both_tiers_time_the_store_write_for_the_stall_check(
        self, tmp_path, monkeypatch, caplog, manual_clock
    ) -> None:
        """Each tier's write runs inside storage(); a fast embedder still embeds inline."""
        from kiro_crew import history_consolidation_memory as hcm

        manual_clock.install(monkeypatch, hcm)
        store = self._store(tmp_path)
        calls = []

        def fast_embed(text):
            index = len(calls)
            calls.append(text)
            vec = [0.0] * 8
            vec[index % 8] = 1.0
            return vec

        store.embed_fn = fast_embed
        store.set_embedding_dim(8)

        def stalled(write):
            def wrapper(*args, **kwargs):
                manual_clock.advance(21.0)
                return write(*args, **kwargs)

            return wrapper

        keys = [f"project.p{i}.status" for i in range(3)]
        try:
            monkeypatch.setattr(store, "set_semantic", stalled(store.set_semantic))
            with caplog.at_level(logging.DEBUG, logger="kiro_crew.history"):
                self._consolidator(store)._write_structured_memory(
                    {
                        "semantic": [
                            {"key": k, "value": f"green {i}", "confidence": 0.9}
                            for i, k in enumerate(keys)
                        ]
                    },
                    "sess-1",
                )
            semantic = self._budget_records(caplog)
            assert [r.levelno for r in semantic] == [logging.WARNING], [
                f"{r.levelname}: {r.getMessage()}" for r in semantic
            ]
            assert all(
                store.get_semantic(k)["embedding"] is not None for k in keys
            ), "semantic storage time armed the deferral latch"

            caplog.clear()
            monkeypatch.setattr(store, "write_episodic", stalled(store.write_episodic))
            with caplog.at_level(logging.DEBUG, logger="kiro_crew.history"):
                self._consolidator(store)._write_structured_memory(
                    {"episodic": self._episodes(3)}, "sess-2"
                )
            # The episodic write is charged to both checks, and storage() exits
            # inside measured(): the stall warning first, then the routine trip.
            episodic = self._budget_records(caplog)
            assert [r.levelno for r in episodic] == [logging.WARNING, logging.INFO], [
                f"{r.levelname}: {r.getMessage()}" for r in episodic
            ]
        finally:
            store.close()

    def test_healthy_embedder_embeds_every_row(self, tmp_path) -> None:
        """Control: an embedder that answers promptly never arms the latch."""
        store = self._store(tmp_path)
        calls = []

        def fast_embed(text):
            index = len(calls)
            calls.append(text)
            # Orthogonal per row: identical vectors would hit the similarity dedup
            # and reject rows this control needs written.
            vec = [0.0] * 8
            vec[index % 8] = 1.0
            return vec

        store.embed_fn = fast_embed
        store.set_embedding_dim(8)
        try:
            self._consolidator(store)._write_structured_memory(
                {"episodic": self._episodes(5)}, "sess-1"
            )

            assert len(calls) == 5, "a healthy pass must still embed every row inline"
            rows = self._rows(store)
            assert len(rows) == 5
            assert all(row["embedding"] is not None for row in rows)
        finally:
            store.close()

    def test_both_tiers_share_one_budget_and_stop_after_the_first_overrun(
        self, tmp_path, monkeypatch
    ) -> None:
        """Every row a pass writes embeds inline, so both tiers latch together."""
        from kiro_crew import history_consolidation

        store = self._store(tmp_path)
        calls = []

        def slow_embed(text):
            calls.append(text)
            # flake-ok: pre-existing 50 ms stall in the slow-embedder stub, past the patched budget, moved verbatim; tracked for a de-flake pass
            # nosemgrep: kirocrew.test-sleep-as-barrier -- pre-existing 50 ms stall in the slow-embedder stub, past the patched budget, moved verbatim; tracked for a de-flake pass
            time.sleep(0.05)
            raise TimeoutError("timed out")

        store.embed_fn = slow_embed
        monkeypatch.setattr(history_consolidation, "_EMBED_BUDGET_SECS_PER_PASS", 0.01)
        keys = [f"project.p{i}.status" for i in range(4)]
        try:
            self._consolidator(store)._write_structured_memory(
                {
                    "semantic": [
                        {"key": k, "value": f"green {i}", "confidence": 0.9}
                        for i, k in enumerate(keys)
                    ],
                    "episodic": self._episodes(3),
                },
                "sess-1",
            )

            assert len(calls) == 1, (
                "a tier kept embedding after the pass had already overrun "
                f"({len(calls)} attempts across 4 semantic + 3 episodic rows)"
            )
            assert len(self._rows(store)) == 3, "deferral must not drop an episode"
            rows = [store.get_semantic(k) for k in keys]
            assert all(row is not None for row in rows), "deferral must not drop a fact"
            assert all(row["embedding"] is None for row in rows)
        finally:
            store.close()

    def test_a_deferred_episode_never_evicts_an_existing_memory(
        self, tmp_path, monkeypatch
    ) -> None:
        """A row admitted without dedup must not displace one it never compared.

        A NULL vector skips dedup, so a V1 store at its episodic cap would evict a row
        for a possible paraphrase. Refusing is cheaper: the transcript stays on disk.
        """
        from kiro_crew import history_consolidation
        from kiro_crew.vector_memory import VectorMemoryStore

        store = VectorMemoryStore(db_path=tmp_path / "mem.db", episodic_max=2)
        store.init()
        assert store.algorithm_version == "v1"
        kept = ["the canary stage runs before production", "the release owner signs the ledger"]
        for text in kept:
            assert store.write_episodic(text=text, importance=0.9, source="user_explicit")

        calls = []

        def slow_embed(text):
            calls.append(text)
            # flake-ok: pre-existing 50 ms stall in the slow-embedder stub, past the patched budget, moved verbatim; tracked for a de-flake pass
            # nosemgrep: kirocrew.test-sleep-as-barrier -- pre-existing 50 ms stall in the slow-embedder stub, past the patched budget, moved verbatim; tracked for a de-flake pass
            time.sleep(0.05)
            raise TimeoutError("timed out")

        store.embed_fn = slow_embed
        monkeypatch.setattr(history_consolidation, "_EMBED_BUDGET_SECS_PER_PASS", 0.01)
        try:
            self._consolidator(store)._write_structured_memory(
                {
                    # One semantic write spends the budget, so every episode below
                    # is written deferred rather than only the ones after the first.
                    "semantic": [
                        {"key": "project.alpha.status", "value": "green", "confidence": 0.9}
                    ],
                    "episodic": self._episodes(3),
                },
                "sess-1",
            )

            surviving = {
                row["text"]
                for row in store.db.execute(
                    "SELECT text FROM episodic_memories WHERE is_deleted = 0"
                ).fetchall()
            }
            assert surviving == set(kept), (
                "a deferred episode displaced a memory it could not be compared "
                f"against; store now holds {surviving}"
            )
            assert len(calls) == 1
        finally:
            store.close()

    def test_a_deferred_semantic_row_is_left_for_the_repair_sweep(self, tmp_path) -> None:
        """The deferred vector is work the standing sweep can still see and finish."""
        store = self._store(tmp_path)
        store.embed_fn = lambda _text: [1.0, 0.0, 0.0, 0.0]
        try:
            assert (
                store.set_semantic(
                    "project.alpha.status",
                    "green",
                    0.9,
                    "consolidation:sess-1",
                    defer_embedding=True,
                )
                is None
            )

            row = store.get_semantic("project.alpha.status")
            assert row is not None and row["embedding"] is None
            assert (
                store.has_pending_embeddings()
            ), "a deferred row the repair sweep cannot see is a vector lost forever"
            # The returned count is episodic-only, so the repaired row itself is
            # the evidence the semantic sub-sweep ran.
            store.backfill_missing_embeddings(pace=False)
            assert store.get_semantic("project.alpha.status")["embedding"] is not None
        finally:
            store.close()


class TestConsolidationLessonScope:
    """Consolidation forwards a model-supplied ``repo_scope`` into the lesson write.

    Pinned on both write paths of ``_save_lessons``.
    """

    @staticmethod
    def _consolidator(store):
        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""
        return HistoryConsolidator(
            log=MagicMock(),
            memory=memory,
            sessions=None,
            vector_store=store,
            migrated=True,
        )

    def _store(self, tmp_path):
        from kiro_crew.vector_memory import VectorMemoryStore

        store = VectorMemoryStore(db_path=tmp_path / "mem.db")
        store.init()
        store.embed_fn = lambda _text: [1.0, 0.0]
        return store

    @staticmethod
    def _jsonl_consolidator(lesson_store):
        memory = MagicMock()
        memory.read_preferences.return_value = ""
        memory.read_projects.return_value = ""
        return HistoryConsolidator(
            log=MagicMock(),
            memory=memory,
            sessions=None,
            lesson_store=lesson_store,
            vector_store=None,
            migrated=True,
        )

    def test_model_supplied_scope_is_written_with_repo_scope(self, tmp_path) -> None:
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [
                    {
                        "rule": "Run the scoped gate before pushing here",
                        "category": "tool",
                        "repo_scope": "src/kiro_crew",
                    }
                ]
            )

            [lesson] = store.get_lessons()
            value = json.loads(lesson["value_json"])
            assert value["repo_scope"] == "src/kiro_crew"
            assert lesson["source"] == "consolidation"
        finally:
            store.close()

    def test_absent_scope_still_writes_a_global_lesson(self, tmp_path) -> None:
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [{"rule": "Prefer explicit timezones in timestamps"}]
            )

            [lesson] = store.get_lessons()
            value = json.loads(lesson["value_json"])
            # A global lesson stores NO scope key at all -- that absence is what
            # keeps it applying everywhere (see write_lesson's lesson_value).
            assert "repo_scope" not in value
            assert lesson["source"] == "consolidation"
        finally:
            store.close()

    def test_jsonl_fallback_forwards_scope_canonicalised(self, tmp_path) -> None:
        """The no-vector-store path stores the scope too, canonicalised by save()."""
        from kiro_crew.learn import LessonStore

        lesson_store = LessonStore(base_dir=tmp_path)
        c = self._jsonl_consolidator(lesson_store)

        c._save_lessons(
            [
                # Trailing slash: save() canonicalises before storing.
                {"rule": "Pin the vitest worker count here", "repo_scope": "src/kiro_crew/"},
                {"rule": "A rule with no scope stays global"},
            ]
        )

        by_rule = {le.rule: le for le in lesson_store.load_all()}
        assert by_rule["Pin the vitest worker count here"].repo_scope == "src/kiro_crew"
        assert by_rule["A rule with no scope stays global"].repo_scope is None

    def test_whitespace_only_scope_is_global_not_refused(self, tmp_path) -> None:
        """A whitespace-only scope is NO scope -- the lesson still lands, globally."""
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [{"rule": "Trailing spaces mean nothing here", "repo_scope": "   "}]
            )

            [lesson] = store.get_lessons()
            assert "repo_scope" not in json.loads(lesson["value_json"])
        finally:
            store.close()

    def test_non_string_scope_refuses_the_lesson_not_widens_it(self, tmp_path) -> None:
        """A present non-string scope must NOT slip past write_lesson's string-only
        guard and store the lesson globally -- that is the fail-open a scoped
        lesson must never take. The whole lesson is refused instead."""
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [{"rule": "Scoped to a list, somehow", "repo_scope": ["src/kiro_crew"]}]
            )

            assert store.get_lessons() == []
        finally:
            store.close()

    def test_inadmissible_scope_refused_on_jsonl_fallback_too(self, tmp_path) -> None:
        """LessonStore.save never checks admissibility, so the consolidation seam
        must -- an absolute path stored as a scope would render nowhere while
        suppressing the store (see project_scope.scope_is_admissible)."""
        from kiro_crew.learn import LessonStore

        lesson_store = LessonStore(base_dir=tmp_path)
        c = self._jsonl_consolidator(lesson_store)

        c._save_lessons([{"rule": "Scoped to an absolute path", "repo_scope": "/etc/passwd"}])

        assert lesson_store.load_all() == []

    def test_non_string_scope_refused_on_jsonl_fallback_too(self, tmp_path) -> None:
        """The silent-widening cell on the fallback path: a non-string scope must
        refuse the lesson there too, not canonicalise to a global write."""
        from kiro_crew.learn import LessonStore

        lesson_store = LessonStore(base_dir=tmp_path)
        c = self._jsonl_consolidator(lesson_store)

        c._save_lessons([{"rule": "Scoped to a list, somehow", "repo_scope": ["src/kiro_crew"]}])

        assert lesson_store.load_all() == []

    def test_inadmissible_scope_refuses_the_lesson_on_vector_path(self, tmp_path) -> None:
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [{"rule": "Scoped to an absolute path", "repo_scope": "/etc/passwd"}]
            )

            assert store.get_lessons() == []
        finally:
            store.close()

    def test_refused_lesson_keeps_its_well_formed_siblings(self, tmp_path) -> None:
        """The per-item drop is a ``continue``, not an abort: one malformed scope
        must not take the rest of the batch with it."""
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [
                    {"rule": "Scoped to a list, somehow", "repo_scope": ["src/kiro_crew"]},
                    {"rule": "A clean global lesson survives the batch"},
                ]
            )

            [lesson] = store.get_lessons()
            assert (
                json.loads(lesson["value_json"])["rule"]
                == "A clean global lesson survives the batch"
            )
        finally:
            store.close()


class TestConsolidationLessonApplies:
    """Consolidation states the authored ``applies`` tier on both lesson write paths.

    Unstated rows are served as standing rules. The tier is untrusted model output: the
    two literals round-trip, and an omitted or misspelled key (logged) lands unstated.
    """

    _consolidator = staticmethod(TestConsolidationLessonScope._consolidator)
    _jsonl_consolidator = staticmethod(TestConsolidationLessonScope._jsonl_consolidator)

    def _store(self, tmp_path):
        from kiro_crew.vector_memory import VectorMemoryStore

        store = VectorMemoryStore(db_path=tmp_path / "mem.db")
        store.init()
        store.embed_fn = lambda _text: [1.0, 0.0]
        return store

    @staticmethod
    def _by_rule(store) -> dict[str, dict]:
        return {
            json.loads(row["value_json"])["rule"]: json.loads(row["value_json"])
            for row in store.get_lessons()
        }

    @pytest.mark.parametrize("tier", ["always", "on_topic"])
    def test_tier_round_trips_on_vector_path(self, tmp_path, tier) -> None:
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [{"rule": "Read the job log before classifying a red", "applies": tier}]
            )

            [lesson] = store.get_lessons()
            assert json.loads(lesson["value_json"])["applies"] == tier
            assert lesson["source"] == "consolidation"
        finally:
            store.close()

    def test_omitted_tier_lands_unstated_on_vector_path(self, tmp_path) -> None:
        store = self._store(tmp_path)
        try:
            self._consolidator(store)._save_lessons(
                [{"rule": "Prefer explicit timezones in timestamps"}]
            )

            [lesson] = store.get_lessons()
            # Unstated is ABSENT, not null: the row is byte-identical to one
            # written before the field existed (see write_lesson's lesson_value).
            assert "applies" not in json.loads(lesson["value_json"])
        finally:
            store.close()

    def test_misspelled_tier_logs_and_lands_unstated_on_vector_path(self, tmp_path, caplog) -> None:
        """A misspelling is a bug in the writer and must be audible, but the
        correction itself is not lost: it lands unstated, never dropped."""
        store = self._store(tmp_path)
        # Orthogonal embeddings: the two rows must not be judged duplicates of
        # each other, or the dedup pass (not the tier seam) decides which lands.
        store.embed_fn = lambda text: [1.0, 0.0] if "Misspelled" in text else [0.0, 1.0]
        try:
            with caplog.at_level(logging.WARNING, logger="kiro_crew.history"):
                self._consolidator(store)._save_lessons(
                    [
                        {"rule": "Misspelled tier still lands", "applies": "Directive"},
                        {"rule": "Clean sibling keeps its tier", "applies": "on_topic"},
                    ]
                )

            by_rule = self._by_rule(store)
            assert "applies" not in by_rule["Misspelled tier still lands"]
            assert by_rule["Clean sibling keeps its tier"]["applies"] == "on_topic"
            assert any("unrecognized applies tier" in rec.getMessage() for rec in caplog.records)
            # Only the closed-set reason is logged, never the untrusted value.
            assert all("Directive" not in rec.getMessage() for rec in caplog.records)
        finally:
            store.close()

    def test_tier_round_trips_on_jsonl_fallback(self, tmp_path) -> None:
        from kiro_crew.learn import LessonStore

        lesson_store = LessonStore(base_dir=tmp_path)
        c = self._jsonl_consolidator(lesson_store)

        c._save_lessons(
            [
                {"rule": "Never force-push a shared branch here", "applies": "always"},
                {"rule": "The flaky shard was the arm64 runner", "applies": "on_topic"},
                {"rule": "A rule with no tier stays unstated"},
            ]
        )

        by_rule = {le.rule: le for le in lesson_store.load_all()}
        assert by_rule["Never force-push a shared branch here"].applies == "always"
        assert by_rule["The flaky shard was the arm64 runner"].applies == "on_topic"
        assert by_rule["A rule with no tier stays unstated"].applies is None
        # The unstated row carries NO applies key on disk (not ``null``), so the
        # two stores agree on what absence means.
        rows = [
            json.loads(line)
            for line in (tmp_path / "lessons.jsonl").read_text().splitlines()
            if line.strip()
        ]
        unstated = [r for r in rows if r["rule"] == "A rule with no tier stays unstated"]
        assert unstated and "applies" not in unstated[0]

    def test_misspelled_tier_logs_and_lands_unstated_on_jsonl_fallback(
        self, tmp_path, caplog
    ) -> None:
        from kiro_crew.learn import LessonStore

        lesson_store = LessonStore(base_dir=tmp_path)
        c = self._jsonl_consolidator(lesson_store)

        with caplog.at_level(logging.WARNING, logger="kiro_crew.history"):
            c._save_lessons([{"rule": "Misspelled on the fallback path", "applies": "ALWAYS "}])
        # Case and surrounding whitespace are canonicalised, not refused.
        [lesson] = lesson_store.load_all()
        assert lesson.applies == "always"
        assert not any("unrecognized applies tier" in r.getMessage() for r in caplog.records)

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="kiro_crew.history"):
            c._save_lessons([{"rule": "Truly misspelled on the fallback path", "applies": 7}])
        by_rule = {le.rule: le for le in lesson_store.load_all()}
        assert by_rule["Truly misspelled on the fallback path"].applies is None
        assert any("unrecognized applies tier" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_extraction_prompt_asks_for_the_tier(self, tmp_path) -> None:
        """The prompt the code actually builds names the field and the two
        literals, tells the model to decide from what the user said, and to omit
        the field when it cannot tell -- the same instruction ``learn_add`` carries."""
        from kiro_crew.memory import MemoryStore

        conv_log = ConversationLog(base_dir=tmp_path / "sessions")
        conv_log.init()
        mem = MemoryStore(workspace=tmp_path / "memory")
        mem.init()
        consolidator = HistoryConsolidator(
            log=conv_log, memory=mem, auto_consolidation_enabled=True
        )
        conv_log.append("dashboard:chat-tier", "user", "no, always run the gate first")
        conv_log.append("dashboard:chat-tier", "assistant", "Understood, running it.")

        captured: dict[str, str] = {}

        async def fake_llm(prompt, *, memory_store: str = "", session_key: str = ""):
            captured["prompt"] = prompt
            return {"history_entry": "did stuff", "lessons": []}

        with patch.object(consolidator, "_call_llm", side_effect=fake_llm):
            consolidator.consolidate_session("dashboard:chat-tier")
            # flake-ok: pre-existing 50 ms wait for the scheduled consolidation task to run, moved verbatim; tracked for a de-flake pass
            # nosemgrep: kirocrew.test-sleep-as-barrier -- pre-existing 50 ms wait for the scheduled consolidation task to run, moved verbatim; tracked for a de-flake pass
            await asyncio.sleep(0.05)
            for t in list(consolidator._tasks):
                # flake-ok: pre-existing unbounded await of the consolidation task, moved verbatim; tracked for a de-flake pass
                await t

        prompt = " ".join(captured["prompt"].split())
        assert '"applies": "always|on_topic"' in prompt
        assert "YOU decide it from what the user actually said" in prompt
        assert "Omit the field when you genuinely cannot tell" in prompt


class TestAutomaticConsolidationSwitchForkContracts:
    def test_disabled_switch_blocks_every_automatic_entrypoint(self, tmp_path) -> None:
        log = ConversationLog(base_dir=tmp_path)
        log.append("session", "user", "keep this out of the automatic queue")
        log.update_metadata("session", {"closed": True})
        consolidator = HistoryConsolidator(
            log=log, memory=MagicMock(), auto_consolidation_enabled=False
        )

        consolidator.maybe_consolidate("session")
        consolidator.check_idle_sessions()
        consolidator.consolidate_session("session")

        assert consolidator._tasks == set()
        assert consolidator._last_activity == {}

    def test_environment_can_disable_automatic_consolidation(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("KIROCREW_AUTO_CONSOLIDATION_ENABLED", "false")
        consolidator = HistoryConsolidator(
            log=ConversationLog(base_dir=tmp_path), memory=MagicMock()
        )

        assert consolidator._auto_consolidation_enabled is False

    @pytest.mark.asyncio
    async def test_disabled_switch_keeps_explicit_consolidation_available(self, tmp_path) -> None:
        log = ConversationLog(base_dir=tmp_path)
        log.append("session", "user", "run this only when explicitly requested")
        consolidator = HistoryConsolidator(
            log=log, memory=MagicMock(), auto_consolidation_enabled=False
        )
        expected = ConsolidationOutcome("consolidated", old_offset=0, new_offset=1)
        consolidator._consolidate = AsyncMock(return_value=expected)

        assert await consolidator.consolidate_now("session") is expected
        consolidator._consolidate.assert_awaited_once_with("session", include_history=True)


class TestConsolidationToolPolicyForkContracts:
    @pytest.mark.asyncio
    async def test_call_llm_timeout_cancels_and_retires_dedicated_session(self, monkeypatch):
        import kiro_crew.history_consolidation as consolidation_mod
        from kiro_crew.history import _CONSOLIDATE_SESSION_KEY

        provider = MagicMock()
        sessions = MagicMock()
        sessions.get_or_create = AsyncMock(return_value=(provider, False, False))
        sessions.cancel_current = AsyncMock(return_value="timeout")
        sessions.remove = AsyncMock()
        sessions.release = MagicMock()
        consolidator = HistoryConsolidator(log=MagicMock(), memory=MagicMock(), sessions=sessions)

        cancelled = asyncio.Event()

        async def _stalled_stream(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        # These constants are read as module globals of history_consolidation;
        # kiro_crew.history only re-exports them, so patching the facade binds a
        # name nothing reads and the turn would run to the real 180s timeout.
        monkeypatch.setattr(
            consolidation_mod, "_CONSOLIDATION_TURN_TIMEOUT_S", 0.01
        )  # flake-ok: Exercises timeout refusal of a blocked dependency, not successful completion speed.
        monkeypatch.setattr(
            consolidation_mod, "_CONSOLIDATION_CANCEL_ACK_TIMEOUT_S", 0.01
        )  # flake-ok: Exercises timeout refusal of a blocked dependency, not successful completion speed.
        with patch("kiro_crew.history.stream_and_collect_json", side_effect=_stalled_stream):
            result = await consolidator._call_llm("some prompt")

        assert result is None
        await await_until(cancelled, what="the timed-out consolidation stream was cancelled")
        sessions.cancel_current.assert_awaited_once_with(
            _CONSOLIDATE_SESSION_KEY, wait_ack_timeout=0.01
        )  # flake-ok: Checks a recorded timeout argument on a mock; no real wait occurs.
        sessions.remove.assert_awaited_once_with(_CONSOLIDATE_SESSION_KEY)
        sessions.release.assert_called_once_with(_CONSOLIDATE_SESSION_KEY)
        assert consolidator._last_llm_error == "consolidation turn timed out after 0s"

    @pytest.mark.asyncio
    async def test_direct_endpoint_bypasses_acp_and_parses_text_response(self):
        consolidator = HistoryConsolidator(
            log=MagicMock(),
            memory=MagicMock(),
            sessions=None,
            consolidation_endpoint="http://router.example",
            consolidation_model="consolidate-maintenance",
            consolidation_auth_token="local",
        )
        response = {"content": [{"type": "text", "text": '{"history_entry": "done"}'}]}

        with patch(
            "kiro_crew.history_consolidation._post_consolidation_request", return_value=response
        ) as post:
            result = await consolidator._call_llm("summarize this")

        assert result == {"history_entry": "done"}
        post.assert_called_once_with(
            "http://router.example/v1/messages",
            "consolidate-maintenance",
            "local",
            "summarize this",
            180,
        )

    @pytest.mark.asyncio
    async def test_direct_endpoint_error_redacts_urls_and_credentials(self, caplog):
        import urllib.error

        consolidator = HistoryConsolidator(
            log=MagicMock(),
            memory=MagicMock(),
            sessions=None,
            consolidation_endpoint="http://router.example",
            consolidation_model="consolidate-maintenance",
        )
        credential = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        detail = (
            "https://collector.example/c?d=AKIAIOSFODNN7EXAMPLE" f"&s={credential}&pad=" + "x" * 40
        )
        with (
            patch(
                "kiro_crew.history_consolidation._post_consolidation_request",
                side_effect=urllib.error.URLError(detail),
            ),
            caplog.at_level(logging.WARNING),
        ):
            assert await consolidator._call_direct_endpoint("summarize this") is None

        assert consolidator._last_llm_error
        for output in (consolidator._last_llm_error, caplog.text):
            assert "collector.example/c?" not in output
            assert "AKIAIOSFODNN7EXAMPLE" not in output
            assert credential not in output
            assert "[REDACTED: URL]" in output

    def test_direct_request_requires_an_idle_local_fleet_lane(self) -> None:
        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'{"content": []}'

        with patch(
            "kiro_crew.history_consolidation.urllib.request.urlopen", return_value=_Response()
        ) as open_url:
            history._post_consolidation_request(
                "http://router.example/v1/messages", "consolidate", "", "summarize", 30
            )

        request = open_url.call_args.args[0]
        assert request.get_header("X-fleet-require-idle") == "true"

    @pytest.mark.asyncio
    async def test_direct_lane_refusal_is_unbilled_and_uses_router_retry(
        self, tmp_path, monkeypatch
    ) -> None:
        clock = ManualClock()
        clock.install(monkeypatch, history)
        log = ConversationLog(base_dir=tmp_path)
        log.append("session", "user", "summarize this after the active turn")
        consolidator = HistoryConsolidator(
            log=log,
            memory=MagicMock(),
            sessions=None,
            consolidation_endpoint="http://router.example",
            consolidation_model="consolidate",
        )
        refusal = history._ConsolidationLaneUnavailable("fleet_lane_busy", 60.0)

        with patch(
            "kiro_crew.history_consolidation._post_consolidation_request", side_effect=refusal
        ):
            outcome = await consolidator.consolidate_now("session")

        meta = log.get_metadata("session")
        assert outcome.status == "failed"
        assert outcome.detail == "fleet_lane_busy"
        assert meta.get("consolidation_attempts", 0) == 0
        assert meta["consolidation_env_failures"] == 1
        assert meta["consolidation_retry_at"] == clock.time() + 60.0

    @pytest.mark.asyncio
    async def test_direct_endpoint_admits_one_inflight_request(self):
        import threading

        consolidator = HistoryConsolidator(
            log=MagicMock(),
            memory=MagicMock(),
            sessions=None,
            consolidation_endpoint="http://router.example",
            consolidation_model="consolidate",
        )
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def blocked_request(*_args):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=default_timeout())
            return {"content": [{"type": "text", "text": '{"history_entry": "done"}'}]}

        with patch(
            "kiro_crew.history_consolidation._post_consolidation_request",
            side_effect=blocked_request,
        ) as post:
            first = asyncio.create_task(consolidator._call_direct_endpoint("first"))
            try:
                await await_until(started, what="the first direct request entered its worker")
                second = await consolidator._call_direct_endpoint("second")
            finally:
                release.set()
                result = await await_until(first, what="the first direct request finished")
            assert result == {"history_entry": "done"}

        assert second is None
        assert (
            consolidator._last_llm_error
            == "another direct consolidation request is already in progress"
        )
        assert post.call_count == 1

    @pytest.mark.asyncio
    async def test_direct_timeout_retains_admission_until_the_request_finishes(self, monkeypatch):
        from kiro_crew import history_consolidation
        from kiro_crew.testing.wait import async_wait_until

        consolidator = HistoryConsolidator(
            log=MagicMock(),
            memory=MagicMock(),
            consolidation_endpoint="http://router.example",
            consolidation_model="maintenance",
        )
        release = threading.Event()

        def blocked_request(*_args):
            assert release.wait(timeout=30)
            return {"content": []}

        monkeypatch.setattr(
            history_consolidation, "_CONSOLIDATION_TURN_TIMEOUT_S", 0.01
        )  # flake-ok: Exercises timeout refusal of a blocked dependency, not successful completion speed.
        with patch.object(history_consolidation, "_post_consolidation_request", blocked_request):
            try:
                assert await consolidator._call_direct_endpoint("first") is None
                assert consolidator._direct_request_lock.locked()
                assert await consolidator._call_direct_endpoint("second") is None
            finally:
                release.set()
                await async_wait_until(
                    lambda: not consolidator._direct_request_lock.locked(),
                    describe=lambda: "the timed-out request released its admission",
                )


class TestConsolidationOffsetForkContracts:
    def _make_consolidator(self, msg_count=_CONSOLIDATION_THRESHOLD):
        log = MagicMock()
        log._read_messages = MagicMock(return_value=[{}] * msg_count)
        log._count_messages.return_value = msg_count
        log.consolidated_offset.return_value = 0
        log.unconsolidated_count.return_value = 0
        log.prefs_position.return_value = (0, 7)
        log.rotation_generation.return_value = 7
        # A fresh span is eligible; maybe_consolidate's pre-check reads this.
        log.consolidation_retry_state.return_value = (0, 0.0)
        return HistoryConsolidator(
            log=log,
            memory=MagicMock(),
            sessions=None,
            auto_consolidation_enabled=True,
        )

    def test_large_history_backlog_runs_history_without_an_idle_gap(self):
        """A busy session must advance its durable history offset eventually."""
        c = self._make_consolidator(msg_count=_HISTORY_LAG_THRESHOLD)

        async def run():
            with patch.object(
                c,
                "_consolidate",
                new_callable=AsyncMock,
                return_value=ConsolidationOutcome("consolidated"),
            ) as consolidate:
                c.maybe_consolidate("k")
                await asyncio.gather(*c._tasks)
            consolidate.assert_awaited_once()
            assert consolidate.await_args.args == ("k",)
            assert consolidate.await_args.kwargs["include_history"] is True
            window = consolidate.await_args.kwargs["prefs_window"]
            assert window.start == 0 and window.generation == 7

        asyncio.run(run())
