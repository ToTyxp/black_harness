"""Frozen context, read-set isolation and per-turn lease authority."""

from dataclasses import replace
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _context_pack, _git, _locators, _worker
from contracts.policies.model_policy import get_worker_context_policy
from contracts.ports.worktree_contract import BranchContract, WorkerEvents
from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, StopConfirmation, TurnResult
from contracts.primitives.batch_edits import BatchEdit, ContextRead
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import commit_paths, parsed_prompt
from vocab import BbxError


class ContextExam(LeaseKernelBase):
    def test_initial_context_failure_settles_only_the_submit_reservation(self):
        events = []

        def reserve(repo, key):
            events.append(("reserve", key))
            return "reserved"

        def finish(repo, result, started, key):
            events.append((result.reason, key))
            return "finished"

        self.engine = WorktreeOccEngine(self.unexpected_worker, worker_events=WorkerEvents(reserve, finish))
        original = dict(spec("one"), context_refs=["base.txt:1-99"])
        ticket, = self.submit("context", original).tickets
        result = self.job(ticket.lease_id)
        self.assertEqual(result["turn"]["preflight_event_id"], "finished")
        self.assertEqual(result["attempt_states"], {})
        self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")
        self.assertEqual(self.repo_state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)
        self.assertTrue(self.submit("context", original).replayed)
        self.assertEqual(events, [("reserve", ticket.attempt_id), ("INVALID_CONTEXT_RANGE", ticket.attempt_id)])

    def bind(self, request, turn):
        key = request.budget.attempt_id
        self.assertEqual(self.engine.worker_request_id(request), "context")
        row, = self.engine.open_leases(self.repo, "delivery")
        self.assertIsNone(row.turn_id)
        self.assertEqual(row.lease_id, request.lease_id)
        request.on_pool_binding(PoolBinding("pool", "thread", turn, request.lease_id, request.generation))
        request.confirm_start(key)
        return dict(pool_instance_id="pool", session_id="thread", turn_id=turn, started_attempt_ids=(key,))

    def test_initial_context_uses_only_frozen_tree_and_explicit_documents(self):
        (self.child / "AGENTS.md").write_text("style\n")
        (self.child / "src/code.py").write_text("def add(a, b):\n    return a + b\n")
        (self.child / "src/binary").write_bytes(b"\xff")
        (self.child / "src/link").symlink_to("code.py")
        commit_paths(self.child, "Sources", "AGENTS.md", "src")
        plan = self.root / "plan.md"
        plan.write_text("objective")
        calls = []

        def worker(request):
            calls.append(request)
            return self.edit_worker(request)

        self.engine = WorktreeOccEngine(worker)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery", plan=str(plan)))
        ticket, = self.submit("context", dict(spec("one"),
                                              context_refs=["src/*", "src/code.py:2-2"])).tickets
        (self.child / "src/code.py").write_text("drift")
        self.assertTrue(self.job(ticket.lease_id)["ok"])
        request, = calls
        self.assertEqual(request.sandbox, "readonly")
        cwd = Path(request.cwd)
        self.assertEqual(cwd, self.repo_state.workspace_root / ".worker-cwd")
        self.assertEqual(stat.S_IMODE(cwd.stat().st_mode), 0o700)
        self.assertFalse(any(cwd.iterdir()))
        payload = parsed_prompt(request)
        self.assertEqual(list(payload)[:7], ["instance_id", "base_sha", "branch_goal", "plan_role",
                                             "documents", "run_id", "slice_id"])
        self.assertEqual(payload["branch_goal"], "Delivery")
        self.assertEqual(payload["documents"]["plan"], "objective")
        self.assertIn("replace", request.instructions)
        self.assertIn("1-based inclusive start_line..end_line", request.instructions)
        agents, outline, protected, lines = payload["context"]
        self.assertEqual(protected["path"], "src/protected.txt")
        self.assertEqual(agents["text"], "1: style\n")
        self.assertEqual(outline["symbols"], [dict(name="add", start_line=1, end_line=2)])
        self.assertEqual(lines["text"], "2:     return a + b\n")
        self.assertEqual({item["kind"] for item in payload["omitted_non_text"]}, {"binary", "symlink"})
        commit_paths(self.child, "Drift", "src/code.py")
        self.assertEqual(self.wait(ticket.lease_id)["reason"], "API_PIN_DRIFT")

    def test_initial_charges_overlapping_outlines_and_omissions_once(self):
        (self.child / "src/a.py").write_text("def example():\n    return 1\n")
        (self.child / "src/b.bin").write_bytes(b"\0")
        (self.child / "src/z.py").write_text("def other():\n    return 2\n")
        commit_paths(self.child, "Mixed context", "src")
        base = _git.head(self.child)
        policy = replace(get_worker_context_policy(), max_inline_bytes=8)
        run = dict(child_wt=str(self.child))

        def pack(refs, limits):
            attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=refs))
            payload = _context_pack.initial(self.repo, self.repo_state, run, attempt, limits)
            return payload, attempt["dynamic_read_pins"]

        paths = ["src/z.py", "src/b.bin", "src/a.py"]
        expected, pins = pack(paths, policy)
        self.assertEqual([row["path"] for row in expected["context"]], ["src/z.py", "src/a.py"])
        self.assertTrue(all("symbols" in row for row in expected["context"]))
        self.assertEqual(expected["omitted_non_text"], [dict(path="src/b.bin", kind="binary", size=1)])
        self.assertEqual([pin["path"] for pin in pins], paths)
        records = expected["context"] + expected["omitted_non_text"]
        budget = sum(len(_context_pack.encode(row, policy.max_initial_bytes).encode()) for row in records)
        refs = ["src/z.py", "src/b.bin", "src/*.py", "src/*.bin", "src/a.py"]
        self.assertEqual(pack(refs, replace(policy, max_initial_bytes=budget)), (expected, pins))
        self.check_error("CONTEXT_ROUNDS_EXCEEDED", pack, refs, replace(policy, max_initial_bytes=budget - 1))

    def test_initial_distinguishes_outline_and_effective_line_ranges(self):
        (self.child / "src/code.py").write_text("first\nsecond\n")
        commit_paths(self.child, "Ranges", "src/code.py")
        refs = ["src/*.py", "src/code.py:2-2", "src/code.py", "src/code.py:1-2", "src/code.py:1-1"]
        attempt = dict(base_sha=_git.head(self.child), dynamic_read_pins=[], spec=dict(context_refs=refs))
        payload = _context_pack.initial(self.repo, self.repo_state, dict(child_wt=str(self.child)),
                                        attempt, get_worker_context_policy())
        outline, second, full, first = payload["context"]
        self.assertEqual(outline["symbols"], [])
        self.assertEqual(second["text"], "2: second\n")
        self.assertEqual(full["text"], "1: first\n2: second\n")
        self.assertEqual(first["text"], "1: first\n")
        self.assertEqual([pin["path"] for pin in attempt["dynamic_read_pins"]], ["src/code.py"])

    def test_outline_and_reads_share_python_source_lines(self):
        policy = get_worker_context_policy()
        source = "# header\fwith\u2028separators\r\ndef example():\r    return 1\n"
        (self.child / "src/code.py").write_bytes(source.encode())
        commit_paths(self.child, "Sources", "src/code.py")
        attempt = dict(base_sha=_git.head(self.child), dynamic_read_pins=[],
                       spec=dict(context_refs=["src/*.py", "src/code.py:2-3"]))
        initial = _context_pack.initial(self.repo, self.repo_state, dict(child_wt=str(self.child)), attempt, policy)
        outline, inline = initial["context"]
        self.assertEqual(outline["line_count"], 3)
        self.assertEqual(outline["symbols"], [dict(name="example", start_line=2, end_line=3)])
        self.assertEqual(inline["text"], "2: def example():\r3:     return 1\n")
        read = ContextRead("src/code.py", 2, 3)
        reply = _context_pack.supplement(self.repo, attempt, (read,), policy, 1, 0, {})
        self.assertEqual(json.loads(reply)["context"], [inline])

    def supplement(self, *reads):
        attempt = dict(base_sha=_git.head(self.child), dynamic_read_pins=[])
        reply = _context_pack.supplement(self.repo, attempt, reads, get_worker_context_policy(), 1, 0, {})
        return json.loads(reply)["context"], attempt["dynamic_read_pins"]

    def test_supplement_clamps_end_to_last_source_line(self):
        (self.child / "lines").write_bytes(b"first\r\nsecond")
        commit_paths(self.child, "Lines", "lines")
        blocks, pins = self.supplement(ContextRead("lines", 2, 99))
        self.assertEqual(blocks, [dict(path="lines", size=13, line_count=2, start_line=2, end_line=2,
                                       text="2: second")])
        self.assertEqual([pin["path"] for pin in pins], ["lines"])

    def test_supplement_pins_empty_file_at_first_line(self):
        (self.child / "empty").write_bytes(b"")
        commit_paths(self.child, "Empty", "empty")
        blocks, pins = self.supplement(ContextRead("empty", 1, 99))
        self.assertEqual(blocks, [dict(path="empty", size=0, line_count=0, text="")])
        oid = _git.output(self.child, "rev-parse", "HEAD:empty").decode().strip()
        self.assertEqual(pins, [dict(path="empty", blob_oid=oid)])

    def test_supplement_rejects_start_past_end(self):
        (self.child / "empty").write_bytes(b"")
        commit_paths(self.child, "Empty", "empty")
        for path in ("empty", "base.txt"):
            with self.subTest(path=path):
                self.check_error("INVALID_CONTEXT_RANGE", self.supplement, ContextRead(path, 2, 99))

    def test_supplement_reports_missing_without_pinning_or_stopping(self):
        blocks, pins = self.supplement(ContextRead("missing", 1, 99), ContextRead("base.txt", 1, 1))
        self.assertEqual(blocks[0], dict(path="missing", missing=True))
        self.assertEqual(blocks[1]["text"], "1: base\n")
        self.assertEqual([pin["path"] for pin in pins], ["base.txt"])

    def test_supplement_rejects_existing_non_text(self):
        (self.child / "binary").write_bytes(b"\0")
        (self.child / "link").symlink_to("base.txt")
        commit_paths(self.child, "Non-text", "binary", "link")
        for path in ("binary", "link"):
            with self.subTest(path=path):
                self.check_error("CONTEXT_NOT_TEXT", self.supplement, ContextRead(path, 1, 99))

    def test_missing_exact_refs_are_diagnostic_only_on_the_frozen_base(self):
        prompts = []

        def worker(request):
            prompts.append(parsed_prompt(request))
            return self.edit_worker(request)

        self.engine = WorktreeOccEngine(worker)
        refs = ["future", "missing/*", "base.txt", "future", "other"]
        ticket, = self.submit("context", dict(spec("one"), context_refs=refs)).tickets
        (self.child / "future").write_text("new")
        commit_paths(self.child, "After freeze", "future")
        row = self.job(ticket.lease_id)
        self.assertTrue(row["ok"], row)
        self.assertEqual(prompts[0]["missing_context_refs"], ["future", "other"])
        self.assertEqual(row["missing_context_refs"], prompts[0]["missing_context_refs"])
        self.assertEqual([pin["path"] for pin in row["dynamic_read_pins"]], ["base.txt"])
        receipt = self.wait(ticket.lease_id)
        self.assertEqual(receipt["state"], "ABSORBED")
        self.assertEqual(receipt["missing_context_refs"], row["missing_context_refs"])
        ranged, = self.submit("range", dict(spec("two"), context_refs=["other:1-1"])).tickets
        self.assertEqual(self.job(ranged.lease_id)["reason"], "CONTEXT_NOT_FOUND")
        self.assertEqual(len(prompts), 1)

    def test_exact_context_reads_use_batched_literal_paths(self):
        policy = get_worker_context_policy()
        page = "app/[id]/page.tsx"
        (self.child / page).parent.mkdir(parents=True)
        (self.child / page).write_text("first\nsecond\n")
        commit_paths(self.child, "Page", page)
        base = _git.head(self.child)
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(
            context_refs=["base.txt:1-1", f"{page}:2-2"], plan=str(self.child / "src/protected.txt")))
        with patch.object(_git, "output", wraps=_git.output) as output:
            initial = _context_pack.initial(self.repo, self.repo_state, dict(child_wt=str(self.child)), attempt, policy)
            _context_pack.supplement(self.repo, attempt, (ContextRead("base.txt", 1, 1),), policy, 1, 0, {})
        self.assertEqual(initial["documents"]["plan"], "contract\n")
        self.assertEqual(initial["context"][1]["text"], "2: second\n")
        self.assertIn(page, {pin["path"] for pin in attempt["dynamic_read_pins"]})
        first, second = [call.args for call in output.call_args_list if "ls-tree" in call.args]
        self.assertIn("--literal-pathspecs", first)
        self.assertIn("--literal-pathspecs", second)
        self.assertEqual(set(first[first.index("--") + 1:]),
                         {"base.txt", page, "src/protected.txt", "AGENTS.md", "CLAUDE.md"})
        self.assertEqual(second[second.index("--") + 1:], ("base.txt",))

        attempt["spec"]["context_refs"].insert(0, "src/*")
        with patch.object(_git, "output", wraps=_git.output) as output:
            mixed = _context_pack.initial(self.repo, self.repo_state, dict(child_wt=str(self.child)), attempt, policy)
        literal, recursive = [call.args for call in output.call_args_list if "ls-tree" in call.args]
        self.assertIn("--literal-pathspecs", literal)
        self.assertIn(page, literal[literal.index("--") + 1:])
        self.assertIn("-rlz", recursive)
        self.assertEqual(mixed["context"][-1], initial["context"][-1])

    def test_same_session_read_pins_are_rechecked_after_join_verification(self):
        calls = []

        def worker(request):
            calls.append(request)
            binding = self.bind(request, str(len(calls)))
            self.assertEqual(locator.exists(), bool(request.session_id))
            if len(calls) == 1:
                return TurnResult(True, 0, worker_state="need_context", reads=(ContextRead("base.txt", 1, 1),),
                                  **binding)
            return TurnResult(True, 0, worker_state="completed", edits=(BatchEdit("create", "src/one.txt", new="x"),),
                              **binding)

        self.engine = WorktreeOccEngine(worker)
        original = spec("one", pins=["src/protected.txt"])
        ticket, = self.submit("context", original).tickets
        locator = self.engine._config_dir / "context-leases" / (ticket.lease_id + ".json")
        result = self.job(ticket.lease_id)
        self.assertTrue(result["ok"], result)
        self.assertFalse(locator.exists())
        self.engine.settle_context_leases(self.unexpected_worker)
        self.assertEqual([r.budget.attempt_id for r in calls], [ticket.attempt_id, ticket.attempt_id + ":ctx1"])
        self.assertEqual(calls[1].session_id, "thread")
        for key in ("instance_id", "run_id", "slice_id", "round_id", "base_sha", "intent"):
            self.assertEqual(parsed_prompt(calls[1])[key], parsed_prompt(calls[0])[key])
        self.assertEqual(parsed_prompt(calls[1])["context"][0]["text"], "1: base\n")
        item = self.repo_state.run(ticket.run_id)["slices"]["one"]
        self.assertEqual(item["attempts_used"], 1)
        self.assertEqual(item["lease"]["turn_id"], "2")
        self.assertEqual([p["path"] for p in item["lease"]["read_pins"]], ["src/protected.txt"])
        self.assertEqual([p["path"] for p in result["dynamic_read_pins"]], ["base.txt"])
        self.assertEqual(self.submit("context", original).tickets, (ticket,))

        def drift(*args):
            (self.child / "base.txt").write_text("drift\n")
            commit_paths(self.child, "Change pinned dependency", "base.txt")
            return 0

        with self.verifier(side_effect=drift):
            receipt = self.wait(ticket.lease_id)
        self.assertEqual((receipt["state"], receipt["reason"]), ("ESCALATED", "API_PIN_DRIFT"))
        settled = self.repo_state.run(ticket.run_id)["slices"]["one"]["lease"]
        self.assertEqual(settled["lease_id"], ticket.lease_id)
        self.assertEqual((settled["state"], settled["detail"]), ("ESCALATED", "API_PIN_DRIFT"))
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        self.assertFalse((self.child / "src/one.txt").exists())

    def test_blocked_reuse_preserves_supplement_through_continuation(self):
        calls = []

        def worker(request):
            calls.append(request)
            if len(calls) == 1:
                return self.edit_worker(request)
            if len(calls) == 4:
                self.assertEqual(request.session_id, "thread")
                return self.edit_worker(request)
            key = request.budget.attempt_id
            request.on_pool_binding(PoolBinding("pool", "thread", key, request.lease_id, request.generation))
            request.confirm_start(key)
            if len(calls) == 2:
                return TurnResult(True, 0, worker_state="need_context", session_id="thread",
                                  reads=(ContextRead("src/protected.txt", 1, 1),))
            return TurnResult(True, 0, worker_state="blocked", session_id="thread")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "one")
        first = engine.run_slice(self.repo, "batch", "one")
        blocked = engine.run_slice(self.repo, "batch", "one")
        self.assertEqual(first["pinned_oid"], blocked["pinned_oid"])
        self.assertEqual([p["path"] for p in first["dynamic_read_pins"]], ["base.txt"])
        final = engine.run_slice(self.repo, "batch", "one", continue_turn=True, auto_stage=True)
        self.assertTrue(final["staged"], final)
        self.assertEqual([p["path"] for p in final["dynamic_read_pins"]], ["base.txt", "src/protected.txt"])
        (self.child / "src/protected.txt").write_text("drift")
        commit_paths(self.child, "Change dependency", "src/protected.txt")
        self.check_error("API_PIN_DRIFT", engine.land_batch, self.repo, "batch")
        self.assertFalse((self.child / "src/one.txt").exists())

    def test_mixed_rebase_inherits_supplement_pins_except_resolved_path(self):
        def worker(request):
            if not request.session_id:
                return TurnResult(True, 0, worker_state="need_context", **self.bind(request, "parent"),
                                  reads=(ContextRead("src/protected.txt", 1, 1), ContextRead("base.txt", 1, 1)))
            if "rebase_conflicts" in parsed_prompt(request):
                return TurnResult(True, 0, worker_state="completed",
                                  edits=(BatchEdit("edit", "base.txt", "target", "resolved"),))
            return TurnResult(True, 0, worker_state="completed", **self.bind(request, "child"),
                              edits=(BatchEdit("create", "src/keep", new="keep"),
                                     BatchEdit("edit", "base.txt", "base", "candidate")))

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("context", dict(spec("one"), scope=dict(allowed=["src/keep", "base.txt"]))).tickets
        self.assertTrue(self.job(ticket.lease_id)["ok"])
        (self.child / "base.txt").write_text("target")
        commit_paths(self.child, "Conflict", "base.txt")
        self.assertEqual(self.wait(ticket.lease_id)["reason"], "API_PIN_DRIFT")
        result = self.engine.run_slice(self.repo, ticket.run_id, "one", rebase_target=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(set(result["touched_paths"]), {"base.txt", "src/keep"})
        self.assertEqual([pin["path"] for pin in result["dynamic_read_pins"]], ["src/protected.txt", "base.txt"])
        (self.child / "src/protected.txt").write_text("changed")
        commit_paths(self.child, "API drift", "src/protected.txt")
        self.check_error("API_PIN_DRIFT", self.engine.land_batch, self.repo, ticket.run_id)
        self.assertFalse((self.child / "src/keep").exists())

    def test_rebase_without_a_candidate_preserves_resumed_session_reads(self):
        def worker(request):
            if request.session_id:
                self.assertEqual(request.session_id, "session")
                return self.edit_worker(request)
            return TurnResult(True, 0, worker_state="blocked", session_id="session")

        self.engine = WorktreeOccEngine(worker)
        self.init(self.engine, "one")
        first = self.engine.run_slice(self.repo, "batch", "one")
        self.engine.update_spec(self.repo, "batch", "one", patch={"context_refs": []})
        (self.child / "base.txt").write_text("changed")
        commit_paths(self.child, "Change dependency", "base.txt")
        second = self.engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)
        self.assertTrue(second["staged"], second)
        self.assertEqual(second["dynamic_read_pins"], first["dynamic_read_pins"])
        self.check_error("API_PIN_DRIFT", self.engine.land_batch, self.repo, "batch")
        self.engine.recast_slice(self.repo, "batch", "one")
        self.engine.settle_context_leases(self.unexpected_worker)
        self.assertFalse((self.child / "src/one.txt").exists())

    def interrupt_continuation(self, turns=("first", "second")):
        pending = iter(turns)

        def worker(request):
            turn = next(pending)
            binding = self.bind(request, turn)
            if turn == turns[-1]:
                raise KeyboardInterrupt
            return TurnResult(True, 0, worker_state="need_context", reads=(ContextRead("base.txt", 1, 1),), **binding)

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("context", spec("one")).tickets
        with self.assertRaises(KeyboardInterrupt):
            self.job(ticket.lease_id)
        return ticket, self.engine._config_dir / "context-leases" / (ticket.lease_id + ".json")

    def test_rollback_after_locator_write_requires_only_the_durable_parent_stop(self):
        track = _locators.track

        def interrupt(*args):
            track(*args)
            raise KeyboardInterrupt

        with patch.object(_locators, "track", interrupt):
            ticket, locator = self.interrupt_continuation()
        item = self.repo_state.run(ticket.run_id)["slices"]["one"]
        attempt, = item["rounds"]
        self.assertNotIn("context_rounds", attempt)
        self.assertEqual(attempt["attempt_states"], {ticket.attempt_id: "started"})
        self.check_error("CONTEXT_LEASE_PENDING", self.engine.settle_context_leases,
                         lambda _: StopConfirmation(True, "stopped", "pool", "thread", "other"))
        self.assertTrue(locator.exists())
        keys = []

        def confirm(binding):
            keys.append(binding["attempt_id"])
            return StopConfirmation(True, "stopped", "pool", "thread", "first")

        self.engine.settle_context_leases(confirm)
        self.assertEqual(keys, [ticket.attempt_id])
        self.assertFalse(locator.exists())
        settled = self.repo_state.run(ticket.run_id)["slices"]["one"]
        self.assertEqual(settled["lease"]["state"], "ABORTED")
        self.assertEqual(settled["attempts_used"], 1)

    def test_abort_requires_stopped_evidence_for_each_context_turn(self):
        ticket, locator = self.interrupt_continuation()
        keys = []

        def confirm(binding):
            keys.append(binding["attempt_id"])
            return StopConfirmation(True, "stopped", "pool", "thread", binding["turn_id"])

        self.assertTrue(locator.exists())
        self.assertFalse(self.abort(ticket.lease_id, lambda row: confirm(dict(row, turn_id="second")))["ok"])
        self.assertTrue(locator.exists())
        keys.clear()
        self.assertTrue(self.abort(ticket.lease_id, confirm)["ok"])
        self.assertFalse(locator.exists())
        self.assertEqual(keys, [ticket.attempt_id + ":ctx1", ticket.attempt_id])

    def test_abort_after_two_reads_requires_the_intermediate_turn_proof(self):
        ticket, locator = self.interrupt_continuation(("first", "second", "third"))
        parent = ticket.attempt_id
        first, second = parent + ":ctx1", parent + ":ctx2"
        item = self.repo_state.run(ticket.run_id)["slices"]["one"]
        attempt, = item["rounds"]
        self.assertEqual(attempt["attempt_states"], {parent: "started"})
        self.assertEqual(attempt["context_attempt_states"], {first: "started", second: "started"})
        self.assertEqual(attempt["prior_turn_ids"], {parent: "first", first: "second"})
        self.assertEqual(item["lease"]["turn_id"], "third")
        proofs = {second: "third", parent: "first", first: "first"}
        seen = {}

        def confirm(binding):
            key = binding["attempt_id"]
            seen[key] = binding["turn_id"]
            return StopConfirmation(True, "stopped", "pool", "thread", proofs[key])

        state = self.repo_state
        snapshot = state.run(ticket.run_id)
        with patch.dict(snapshot["slices"]["one"]["rounds"][0], context_rounds=1):
            state.save_run(snapshot)
            self.check_error("CONTEXT_LEASE_PENDING", self.engine.settle_context_leases, confirm)
            self.check_error("LEASE_MISMATCH", self.abort, ticket.lease_id, confirm)
            self.assertFalse(seen)
        state.save_run(snapshot)
        self.assertEqual(self.abort(ticket.lease_id, confirm)["state"], "UNKNOWN")
        self.assertTrue(locator.exists())
        proofs[first] = "second"
        seen.clear()
        self.engine.settle_context_leases(confirm)
        self.assertEqual(seen, proofs)
        self.assertFalse(locator.exists())
        settled = self.repo_state.run(ticket.run_id)["slices"]["one"]
        self.assertEqual((settled["lease"]["state"], settled["attempts_used"]), ("ABORTED", 1))

    def test_moved_workspace_rebinds_only_a_proven_inflight_continuation(self):
        parent = self.root / "project"
        self.repo = shutil.copytree(self.template, parent / "repo")
        _, path = self.interrupt_continuation()
        locator = json.loads(path.read_bytes())
        self.repo = parent.rename(self.root / "moved") / "repo"
        path.write_text(json.dumps(dict(locator, generation=locator["generation"] + 1)))
        args = self.repo, "delivery", BranchContract(goal="Delivery")
        self.check_error("LEASE_MISMATCH", self.engine.branch_configure, *args)
        path.write_text(json.dumps(locator))
        self.engine.branch_configure(*args)
        self.assertEqual(json.loads(path.read_bytes()), dict(locator, repo=str(self.repo)))
        self.check_error("CONTEXT_LEASE_PENDING", self.engine.settle_context_leases, lambda _: None)
        self.assertTrue(path.exists())
        self.engine.settle_context_leases(
            lambda row: StopConfirmation(True, "stopped", "pool", "thread", row["turn_id"]))
        self.assertFalse(path.exists())

    def test_budgets_escalate_without_an_extra_authorization(self):
        def worker(request):
            binding = self.bind(request, request.budget.attempt_id)
            return TurnResult(True, 0, worker_state="need_context", reads=(ContextRead("base.txt", 1, 1),), **binding)

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("context", spec("one")).tickets
        with patch.object(_worker, "get_worker_context_policy",
                          return_value=replace(get_worker_context_policy(), max_context_rounds=1)):
            row = self.job(ticket.lease_id)
        self.assertEqual(row["reason"], "CONTEXT_ROUNDS_EXCEEDED")
        self.assertEqual(row["attempt_states"], {ticket.attempt_id: "started"})
        self.assertEqual(row["context_attempt_states"], {ticket.attempt_id + ":ctx1": "started"})
        self.assertFalse(list((self.engine._config_dir / "context-leases").glob("*.json")))
        self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")

    def test_missing_live_binding_cannot_authorize_a_context_round(self):
        def worker(request):
            return TurnResult(True, 0, worker_state="need_context", session_id="unbound",
                              reads=(ContextRead("base.txt", 1, 1),))

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("context", spec("one")).tickets
        result = self.job(ticket.lease_id)
        self.assertTrue(result["turn"]["start_unknown"])
        self.assertEqual(self.wait(ticket.lease_id)["state"], "UNKNOWN")
        self.assertEqual(list(result["attempt_states"]), [ticket.attempt_id])

    def test_read_count_and_byte_limits_precede_dispatch(self):
        policy = get_worker_context_policy()
        attempt = {"base_sha": self.base, "dynamic_read_pins": []}
        reads = (ContextRead("base.txt", 1, 1),)
        for batch, limits, total in (
            (reads * (policy.max_reads_per_round + 1), policy, 0),
            (reads, replace(policy, max_read_bytes_per_round=1), 0),
            (reads, policy, policy.max_total_read_bytes - 1),
        ):
            self.check_error("CONTEXT_ROUNDS_EXCEEDED", _context_pack.supplement,
                             self.repo, attempt, batch, limits, 1, total, {})

    def test_unstarted_child_does_not_refund_the_parent_turn(self):
        def worker(request):
            if request.session_id:
                raise KeyboardInterrupt
            return TurnResult(True, 0, worker_state="need_context", reads=(ContextRead("base.txt", 1, 1),),
                              **self.bind(request, "parent"))

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("context", spec("one")).tickets
        with self.assertRaises(KeyboardInterrupt):
            self.job(ticket.lease_id)
        child = AttemptIdentity(ticket.request_id, ticket.attempt_id + ":ctx1", ticket.lease_id, ticket.generation)
        unstarted = StopConfirmation(True, "not_started", "pool", unstarted=child)
        self.assertFalse(self.abort(ticket.lease_id, lambda _: unstarted)["ok"])

        def confirm(binding):
            if binding["attempt_id"] == child.attempt_id:
                self.assertIsNone(binding["turn_id"])
                return unstarted
            return StopConfirmation(True, "stopped", "pool", "thread", "parent")

        self.assertTrue(self.abort(ticket.lease_id, confirm)["ok"])
        item = self.repo_state.run(ticket.run_id)["slices"]["one"]
        self.assertEqual(item["attempts_used"], 1)
        self.assertEqual(item["rounds"][0]["attempt_states"], {ticket.attempt_id: "started"})
        self.assertEqual(item["rounds"][0]["context_attempt_states"], {child.attempt_id: "unused"})

    def test_batch_blob_reads_share_one_process_and_preserve_mixed_entries(self):
        (self.child / "src/empty.py").write_bytes(b"")
        (self.child / "src/one.py").write_text("alpha\nbeta\n")
        (self.child / "src/two.py").write_text("gamma\ndelta\n")
        (self.child / "src/raw.bin").write_bytes(b"\x00\xff")
        (self.child / "src/link.py").symlink_to("one.py")
        (self.child / "plan.md").write_text("repo plan\n")
        commit_paths(self.child, "Batch context", "src", "plan.md")
        base = _git.head(self.child)
        policy = get_worker_context_policy()
        run = dict(child_wt=str(self.child))

        # Single regular file skips cat-file --batch.
        single = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/one.py"]))
        with patch.object(_git, "blob_batch", wraps=_git.blob_batch) as batch_spy:
            _context_pack.initial(self.repo, self.repo_state, run, single, policy)
        batch_spy.assert_not_called()

        # Multiple regular blobs share one cat-file --batch across context_refs and repo-relative documents.
        refs = ["src/empty.py", "src/one.py:2-2", "src/two.py", "src/raw.bin", "src/link.py", "src/missing.py"]
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(
            context_refs=refs, plan=str(self.child / "plan.md")))
        with (patch.object(_git, "blob_batch", wraps=_git.blob_batch) as batch_spy,
              patch.object(_git, "output", wraps=_git.output) as output_spy):
            payload = _context_pack.initial(self.repo, self.repo_state, run, attempt, policy)
        batch_spy.assert_called_once()
        self.assertFalse([c for c in output_spy.call_args_list if "cat-file" in c.args])
        self.assertEqual([row["path"] for row in payload["context"]], ["src/empty.py", "src/one.py", "src/two.py"])
        self.assertEqual(payload["context"][0]["text"], "")
        self.assertEqual(payload["context"][1]["text"], "2: beta\n")
        self.assertEqual(payload["omitted_non_text"], [
            dict(path="src/raw.bin", kind="binary", size=2),
            dict(path="src/link.py", kind="symlink", size=len("one.py")),
        ])
        self.assertEqual(payload["missing_context_refs"], ["src/missing.py"])
        self.assertEqual(payload["documents"]["plan"], "repo plan\n")
        self.assertEqual(
            [pin["path"] for pin in attempt["dynamic_read_pins"]],
            ["src/empty.py", "src/one.py", "src/two.py", "src/raw.bin", "src/link.py", "plan.md"],
        )

        # Multi-file supplement also shares one batch process.
        sup_attempt = dict(base_sha=base, dynamic_read_pins=[])
        reads = (ContextRead("src/one.py", 1, 1), ContextRead("src/two.py", 2, 2))
        with patch.object(_git, "blob_batch", wraps=_git.blob_batch) as sup_spy:
            reply = json.loads(_context_pack.supplement(self.repo, sup_attempt, reads, policy, 1, 0, {}))
        sup_spy.assert_called_once()
        self.assertEqual([b["text"] for b in reply["context"]], ["1: alpha\n", "2: delta\n"])
        self.assertEqual([p["path"] for p in sup_attempt["dynamic_read_pins"]], ["src/one.py", "src/two.py"])

    def _spawn_stub_batch(self, script, *, extra_env=None):
        spawned = []
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            if "cat-file" in cmd and "--batch" in cmd:
                proc = real_popen([sys.executable, "-B", "-c", script], **kwargs)
                spawned.append(proc)
                return proc
            return real_popen(cmd, **kwargs)

        return fake_popen, spawned

    def test_batch_blob_late_nonzero_exit_publishes_zero_pins_and_preserves_git_error(self):
        (self.child / "src/a.py").write_text("aaa\n")
        (self.child / "src/b.py").write_text("bbb\n")
        commit_paths(self.child, "Two blobs", "src/a.py", "src/b.py")
        base = _git.head(self.child)
        oid_a = _git.line(self.child, "rev-parse", "HEAD:src/a.py")
        oid_b = _git.line(self.child, "rev-parse", "HEAD:src/b.py")
        # Deliver both valid payloads cleanly, then exit 23 with stderr diagnostic on EOF.
        stub = (
            "import sys\n"
            f"blobs = {{{oid_a!r}: b'aaa\\n', {oid_b!r}: b'bbb\\n'}}\n"
            "for raw in sys.stdin.buffer:\n"
            "    oid = raw.strip().decode()\n"
            "    data = blobs[oid]\n"
            "    sys.stdout.buffer.write(f'{oid} blob {len(data)}\\n'.encode() + data + b'\\n')\n"
            "    sys.stdout.buffer.flush()\n"
            "sys.stderr.write('fixture: late batch failure\\n')\n"
            "sys.exit(23)\n"
        )
        fake_popen, spawned = self._spawn_stub_batch(stub)
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
        with patch.object(subprocess, "Popen", side_effect=fake_popen):
            with self.assertRaises(BbxError) as failure:
                _context_pack.initial(self.repo, self.repo_state, dict(child_wt=str(self.child)),
                                      attempt, get_worker_context_policy())
        self.assertEqual(failure.exception.phase, "git")
        self.assertEqual(failure.exception.code, "GIT_FAILED")
        self.assertEqual(failure.exception.exit_code, 23)
        self.assertIn("fixture: late batch failure", str(failure.exception))
        self.assertEqual(attempt["dynamic_read_pins"], [])
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].poll(), 23)
        self.assertTrue(spawned[0].stdin.closed and spawned[0].stdout.closed)

    def test_batch_blob_startup_protocol_and_interrupt_errors_reap_and_publish_no_pins(self):
        (self.child / "src/a.py").write_text("aaa\n")
        (self.child / "src/b.py").write_text("bbb\n")
        commit_paths(self.child, "Two blobs", "src/a.py", "src/b.py")
        base = _git.head(self.child)
        oid_a = _git.line(self.child, "rev-parse", "HEAD:src/a.py")
        policy = get_worker_context_policy()
        run = dict(child_wt=str(self.child))

        # Startup OSError on cat-file --batch (after ls-tree succeeds) preserves git/GIT_FAILED.
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
        real_popen = subprocess.Popen
        intercepted = []

        def fail_batch_spawn(cmd, **kwargs):
            if "cat-file" in cmd and "--batch" in cmd:
                intercepted.append(True)
                raise OSError("spawn failed")
            return real_popen(cmd, **kwargs)

        with patch.object(subprocess, "Popen", side_effect=fail_batch_spawn):
            with self.assertRaises(BbxError) as err:
                _context_pack.initial(self.repo, self.repo_state, run, attempt, policy)
        self.assertEqual(intercepted, [True])
        self.assertEqual((err.exception.phase, err.exception.code), ("git", "GIT_FAILED"))
        self.assertEqual(attempt["dynamic_read_pins"], [])

        # Protocol corruptions: bad header, short payload, missing trailing newline.
        cases = (
            ("bad_header", "import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'bogus\\n')\n"),
            ("short_data", f"import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'{oid_a} blob 4\\naa')\n"),
            ("no_newline", f"import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'{oid_a} blob 4\\naaa\\nX')\n"),
        )
        for label, stub in cases:
            with self.subTest(case=label):
                fake_popen, spawned = self._spawn_stub_batch(stub)
                att = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
                with patch.object(subprocess, "Popen", side_effect=fake_popen):
                    with self.assertRaises(BbxError) as err:
                        _context_pack.initial(self.repo, self.repo_state, run, att, policy)
                self.assertEqual((err.exception.phase, err.exception.code), ("git", "GIT_FAILED"))
                self.assertEqual(att["dynamic_read_pins"], [])
                self.assertIsNotNone(spawned[0].poll())
                self.assertTrue(spawned[0].stdin.closed and spawned[0].stdout.closed)

        # KeyboardInterrupt mid-batch propagates, reaps child, closes pipes, publishes zero pins.
        att = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
        spawned_real = []
        real_popen = subprocess.Popen

        def track_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned_real.append(proc)
            return proc

        def interrupt_first(*args, **kwargs):
            raise KeyboardInterrupt

        with (patch.object(subprocess, "Popen", side_effect=track_popen),
              patch.object(_context_pack, "_block", side_effect=interrupt_first)):
            with self.assertRaises(KeyboardInterrupt):
                _context_pack.initial(self.repo, self.repo_state, run, att, policy)
        self.assertEqual(att["dynamic_read_pins"], [])
        self.assertTrue(spawned_real)
        self.assertIsNotNone(spawned_real[-1].poll())
        self.assertTrue(spawned_real[-1].stdin.closed and spawned_real[-1].stdout.closed)

    def test_initial_prompt_budget_overflow_commits_no_new_read_pins(self):
        (self.child / "src/a.py").write_text("a" * 300 + "\n")
        (self.child / "src/b.py").write_text("b" * 300 + "\n")
        commit_paths(self.child, "Budget overflow blobs", "src/a.py", "src/b.py")
        plan = self.root / "plan.md"
        plan.write_text("p" * 800)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery", plan=str(plan)))
        ticket, = self.submit("overflow", dict(spec("one"), context_refs=["src/a.py", "src/b.py"])).tickets
        # Each context item and plan fits individually under 1300 bytes, while the full encoded prompt overflows.
        tight = replace(get_worker_context_policy(), max_initial_bytes=1300)
        with patch.object(_worker, "get_worker_context_policy", return_value=tight):
            result = self.job(ticket.lease_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "CONTEXT_ROUNDS_EXCEEDED")
        self.assertEqual(result["dynamic_read_pins"], [])
        persisted = self.repo_state.run(ticket.run_id)["slices"]["one"]["rounds"][0]
        self.assertEqual(persisted["dynamic_read_pins"], [])
