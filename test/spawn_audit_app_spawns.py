"""The spawn audit's benign-spawn rows for the builtin apps under ``apps/builtins/``.

``test_spawn_audit.py`` checks the unrouted spawns in ``src/kiro_crew`` against
``BENIGN_SPAWNS``, the union of this table and ``BENIGN_PACKAGE_SPAWNS`` in
``spawn_audit_helpers.py``. A row is keyed by ``<relpath>::<enclosing function>``, and a
comment above a row or a run of rows justifies them; the rule for adding one is the
comment above ``BENIGN_SPAWNS`` in ``test_spawn_audit.py``.
"""

from __future__ import annotations

BENIGN_APP_SPAWNS: frozenset[str] = frozenset(
    {
        # Test-only: `asyncio.run` of in-process test coroutines, not child processes;
        # the spawn census conservatively recognizes the name `run`.
        "apps/builtins/code_review_sage/tests/test_backend_routes.py::test_consolidation_worker_error_is_logged_but_not_returned_to_clients",
        "apps/builtins/code_review_sage/tests/test_backend_routes.py::test_settings_get_exposes_the_agent_and_the_roster",
        # TEST-ONLY: spawns `sys.executable -c <literal>` to prove the candidate
        # read-modify-write lock holds across PROCESSES, which is what review
        # workers actually are. A single-process test cannot observe the loss it
        # covers. Fixed argv, no shell=True, no model-derived input -- the only
        # variables are a tmpdir path and a loop index.
        "apps/builtins/code_review_sage/tests/test_learning.py::test_concurrent_processes_both_land",
        # Node executes test-owned probes against fixed fixture inputs and scripts.
        "apps/builtins/design_critique/tests/test_capture_site_resolver_rule.py::_rules",
        "apps/builtins/design_critique/tests/test_ssrf_guard_fail_closed.py::_run_node",
        # NOT subprocess spawns: the AST heuristic matches ``asyncio.run`` (attr
        # ``run`` on base ``asyncio``). These four TEST functions drive Code Review
        # Sage's ``_save_runs`` coroutine to completion without a running loop --
        # the registry write is a coroutine because it is blocking file IO that
        # must be offloaded off the event loop (see the offload rationale on
        # ``_write_runs``). No child process is created here and nothing is
        # agent-influenced: every run record in these tests is a literal dict.
        # Same classification as the other ``asyncio.run`` sites in this list.
        "apps/builtins/code_review_sage/tests/test_backend_routes.py"
        "::test_save_then_load_roundtrip",
        "apps/builtins/code_review_sage/tests/test_backend_routes.py"
        "::test_orphaned_running_becomes_interrupted_on_load",
        "apps/builtins/code_review_sage/tests/test_backend_routes.py" "::test_runs_file_is_0600",
        "apps/builtins/code_review_sage/tests/test_backend_routes.py"
        "::test_the_lockdown_never_runs_on_the_event_loop",
        # Same construct and classification: these two drive ``_save_runs`` to prove
        # the registry write does not target a predictable ``runs.json.tmp`` that a
        # prompt-injected worker could pre-plant a symlink at. The pre-planted path is
        # built by the test itself, so nothing here is agent-influenced either.
        "apps/builtins/code_review_sage/tests/test_backend_routes.py"
        "::test_a_planted_tmp_symlink_is_not_followed",
        "apps/builtins/code_review_sage/tests/test_backend_routes.py"
        "::test_the_predictable_tmp_name_is_never_used",
        # Same construct and classification: ``asyncio.run`` drives one of the app's
        # own route coroutines (``_run_review_bg`` against a stub driver, ``_record``
        # on a private copy of the routes module) to completion. No child process;
        # every run record is a literal dict built by the test.
        "apps/builtins/code_review_sage/tests/test_backend_routes_coverage.py::_drive",
        "apps/builtins/code_review_sage/tests/test_routes_parts_composition_contract.py"
        "::test_a_patched_function_on_a_copy_is_what_a_moved_caller_awaits",
        "apps/builtins/workflows/server.py::handle_run",
    }
)
