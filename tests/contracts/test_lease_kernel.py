"""Lease admission, detached host handoff and compare-and-swap publication."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from boxes.worktree_occ import (
    WorktreeOccEngine, _context_pack, _budget, _candidate_tree, _gc, _landing, _git, _lease_state, _state, _verify,
)
from boxes.worktree_occ._state import State, file_lock
from contracts.ports.runner_contract import (
    AttemptIdentity, PoolBinding, StopConfirmation, TurnResult, runner_authority_for,
)
from contracts.ports.worktree_contract import POLICY_LOCK_FILE, BranchContract, SliceScope, SliceSpec, WorkerEvents
from contracts.primitives.batch_edits import BatchEdit
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, command, commit_paths, complete
from vocab import BbxError


class LeaseAdmissionExam(LeaseKernelBase):
    def test_nested_spec_digest_omits_only_default_edits(self):
        value = SliceSpec("Write", DEFAULT_VERIFY_CMD, SliceScope(("one",)))
        raw = asdict(value)
        del raw["edits"]
        original = self.submit("same", dict(slice_id="one", spec=value))
        replay = self.submit("same", dict(slice_id="one", spec=raw))
        self.assertEqual(replay, replace(original, replayed=True))
        empty = dict(slice_id="one", spec=dict(raw, edits=[]))
        self.check_error("REQUEST_CONFLICT", self.submit, "same", empty)
        self.check_error("BAD_SLICE_SPEC", self.submit, "empty", empty)
        inline = replace(value, edits=(BatchEdit("create", "one", new="new"),))
        self.check_error("REQUEST_CONFLICT", self.submit, "same", dict(slice_id="one", spec=inline))

    def test_typed_inline_spec_replays_five_field_ticket_and_binds_edit_content(self):
        five_fields = dict(op="create", path="one", old=None, new="inline", from_path=None)
        edit = BatchEdit(**five_fields)
        value = SliceSpec("Write", DEFAULT_VERIFY_CMD, SliceScope(("one",)), edits=(edit,))
        original_spec = dict(asdict(value), edits=[five_fields])
        original = self.submit("inline", dict(slice_id="one", spec=original_spec))
        replay = self.submit("inline", dict(slice_id="one", spec=value))
        self.assertEqual(replay, replace(original, replayed=True))

        changed = replace(value, edits=(replace(edit, new="changed"),))
        self.check_error("REQUEST_CONFLICT", self.submit, "inline", dict(slice_id="one", spec=changed))
        explicit_nulls = dict(original_spec, edits=[asdict(edit)])
        self.check_error("REQUEST_CONFLICT", self.submit, "inline", dict(slice_id="one", spec=explicit_nulls))

    def test_typed_inline_spec_binds_both_line_numbers(self):
        edit = BatchEdit("edit", "base.txt", new="changed", start_line=1, end_line=2)
        value = SliceSpec("Write", DEFAULT_VERIFY_CMD, SliceScope(("base.txt",)), edits=(edit,))
        original = self.submit("range", dict(slice_id="one", spec=value))
        raw = dict(asdict(value), edits=[asdict(edit)])
        replay = self.submit("range", dict(slice_id="one", spec=raw))
        self.assertEqual(replay, replace(original, replayed=True))
        for changed in (replace(edit, start_line=2), replace(edit, end_line=1)):
            with self.subTest(edit=changed):
                updated = replace(value, edits=(changed,))
                self.check_error("REQUEST_CONFLICT", self.submit, "range", dict(slice_id="one", spec=updated))

    def test_stripped_edits_are_detected_from_manifest_or_round_history(self):
        edits = [dict(op="create", path="one", new="inline")]
        worker = Mock()
        engine = WorktreeOccEngine(worker)
        for name in ("manifest", "history"):
            args = self.repo, name, "one"
            value = dict(slice_id="one", intent="Write", verify_cmd=DEFAULT_VERIFY_CMD, scope=dict(allowed=["one"]))
            if name == "manifest":
                value["edits"] = edits
            engine.batch_init(self.repo, run_id=name, branch="delivery", slices=[value])
            if name == "history":
                engine.update_spec(*args, patch={"edits": edits})
                self.assertTrue(engine.run_slice(*args)["ok"])
            run = self.repo_state.run(name)
            del run["slices"]["one"]["spec"]["edits"]
            self.repo_state.save_run(run)
            updated = engine.update_spec(*args, patch={"verify_cmd": "true"})
            self.assertEqual(updated["missing"], ["edits"])
            self.check_error("SPEC_INCOMPLETE", engine.run_slice, *args)
            engine.update_spec(*args, patch={"edits": edits})
            self.assertTrue(engine.run_slice(*args)["ok"])
        worker.assert_not_called()

    def test_large_delegations_keep_independent_scope_limits(self):
        paths = []
        for deputy in ("a", "b"):
            allowed = [f"{deputy}/{i}" for i in range(600)]
            self.engine.open_delegation(self.repo, branch="delivery", deputy_id=deputy, allow=allowed,
                                        goal="Deliver", gate=DEFAULT_VERIFY_CMD)
            paths.append(tuple(allowed))
        binding = self.engine.resolve_child_worktree(self.repo, "delivery")
        self.assertCountEqual(binding.active_delegation_scopes, paths)
        self.submit("free", spec("free"))
        self.check_error("SCOPE_CONFLICT", self.submit, "busy", spec("busy", "b/599"))

    def test_scope_limits_apply_per_lease_in_either_batch_order(self):
        for order in (("a", "b", "c"), ("c", "b", "a")):
            with self.subTest(order=order):
                slices = []
                for sid in order:
                    item = spec(sid)
                    item["scope"]["allowed"] = [f"{sid}/{i}" for i in range(1 if sid == "c" else 600)]
                    slices.append(item)
                result = self.submit("".join(order), *slices)
                self.assertEqual(tuple(ticket.slice_id for ticket in result.tickets), order)
                self.check_error("SCOPE_CONFLICT", self.submit, "busy", spec("busy", "b/599"))
                extra = self.submit("extra-" + order[0], spec("extra", "other"))
                for ticket in (*result.tickets, *extra.tickets):
                    self.abort(ticket.lease_id)
        invalid = spec("large")
        invalid["scope"]["allowed"] = [f"src/{i}" for i in range(1025)]
        self.check_error("BAD_SLICE_SPEC", self.submit, "invalid", invalid)

    def test_disjoint_leaf_globs_and_wal_replay_validate_the_entire_batch(self):
        slices = (spec("one", "tests/*_a.py"), spec("two", "tests/*_b.py"))
        result = self.submit("same", *slices)
        self.assertEqual(self.submit("same", *slices), replace(result, replayed=True))
        binding = self.engine.resolve_child_worktree(self.repo, "delivery")
        self.assertEqual(binding.active_worker_scopes, (("tests/*_a.py",), ("tests/*_b.py",)))
        self.check_error("SCOPE_CONFLICT", self.submit, "conflict", spec("file", "tests/??_b.py"))
        state = self.repo_state
        run = state.run(result.run_id)
        tickets = run["request"]["receipt"]["tickets"]
        second = tickets.pop()
        state.save_run(run)
        self.check_error("INVALID_JOB_RECEIPT", self.submit, "same", *slices)
        tickets.append(second)
        tickets[1]["binding"]["generation"] = 0
        state.save_run(run)
        self.check_error("INVALID_JOB_RECEIPT", self.submit, "same", *slices)
        tickets[1] = tickets[0]
        state.save_run(run)
        self.check_error("INVALID_JOB_RECEIPT", self.submit, "same", *slices)

    def test_worker_scope_projection_tracks_unknown_and_publication_leases_until_release(self):
        result = self.submit("publication", spec("one"))
        state = self.repo_state
        run = state.run(result.run_id)

        def scopes():
            return self.engine.resolve_child_worktree(self.repo, "delivery").active_worker_scopes

        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(scopes(), (("src/one.txt",),))
        lease = run["slices"]["one"].pop("lease")
        run["publication_leases"] = [{**lease, "state": "SUBMITTED"}]
        state.save_run(run)
        self.assertEqual(scopes(), (("src/one.txt",),))
        run.pop("publication_leases")
        state.save_run(run)
        self.assertEqual(scopes(), ())

    def test_folded_question_marks_conflict_in_batch_and_with_active_lease(self):
        wildcard = spec("wild", "tests/test_??.py")
        exact = spec("exact", "tests/test_é.py")
        self.check_error("SCOPE_CONFLICT", self.submit, "batch", wildcard, exact)
        self.submit("first", exact)
        self.check_error("SCOPE_CONFLICT", self.submit, "second", wildcard)

    def test_index_path_error_is_disposable_but_run_write_failure_propagates(self):
        with patch.object(_state, "write_json", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.submit("retry", spec("one"))
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        self.repo_state.subdir("leases").symlink_to(self.root, target_is_directory=True)
        result = self.submit("retry", spec("one"))
        self.assertIs(result.replayed, False)
        self.assertEqual(result.lease_index_warning, "BAD_STATE_PATH")
        self.assertEqual(self.submit("retry", spec("one")), replace(result, replayed=True))

    def test_host_exports_once_wait_rechecks_manifest_and_merged_tree_without_locks(self):
        batch = self.submit("batch", spec("one"), spec("two"))
        first, second = [t.lease_id for t in batch.tickets]
        with patch.object(_candidate_tree, "export", wraps=_candidate_tree.export) as export:
            with self.verifier(side_effect=self.verify_output) as local:
                for key in (first, second):
                    self.job(key)
                    self.check_error("LEASE_MISMATCH", self.job, key)
            self.assertEqual(local.call_count, 2)
            self.engine = WorktreeOccEngine(self.unexpected_worker)
            state = self.repo_state
            run = state.run(batch.run_id)
            self.assertFalse(Path(run["slices"]["one"]["wt_real"]).exists())

            def verify(checkout, *args):
                with file_lock(state.root / ".policy.lock", blocking=False):
                    self.assertTrue((checkout / "src/one.txt").exists())
                    self.assertTrue((checkout / "src/two.txt").exists())
                return 0

            with self.verifier(side_effect=verify) as checks:
                receipt = self.wait(first)
                self.assertEqual(receipt["state"], "ABSORBED")
                self.assertEqual(receipt["group_lease_ids"], [first, second])
                self.assertEqual(receipt["group_landed_oid"], _git.head(self.child))
                checks.assert_called_once()
            self.assertEqual((self.child / "src/one.txt").read_text(), "one\n")
            self.assertEqual((self.child / "src/two.txt").read_text(), "two\n")
            with self.verifier(side_effect=AssertionError("unexpected verify")) as zero_checks:
                second_receipt = self.wait(second)
                self.assertEqual(second_receipt["state"], "ABSORBED")
                self.assertEqual(second_receipt["group_lease_ids"], [first, second])
                zero_checks.assert_not_called()
            self.assertEqual(export.call_count, 2)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())
        self.assertEqual(self.wait(first)["state"], "ABSORBED")

    def test_dirty_tree_pin_drift_and_tampered_receipt_never_publish(self):
        ticket, = self.submit("pins", spec("one", pins=["base.txt"])).tickets
        key = ticket.lease_id
        self.job(key)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].read_pins[0].blob_oid,
                         _git.line(self.repo, "rev-parse", "HEAD:base.txt"))
        state = self.repo_state
        run = state.run(ticket.run_id)
        lease = run["slices"]["one"]["lease"]
        checksum = lease["manifest_sha256"]
        lease["manifest_sha256"] = "bad"
        state.save_run(run)
        self.check_error("CANDIDATE_MISMATCH", self.wait, key)
        lease["manifest_sha256"] = checksum
        state.save_run(run)
        (self.child / "base.txt").write_text("drift")
        self.check_error("DIRTY_WORKTREE", self.wait, key)
        commit_paths(self.child, "Pin changed", "base.txt")
        drift = self.wait(key)
        self.assertEqual((drift["state"], drift["reason"]), ("ESCALATED", "API_PIN_DRIFT"))
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_dynamic_pin_drift_during_join_persists_escalation_and_releases_scope(self):
        ticket, = self.submit("pin-race", dict(spec("one"), context_refs=["base.txt"])).tickets
        self.job(ticket.lease_id)
        before = self.repo_state.run(ticket.run_id)["slices"]["one"]
        self.assertTrue(before["rounds"][-1]["dynamic_read_pins"])

        def drift(*args):
            (self.child / "base.txt").write_text("changed during join\n")
            commit_paths(self.child, "Change dependency", "base.txt")
            return 0

        with self.verifier(side_effect=drift):
            receipt = self.wait(ticket.lease_id)
        self.assertEqual((receipt["state"], receipt["reason"]), ("ESCALATED", "API_PIN_DRIFT"))
        item = self.repo_state.run(ticket.run_id)["slices"]["one"]
        self.assertEqual(item["lease"]["state"], "ESCALATED")
        self.assertEqual(item["lease"]["detail"], "API_PIN_DRIFT")
        self.assertTrue(item["reported"])
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())
        self.assertEqual(self.wait(ticket.lease_id), receipt)
        self.assertFalse((self.child / "src/one.txt").exists())

    def test_group_replay_checks_static_and_dynamic_pins_on_actual_parent(self):
        for name, reader in (("static", spec("reader", pins=["base.txt"])),
                             ("dynamic", dict(spec("reader"), context_refs=["base.txt"]))):
            with self.subTest(name=name):
                old = (self.child / "base.txt").read_text()
                writer = dict(spec("writer", "base.txt"), verify_cmd="true", edits=[
                    {"op": "edit", "path": "base.txt", "old": old, "new": name + "\n"},
                ])
                first, second = self.submit(name, writer, reader).tickets
                for ticket in (first, second):
                    self.assertTrue(self.job(ticket.lease_id)["ok"])
                failed = self.wait(second.lease_id)
                self.assertEqual((failed["state"], failed["reason"]), ("ESCALATED", "API_PIN_DRIFT"))
                self.assertEqual(self.wait(first.lease_id)["state"], "ABSORBED")
                self.assertEqual((self.child / "base.txt").read_text(), name + "\n")
                self.assertFalse((self.child / "src/reader.txt").exists())
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_tip_race_and_pending_publication_recover_without_export(self):
        ticket, = self.submit("race", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)

        def advance(*args):
            command(self.child, "commit", "--allow-empty", "-m", "Concurrent change")
            return 0

        with self.verifier(side_effect=advance):
            self.check_error("BRANCH_CAS_FAILED", self.wait, key)
        tip = _git.head(self.child)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        with patch.object(_git, "advance", side_effect=AssertionError("second publication")):
            result = self.wait(key)
            self.assertEqual(result["state"], "ABSORBED")
            self.assertTrue(result["join_verify"]["ok"])
            self.assertEqual(self.wait(key), result)
        self.assertEqual(_git.line(self.child, "rev-parse", "HEAD^"), tip)

    def test_stop_requires_matching_bound_evidence_and_keeps_unknown_exclusive(self):
        ticket, = self.submit("stop", spec("one", "src/**")).tickets
        key = ticket.lease_id
        self.engine.bind_lease(self.repo, PoolBinding("pool", "thread", "turn", key, ticket.generation))
        self.assertEqual(self.abort(key)["state"], "UNKNOWN")
        wrong = StopConfirmation(True, pool_instance_id="pool", thread_id="thread", turn_id="other")
        self.assertFalse(self.abort(key, lambda _: wrong)["ok"])
        self.check_error("SCOPE_CONFLICT", self.submit, "blocked", spec("two", "src/NEW.py"))

        def confirm(binding):
            self.assertEqual(binding["request_id"], "stop")
            self.assertEqual(binding["lease_id"], key)
            self.assertEqual(binding["generation"], ticket.generation)
            return replace(wrong, turn_id="turn")

        self.assertEqual(self.abort(key, confirm)["state"], "ABORTED")
        self.check_error("LEASE_MISMATCH", self.job, key)
        self.submit("blocked", spec("two", "src/NEW.py"))

    def test_review_archive_merge_and_recovery_verbs_are_fenced(self):
        self.init(self.engine, "manual")
        self.run_and_stage(self.engine, "manual")
        with self.engine.open_branch_review(self.repo, "delivery") as review:
            ticket, = self.submit("live", spec("one")).tickets
            self.check_error("OPEN_LEASES", self.engine.commit_branch_review, self.repo, review,
                             {"verdict": "PASS", "intent_aligned": True}, agy_session_dir=str(self.root))
        with self.assertRaises(BbxError) as caught, self.engine.open_branch_review(self.repo, "delivery"):
            self.fail("reviewed an active branch")
        self.assertEqual(caught.exception.code, "OPEN_LEASES")
        self.check_error("OPEN_LEASES", self.engine.merge_main, self.repo, "delivery", self.base)
        run_id = ticket.run_id
        self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, run_id, "one")
        self.check_error("LEASE_REQUIRED", self.engine.land_batch, self.repo, run_id)
        self.check_error("LEASE_REQUIRED", self.engine.update_spec, self.repo, run_id, "one", patch={})
        self.check_error("SCOPE_CONFLICT", self.engine.land_batch, self.repo, "batch")

    def test_job_scope_change_and_parallel_reservation_cover_unclaimed_jobs(self):
        self.engine.branch_configure(self.repo, "delivery", BranchContract(max_parallel=2))
        a, b = self.submit("pair", spec("one"), spec("two")).tickets
        self.check_error("BUDGET_PARALLEL_EXCEEDED", self.submit, "extra", spec("three"))
        self.check_error("SCOPE_CONFLICT", self.engine.update_spec, self.repo, a.run_id, "one",
                         patch={"scope": {"allowed": ["src/TWO.txt"]}})
        self.engine.update_spec(self.repo, a.run_id, "one", patch={"scope": {"allowed": ["other/**"]}})
        self.job(a.lease_id)
        self.assertEqual(self.wait(a.lease_id)["detail"], "GIT_FENCE_DENY")
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].lease_id, b.lease_id)

    def test_detach_timeout_preserves_same_camp_sibling_and_both_audits(self):
        audited = {}

        def worker(request):
            if request.lease_id == first.lease_id:
                return TurnResult(False, 124, session_id="one", pool_instance_id="shared", stop_unconfirmed=True)
            return self.edit_worker(request)

        def audit(repo, result):
            self.assertEqual(repo, self.repo)
            audited[result["lease_id"]] = result

        events = WorkerEvents(lambda repo, key: key, lambda *args: "event", audit)
        self.engine = WorktreeOccEngine(worker, worker_events=events)
        receipt = self.submit("detach", spec("one"), spec("two"))
        first, second = receipt.tickets
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        for ticket in receipt.tickets:
            self.engine.bind_lease(self.repo, PoolBinding(
                "shared", ticket.slice_id, None, ticket.lease_id, ticket.generation,
            ))
        self.engine.run_camp(self.repo, receipt)
        self.assertEqual(audited[first.lease_id]["reason"], "RESULT_UNKNOWN")
        self.assertFalse(audited[first.lease_id]["turn"]["pool_exited"])
        self.assertTrue(audited[second.lease_id]["ok"])
        self.assertEqual({row.slice_id: row.state for row in self.engine.open_leases(self.repo, "delivery")},
                         {"one": "UNKNOWN", "two": "SUBMITTED"})

    def test_shared_pool_exit_parks_bound_jobs_and_fences_late_host(self):
        def worker(request):
            self.assertEqual((request.lease_id, request.generation), (a.lease_id, a.generation))
            self.assertEqual(request.budget.attempt_id, a.attempt_id)
            return TurnResult(False, 75, session_id="one", pool_instance_id="shared", pool_exited=True)

        self.engine = WorktreeOccEngine(worker)
        a, b, c = self.submit("pool", spec("one"), spec("two"), spec("three")).tickets
        for ticket in (a, b, c):
            self.engine.bind_lease(self.repo, PoolBinding(
                "other" if ticket is c else "shared", ticket.slice_id, None,
                ticket.lease_id, ticket.generation,
            ))
        self.job(a.lease_id)
        self.assertEqual({row.slice_id: row.state for row in self.engine.open_leases(self.repo, "delivery")},
                         {"one": "UNKNOWN", "two": "UNKNOWN", "three": "ACTIVE"})
        self.check_error("LEASE_MISMATCH", self.job, b.lease_id)

    def test_preflight_is_charged_once_and_failure_prevents_launch(self):
        charges = []

        def reserve(repo, key):
            charges.append(key)
            return "event" if len(charges) > 1 else ""

        events = WorkerEvents(reserve, lambda *args: "finished")
        self.engine = WorktreeOccEngine(self.edit_worker, worker_events=events)
        self.check_error("LEDGER_WRITE_FAILED", self.submit, "denied", spec("one"))
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())
        receipt = self.submit("accepted", spec("one"))
        ticket, = receipt.tickets
        self.assertEqual(charges[-1], ticket.attempt_id)
        self.assertEqual(self.submit("accepted", spec("one")), replace(receipt, replayed=True))
        self.job(ticket.lease_id)
        self.assertEqual(len(charges), 2)

    def test_abort_inside_unlocked_verify_rejects_late_publication(self):
        ticket, = self.submit("abort", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)

        def abort(*args):
            self.assertTrue(self.abort(key)["ok"])
            return 0

        with self.verifier(side_effect=abort):
            self.check_error("LEASE_MISMATCH", self.wait, key)
        self.assertEqual(_git.head(self.child), self.base)

    def test_abort_during_manual_verification_keeps_recoverable_read_set(self):
        self.init(self.engine, "one")

        def abort(*args):
            lease, = self.engine.open_leases(self.repo, "delivery")
            result = self.abort(lease.lease_id, lambda _: StopConfirmation(True, "stopped"))
            self.assertEqual(result["state"], "ABORTED")
            return 0

        with self.verifier(side_effect=abort):
            self.check_error("ROUND_CONFLICT", self.engine.run_slice, self.repo, "batch", "one")
        attempt, = self.repo_state.run("batch")["slices"]["one"]["rounds"]
        self.assertEqual(attempt["state"], "started")
        (self.child / "base.txt").write_text("changed")
        commit_paths(self.child, "Change API", "base.txt")
        self.engine.settle_context_leases(self.unexpected_worker)
        recovered = self.engine.reverify_slice(self.repo, "batch", "one", auto_stage=True)
        self.assertEqual(recovered["staged_oid"], attempt["pinned_oid"])
        self.check_error("API_PIN_DRIFT", self.engine.land_batch, self.repo, "batch")
        self.engine.recast_slice(self.repo, "batch", "one")
        self.engine.settle_context_leases(self.unexpected_worker)

    def test_abort_fences_live_reverify_until_local_round_unwinds(self):
        self.init(self.engine, "one")
        self.engine.run_slice(self.repo, "batch", "one")

        def abort(*args):
            lease, = self.engine.open_leases(self.repo, "delivery")
            self.assertEqual(self.abort(lease.lease_id, lambda _: StopConfirmation(True))["state"], "UNKNOWN")
            self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))
            return 0

        with self.verifier(side_effect=abort):
            self.check_error("LEASE_MISMATCH", self.engine.reverify_slice, self.repo, "batch", "one", auto_stage=True)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertFalse(self.repo_state.run("batch")["slices"]["one"]["staged_oid"])
        self.assertEqual(self.abort(lease.lease_id)["state"], "ABORTED")
        self.assertTrue(self.engine.reverify_slice(self.repo, "batch", "one", auto_stage=True)["staged"])

    def test_abort_reverify_after_host_exit_requires_matching_generation(self):
        self.init(self.engine, "one")
        self.engine.run_slice(self.repo, "batch", "one")
        state = self.repo_state

        def capture(*args):
            self.snapshot = state.run("batch")
            return 0

        with self.verifier(side_effect=capture):
            self.engine.reverify_slice(self.repo, "batch", "one")
        # Restore the durable state left by a host killed during verification.
        item = self.snapshot["slices"]["one"]
        key = item["lease"]["lease_id"]
        attempt = item["rounds"][-1]
        attempt["generation"] += 1
        state.save_run(self.snapshot)
        self.check_error("LEASE_MISMATCH", self.abort, key)
        attempt["generation"] -= 1
        state.save_run(self.snapshot)
        with patch.object(os, "kill", side_effect=PermissionError):
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_two_waiters_cannot_overwrite_a_concurrent_publication(self):
        a, b = (self.submit(sid, spec(sid)).tickets[0].lease_id for sid in ("one", "two"))
        for key in (a, b):
            self.job(key)
        barrier = Barrier(2, timeout=10)

        def verify(*args):
            barrier.wait()
            return 0

        with self.verifier(side_effect=verify), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.wait, key) for key in (a, b)]
            failures = [error.code for future in futures if (error := future.exception(timeout=20))]
        self.assertEqual(failures, ["BRANCH_CAS_FAILED"])
        self.assertTrue(self.wait()["ok"])
        self.assertTrue(all((self.child / f"src/{sid}.txt").exists() for sid in ("one", "two")))

    def test_changed_binding_cannot_authorize_a_host_or_stop(self):
        ticket, = self.submit("original", spec("one")).tickets
        state = self.repo_state
        run = state.run(ticket.run_id)
        run["slices"]["one"]["lease"]["request_id"] = "wrong"
        state.save_run(run)
        self.check_error("LEASE_MISMATCH", self.job, ticket.lease_id)
        self.check_error("LEASE_MISMATCH", self.abort, ticket.lease_id, lambda _: StopConfirmation(True))

    def test_dead_submitter_cannot_change_scope_and_only_ticket_generation_can_claim(self):
        ticket, = self.submit("handoff", spec("one", "src/**")).tickets
        key = ticket.lease_id
        for generation in (True, 0, -1, "1", ticket.generation + 1):
            self.check_error("LEASE_MISMATCH", self.job, key, generation)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.wait(key)["state"], "UNKNOWN")
            self.check_error("LEASE_REQUIRED", self.engine.update_spec, self.repo, ticket.run_id, "one",
                             patch={"scope": {"allowed": ["other/**"]}})
            lease, = self.engine.open_leases(self.repo, "delivery")
            self.assertEqual((lease.state, lease.write_scope), ("UNKNOWN", ("src/**",)))
            self.check_error("SCOPE_CONFLICT", self.submit, "other", spec("other"))
        self.job(key)
        self.check_error("LEASE_MISMATCH", self.job, key)
        self.assertEqual(self.wait(key)["state"], "ABSORBED")

    def test_wait_distinguishes_expired_handoff_from_lost_claimed_host(self):
        ticket, = self.submit("lost", spec("one")).tickets
        key = ticket.lease_id

        def wait(timeout):
            return self.engine.wait_any(self.repo, branch="delivery", lease_ids=[key], timeout_sec=timeout)

        def lost_host(*args):
            with patch("boxes.worktree_occ._leases.sleep", side_effect=AssertionError("claimed host lost")):
                self.assertEqual(wait(5)["detail"], "JOB_HOST_LOST")
            raise BbxError("job", "INTERRUPTED")

        with patch.object(os, "kill", side_effect=ProcessLookupError):
            with patch("boxes.worktree_occ._leases.sleep", side_effect=AssertionError("unexpected grace period")):
                result = wait(5)
            self.assertEqual((result["state"], result["detail"]), ("UNKNOWN", "JOB_HOST_LOST"))
            with patch.object(self.engine._rounds, "run", side_effect=lost_host):
                self.check_error("INTERRUPTED", self.job, key)
        self.assertEqual(self.wait(key)["state"], "UNKNOWN")


class LeaseWaitInstanceExam(LeaseKernelBase):
    def unread_failure(self):
        batch = self.submit("old", spec("one"))
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.check_error("BRANCH_CONTRACT_CHANGED", self.job, batch.tickets[0].lease_id)
        return batch

    def check_reopened_branch(self, batch):
        old, = batch.tickets
        self.assertEqual(self.wait(), {"ok": True, "timed_out": False, "pending": []})
        self.check_error("LEASE_NOT_FOUND", self.wait, old.lease_id)
        self.assertEqual(self.submit("old", spec("one")), replace(batch, replayed=True))
        new, = self.submit("new", spec("one")).tickets
        self.assertNotEqual(new.instance_id, old.instance_id)
        self.check_error("LEASE_NOT_FOUND", self.wait, old.lease_id, new.lease_id)
        pending = {"ok": True, "timed_out": True, "pending": [new.lease_id]}
        self.assertEqual(self.wait(), pending)
        self.assertEqual(self.wait(new.lease_id), pending)
        self.job(new.lease_id)
        result = self.wait()
        self.assertEqual((result["state"], result["lease_id"]), ("ABSORBED", new.lease_id))
        self.assertNotIn("reported", self.repo_state.run(old.run_id)["slices"]["one"])

    def test_wait_after_reset(self):
        batch = self.unread_failure()
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"), reset=True)
        self.check_reopened_branch(batch)

    def test_wait_after_merge_cleanup_and_reopen(self):
        batch = self.unread_failure()
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base, cleanup=True)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"))
        self.check_reopened_branch(batch)

    def test_wait_reports_same_instance_contract_failure_once(self):
        old, = self.unread_failure().tickets
        result = self.wait()
        self.assertEqual((result["state"], result["detail"], result["lease_id"]),
                         ("ESCALATED", "BRANCH_CONTRACT_CHANGED", old.lease_id))
        self.assertTrue(self.repo_state.run(old.run_id)["slices"]["one"]["reported"])
        self.assertEqual(self.wait()["pending"], [])

    def test_reset_between_scan_and_transaction_keeps_failure_unread(self):
        old, = self.unread_failure().tickets
        transaction = State.slice_transaction

        def reset_before_lock(state, run_id, slice_id):
            self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"), reset=True)
            return transaction(state, run_id, slice_id)

        with patch.object(State, "slice_transaction", reset_before_lock):
            self.check_error("BRANCH_INSTANCE_MISMATCH", self.wait)
        self.assertNotIn("reported", self.repo_state.run(old.run_id)["slices"]["one"])


class DelegatedLeaseExam(LeaseKernelBase):
    def setUp(self):
        super().setUp()
        self.branch = self.engine.open_delegation(
            self.repo, branch="delivery", deputy_id="api", allow=["src/**"], gate=DEFAULT_VERIFY_CMD, goal="API",
        )["child_branch"]

    def dispatch(self, key, *slices):
        return self.engine.submit(self.repo, branch=self.branch, request_id=key, slices=slices)

    def test_delegation_does_not_reserve_run_names_and_gc_preserves_real_runs(self):
        lease, = self.engine.list_delegations(self.repo, "delivery")
        run_id = "delegation-" + lease.delegation_id
        self.assertFalse(self.engine.run_matches_branch(self.repo, run_id, "delivery"))
        self.check_error("RUN_NOT_FOUND", self.engine.status, self.repo, run_id)
        self.check_error("RUN_NOT_FOUND", self.engine.land_batch, self.repo, run_id)
        self.assertEqual(self.wait()["pending"], [])
        request = dict(branch="delivery", request_id="side", run_id=run_id, slices=[spec("side", "side")])
        ticket, = self.engine.submit(self.repo, **request).tickets
        self.engine.abort_delegation(self.repo, branch=self.branch)
        self.engine.gc(self.repo, apply=True)
        held, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual(held.lease_id, ticket.lease_id)
        self.assertEqual(self.engine.status(self.repo)["total_runs"], 1)

    def failed_workspace(self):
        ticket, = self.dispatch("workspace", spec("one")).tickets
        with patch.object(self.engine._rounds, "run", side_effect=BbxError("worktree", "CREATE_FAILED")):
            self.check_error("CREATE_FAILED", self.job, ticket.lease_id)
        return ticket

    def test_wait_reports_failed_workspace_after_shrink_and_still_checks_generation(self):
        ticket = self.failed_workspace()
        self.engine.shrink_delegation(self.repo, branch=self.branch, allow=["src/two.txt"])
        result = self.engine.wait_any(self.repo, branch=self.branch, timeout_sec=0)
        self.assertEqual((result["state"], result["detail"], result["lease_id"]),
                         ("ESCALATED", "CREATE_FAILED", ticket.lease_id))
        self.assertEqual(self.engine.wait_any(self.repo, branch=self.branch, timeout_sec=0)["pending"], [])
        state = self.repo_state
        run = state.run(ticket.run_id)
        self.assertTrue(run["slices"]["one"]["reported"])
        run["delegation_generation"] += 1
        state.save_run(run)
        self.check_error("DELEGATION_REVOKED", self.engine.wait_any, self.repo, branch=self.branch,
                         lease_ids=[ticket.lease_id], timeout_sec=0)

    def test_wait_ignores_receipts_from_a_previous_delegation_on_the_same_branch(self):
        old = self.failed_workspace()
        self.engine.merge_branch(self.repo, self.branch, self.base, cleanup=True)
        new = self.engine.open_delegation(self.repo, branch="delivery", deputy_id="api", allow=["src/**"],
                                          gate=DEFAULT_VERIFY_CMD, goal="New API")
        self.assertNotEqual(new["child_instance_id"], old.instance_id)
        self.assertEqual(self.engine.wait_any(self.repo, branch=self.branch, timeout_sec=0)["pending"], [])
        self.check_error("LEASE_NOT_FOUND", self.engine.wait_any, self.repo, branch=self.branch,
                         lease_ids=[old.lease_id], timeout_sec=0)
        self.assertNotIn("reported", self.repo_state.run(old.run_id)["slices"]["one"])

    def test_reopened_delegation_replays_history_without_execution_authority(self):
        original = self.dispatch("history", spec("one"))
        ticket, = original.tickets
        self.engine.abort_lease(self.repo, branch=self.branch, lease_id=ticket.lease_id)
        self.engine.merge_branch(self.repo, self.branch, self.base, cleanup=True)
        current = self.engine.open_delegation(self.repo, branch="delivery", deputy_id="api", allow=["src/**"],
                                              gate=DEFAULT_VERIFY_CMD, goal="New API")
        self.assertNotEqual(current["child_instance_id"], ticket.instance_id)
        state = self.repo_state

        def check_history():
            replay = self.dispatch("history", spec("one"))
            self.assertEqual(replay, replace(original, replayed=True))
            self.check_error("REQUEST_CONFLICT", self.dispatch, "history", spec("two"))
            self.check_error("INVALID_JOB_RECEIPT", self.engine.handoff_camp, self.repo, replay, job_pid=os.getpid())
            self.check_error("LEASE_NOT_FOUND", self.engine.wait_any, self.repo, branch=self.branch,
                             lease_ids=[ticket.lease_id], timeout_sec=0)
            self.assertEqual(self.engine.open_leases(self.repo, self.branch), ())

        check_history()
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        state.request_path("history").unlink()
        check_history()
        with state.policy_lock():
            _gc._archive_run(state, state.run(original.run_id))
        self.assertFalse(any(run["run_id"] == original.run_id for run in state.hot_runs()))
        check_history()
        state.request_path("history").unlink()
        check_history()
        self.check_error("LEASE_NOT_FOUND", self.job, ticket.lease_id)
        fresh, = self.dispatch("fresh", spec("one")).tickets
        self.assertEqual(fresh.instance_id, current["child_instance_id"])

    def test_admission_shrink_and_late_job_fences(self):
        self.check_error("SCOPE_CONFLICT", self.submit, "parent", spec("one"))
        self.check_error("OUTSIDE_DELEGATION_SCOPE", self.dispatch, "escape", spec("one", "**"))
        ticket, = self.dispatch("child", spec("one")).tickets
        self.check_error("OUTSIDE_DELEGATION_SCOPE", self.engine.update_spec, self.repo, ticket.run_id,
                         "one", patch={"scope": {"allowed": ["docs/**"]}})
        self.check_error("SCOPE_SHRINK_DENIED", self.engine.shrink_delegation, self.repo,
                         branch=self.branch, allow=["src/two.txt"])
        self.engine.shrink_delegation(self.repo, branch=self.branch, allow=["src/one.txt"])
        self.submit("released", spec("two"))
        self.check_error("SCOPE_CONFLICT", self.engine.open_delegation, self.repo, branch="delivery",
                         deputy_id="two", allow=["src/two.txt"], goal="Two", gate=DEFAULT_VERIFY_CMD)
        self.assertEqual(self.engine.open_leases(self.repo, self.branch)[0].lease_id, ticket.lease_id)
        result = self.engine.escalate_delegation(self.repo, branch=self.branch)
        self.assertEqual(result["state"], "ESCALATED")
        self.assertIsNone(result["frozen_draft_sha"])
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        self.check_error("DELEGATION_REVOKED", self.dispatch, "child", spec("one"))
        self.check_error("DELEGATION_REVOKED", self.engine.bind_lease, self.repo,
                         PoolBinding("pool", "thread", "turn", ticket.lease_id, 1))
        self.check_error("DELEGATION_REVOKED", self.engine.land_batch, self.repo, ticket.run_id)
        self.submit("returned", spec("one"))

    def test_shared_exit_keeps_parent_scope_until_stop_confirmed_outside_locks(self):
        parent, = self.submit("parent", spec("side", "side")).tickets
        ticket, = self.dispatch("child", spec("one")).tickets
        for row in (parent, ticket):
            self.engine.bind_lease(self.repo, PoolBinding("pool", row.slice_id, "turn", row.lease_id, 1))
        state = self.repo_state
        _lease_state.pool_lost(state, "pool", parent.lease_id)
        for branch in ("delivery", self.branch):
            self.assertEqual(self.engine.open_leases(self.repo, branch)[0].state, "UNKNOWN")
        self.check_error("OPEN_CHILD_LEASES", self.engine.escalate_delegation, self.repo, branch=self.branch)
        blocked = self.engine.abort_delegation(self.repo, branch=self.branch)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["open_child_leases"][0]["state"], "UNKNOWN")
        self.check_error("OPEN_LEASES", self.engine.merge_branch, self.repo, self.branch, self.base)
        with patch.object(State, "policy_lock", side_effect=AssertionError("status took a lock")):
            rows = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
            summary, = rows["feat/delivery"]["delegations"]
            self.assertEqual((summary["state"], summary["open_child_leases"], summary["unknown_child_leases"]),
                             ("ACTIVE", 1, 1))
            self.assertNotIn("goal", summary)

        def confirm(binding):
            self.assertEqual(binding["lease_id"], ticket.lease_id)
            with file_lock(state.root / POLICY_LOCK_FILE, blocking=False):
                return StopConfirmation(True, pool_instance_id="pool", thread_id="one", turn_id="turn")

        self.assertEqual(self.engine.abort_delegation(self.repo, branch=self.branch,
                                                     confirm_stopped=confirm)["state"], "ABORTED")
        self.assertEqual(self.engine.resolve_child_worktree(self.repo, "delivery").active_delegation_scopes, ())

    def test_shrink_keeps_live_worker_and_revocation_fences_wait_after_verification(self):
        ticket, = self.dispatch("child", spec("one")).tickets
        self.engine.shrink_delegation(self.repo, branch=self.branch, allow=["src/one.txt"])
        self.job(ticket.lease_id)

        def revoke(*_):
            self.engine.escalate_delegation(self.repo, branch=self.branch)
            return 0

        with self.verifier(side_effect=revoke):
            self.check_error("DELEGATION_REVOKED", self.engine.wait_any, self.repo, branch=self.branch, timeout_sec=0)
        self.assertEqual(_git.head(self.engine.resolve_child_worktree(self.repo, self.branch).child_wt), self.base)

    def test_wrong_delegation_generation_cannot_use_a_valid_slice_ticket(self):
        ticket, = self.dispatch("worker", spec("one")).tickets
        state = self.repo_state
        run = state.run(ticket.run_id)
        run["delegation_generation"] += 1
        state.save_run(run)
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        self.check_error("DELEGATION_REVOKED", self.engine.bind_lease, self.repo,
                         PoolBinding("pool", "thread", "turn", ticket.lease_id, ticket.generation))
        self.assertNotIn("claimed", state.run(ticket.run_id)["slices"]["one"])

    def test_late_worker_receipt_cannot_publish_after_stop_confirmation(self):
        def worker(request):
            result = self.edit_worker(request)
            self.engine.abort_delegation(self.repo, branch=self.branch, confirm_stopped=lambda _: StopConfirmation(True))
            return result

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.dispatch("worker", spec("one")).tickets
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        self.assertEqual(self.engine.list_delegations(self.repo, "delivery")[0].state, "ABORTED")
        self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref(ticket.run_id, "one")))
        self.assertEqual(_git.head(self.engine.resolve_child_worktree(self.repo, self.branch).child_wt), self.base)

    def test_takeover_includes_absorbed_slices_only(self):
        first, second, queued = self.dispatch("batch", spec("one"), spec("two"), spec("three")).tickets
        for ticket in (first, second):
            key = ticket.lease_id
            self.job(key)
            result = self.engine.wait_any(self.repo, branch=self.branch, lease_ids=[key], timeout_sec=0)
            self.assertEqual(result["state"], "ABSORBED", result)
        frozen = self.engine.escalate_delegation(self.repo, branch=self.branch)
        self.assertEqual(frozen["frozen_draft_sha"], result["landed_oid"])
        self.check_error("DELEGATION_REVOKED", self.job, queued.lease_id)
        self.engine.takeover_delegation(self.repo, branch=self.branch, draft_sha=result["landed_oid"])
        for name in ("one", "two"):
            self.assertEqual((self.child / f"src/{name}.txt").read_text(), name + "\n")
        self.assertFalse((self.child / "src/three.txt").exists())
        with self.engine.open_branch_review(self.repo, "delivery") as review:
            row, = review.merged_children
            self.assertEqual(row.verified_sha, result["landed_oid"])
            self.assertEqual(row.changed_files, ("src/one.txt", "src/two.txt"))


class LeaseAuthorityExam(LeaseKernelBase):
    def setUp(self):
        super().setUp()
        self.worker = Mock()
        self.config = self.root / "config"
        self.engine = WorktreeOccEngine(self.worker, config_dir=self.config / "nested" / "..")
        self.ticket, = self.submit("stop", spec("one")).tickets

    def test_fence_requires_current_authorization_and_both_host_exits(self):
        ticket = self.ticket
        state = self.repo_state

        def interrupt(request):
            self.snapshot = state.run(ticket.run_id)
            raise KeyboardInterrupt

        self.worker.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.job(ticket.lease_id)
        item = self.snapshot["slices"]["one"]
        attempt = item["rounds"][-1]
        authority = runner_authority_for(self.config)
        self.assertEqual(attempt["runner_authority"], authority)
        self.assertEqual(attempt["attempt_states"], {ticket.attempt_id: "authorized"})
        attempt["owner_pid"] = item["lease"]["job_pid"] + 1
        state.save_run(self.snapshot)
        confirm = Mock(return_value=StopConfirmation(False))
        for exits in ([None], [ProcessLookupError, PermissionError], [ProcessLookupError, None]):
            with self.subTest(exits=exits), patch.object(os, "kill", side_effect=exits):
                self.assertFalse(self.abort(ticket.lease_id, confirm)["ok"])
                binding, = confirm.call_args.args
                self.assertEqual(binding["runner_authority"], authority)
                self.assertIs(binding["host_exited"], False)

        identity = AttemptIdentity(ticket.request_id, ticket.attempt_id, ticket.lease_id, ticket.generation)
        confirm.return_value = StopConfirmation(True, "not_started", "pool", unstarted=identity)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertTrue(self.abort(ticket.lease_id, confirm)["ok"])
        self.assertIs(confirm.call_args.args[0]["host_exited"], True)
        self.assertEqual(state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)

    def test_legacy_or_mismatched_attempt_cannot_authorize_a_fence(self):
        self.worker.return_value = TurnResult(False, 75, start_unknown=True)
        self.job(self.ticket.lease_id)
        state = self.repo_state
        run = state.run(self.ticket.run_id)
        attempt = run["slices"]["one"]["rounds"][-1]
        confirm = Mock(return_value=StopConfirmation(False))
        for record, field, value in (
            (attempt, "generation", True), (attempt, "lease_id", "stale"),
            (attempt["budget"], "attempt_id", "stale"), (attempt, "runner_authority", None),
        ):
            with self.subTest(field=field), patch.dict(record), patch.object(os, "kill", side_effect=ProcessLookupError):
                if value is None:
                    del record[field]
                else:
                    record[field] = value
                state.save_run(run)
                confirm.reset_mock()
                self.assertFalse(self.abort(self.ticket.lease_id, confirm)["ok"])
                self.assertIsNone(confirm.call_args.args[0].get("runner_authority"))

    def test_open_thread_without_start_keeps_pool_and_allows_unstarted_proof(self):
        ticket = self.ticket
        self.worker.return_value = TurnResult(False, 75, session_id="opened", pool_instance_id="pool",
                                              stop_unconfirmed=True)
        self.job(ticket.lease_id)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.pool_instance_id, lease.thread_id, lease.turn_id), ("pool", None, None))
        identity = AttemptIdentity(ticket.request_id, ticket.attempt_id, ticket.lease_id, ticket.generation)
        proof = StopConfirmation(True, "not_started", "pool", unstarted=identity)
        self.assertTrue(self.abort(ticket.lease_id, lambda _: proof)["ok"])
        self.assertEqual(self.repo_state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)

    def test_reported_start_binds_thread_even_without_turn_id(self):
        self.worker.return_value = TurnResult(False, 75, session_id="thread", pool_instance_id="pool",
                                              started_attempt_ids=(self.ticket.attempt_id,), stop_unconfirmed=True)
        self.job(self.ticket.lease_id)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.pool_instance_id, lease.thread_id, lease.turn_id), ("pool", "thread", None))


class LeaseRecoveryExam(LeaseKernelBase):
    def test_failure_before_authorization_releases_scope_without_charge(self):
        self.engine = WorktreeOccEngine(self.unexpected_worker)

        def fail(ticket, code):
            key = ticket.lease_id
            self.check_error(code, self.job, key)
            result = self.wait(key)
            self.assertEqual((result["state"], result["detail"]), ("ESCALATED", code))
            self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
            self.assertEqual(self.repo_state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)
            self.check_error("LEASE_MISMATCH", self.job, key)

        ticket, = self.submit("workspace", spec("one")).tickets
        with patch.object(self.engine._rounds, "run", side_effect=BbxError("worktree", "CREATE_FAILED")):
            fail(ticket, "CREATE_FAILED")
        contract = BranchContract(deadline_ts=_budget.time() + 60)
        self.engine.branch_configure(self.repo, "delivery", contract)
        ticket, = self.submit("deadline", spec("one")).tickets
        with patch.object(_budget, "time", return_value=_budget.time() + 120):
            fail(ticket, "BUDGET_DEADLINE_EXCEEDED")
        ticket, = self.submit("contract", spec("one")).tickets
        self.engine.branch_configure(self.repo, "delivery", replace(contract, goal="Changed"))
        fail(ticket, "BRANCH_CONTRACT_CHANGED")

    def test_claimed_before_workspace_requires_proven_host_exit(self):
        ticket, = self.submit("claim", spec("one")).tickets
        key = ticket.lease_id

        def before_workspace(*args):
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            with patch.object(os, "kill", side_effect=PermissionError):
                self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            raise KeyboardInterrupt

        with (patch.object(self.engine._rounds, "run", side_effect=before_workspace),
              self.assertRaises(KeyboardInterrupt)):
            self.job(key)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(key)["state"], "ABORTED")

    def _escalated_run(self):
        ticket, = self.submit("recover", spec("one")).tickets
        self.job(ticket.lease_id)
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")
        return ticket.run_id

    def test_interrupted_lease_scope_across_authorization(self):
        for scenario in (
            LeaseRecoveryExam._abort_recovery_before_authorization_requires_stopped_owner,
            LeaseRecoveryExam._batch_abort_before_authorization_requires_stopped_owner,
            LeaseRecoveryExam._authorized_batch_without_stop_proof_keeps_scope,
            LeaseRecoveryExam._authorized_recovery_without_stop_proof_keeps_scope,
            LeaseRecoveryExam._interruption_after_authorization_keeps_scope,
        ):
            with self.subTest(scenario=scenario.__name__), ExitStack() as stack:
                # Interrupted leases persist on disk, so each path needs a fresh repository.
                case = LeaseRecoveryExam()
                stack.callback(case.doCleanups)
                case.setUp()
                scenario(case)

    def _abort_recovery_before_authorization_requires_stopped_owner(self):
        run_id = self._escalated_run()
        state = self.repo_state

        def interrupt(*args):
            self.snapshot = state.run(run_id)
            key = self.snapshot["slices"]["one"]["lease"]["lease_id"]
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            raise KeyboardInterrupt

        with patch.object(_context_pack, "initial", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, run_id, "one", continue_turn=True)
        item = self.snapshot["slices"]["one"]
        key = item["lease"]["lease_id"]
        self.assertEqual(self.abort(key)["state"], "ABORTED")

        # A killed host leaves its owner PID on disk instead of unwinding the round.
        attempt = item["rounds"][-1]
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            for record, field, stale in (
                (attempt, "lease_id", "other"), (attempt, "generation", 0),
                (attempt["budget"], "attempt_id", "other"), (attempt, "owner_pid", 0),
                (item["lease"], "pool_instance_id", "pool"),
            ):
                with self.subTest(field=field), patch.dict(record, {field: stale}):
                    state.save_run(self.snapshot)
                    self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            state.save_run(self.snapshot)
            self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def _batch_abort_before_authorization_requires_stopped_owner(self):
        self.init(self.engine, "one")
        state = self.repo_state

        def interrupt(*args):
            self.snapshot = state.run("batch")
            key = self.snapshot["slices"]["one"]["lease"]["lease_id"]
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            raise KeyboardInterrupt

        with patch.object(_context_pack, "initial", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, "batch", "one")
        # Restore the durable round as left by a host killed before cleanup.
        state.save_run(self.snapshot)
        key = self.snapshot["slices"]["one"]["lease"]["lease_id"]
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        self.submit("retry", spec("one"))

    def _authorized_batch_without_stop_proof_keeps_scope(self):
        def interrupt(request):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(interrupt)
        self.init(self.engine, "one")
        with self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, "batch", "one")
        lease, = self.engine.open_leases(self.repo, "delivery")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(lease.lease_id)["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def _authorized_recovery_without_stop_proof_keeps_scope(self):
        run_id = self._escalated_run()

        def interrupt(request):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(interrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, run_id, "one", continue_turn=True)
        lease, = self.engine.open_leases(self.repo, "delivery")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(lease.lease_id)["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def _interruption_after_authorization_keeps_scope(self):
        def interrupted(request):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(interrupted)
        ticket, = self.submit("authorized", spec("one")).tickets
        with self.assertRaises(KeyboardInterrupt):
            self.job(ticket.lease_id)
        self.assertEqual(self.wait(ticket.lease_id)["state"], "UNKNOWN")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(ticket.lease_id)["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def test_confirm_start_write_failure_keeps_charge_and_scope_until_verified_stop(self):
        def worker(request):
            with patch.object(State, "save_run", side_effect=OSError("confirmation write failed")):
                request.confirm_start(request.budget.attempt_id)
            self.fail("confirmation unexpectedly succeeded")

        self.engine = WorktreeOccEngine(worker)
        self.init(self.engine, "manual")
        for mode in ("manual", "async"):
            with self.subTest(mode=mode):
                if mode == "manual":
                    result = self.engine.run_slice(self.repo, "batch", mode)
                else:
                    ticket, = self.submit("write", spec(mode, "src/**")).tickets
                    result = self.job(ticket.lease_id)
                lease, = self.engine.open_leases(self.repo, "delivery")
                self.assertEqual((lease.lease_id, lease.state), (result["lease_id"], "UNKNOWN"))
                item = self.repo_state.run(lease.run_id)["slices"][mode]
                attempt = item["rounds"][-1]
                self.assertEqual(attempt["turn"]["reason"], "BUDGET_WRITE_FAILED")
                self.assertTrue(attempt["turn"]["start_unknown"])
                self.assertEqual(attempt["attempt_states"], {lease.attempt_id: "started"})
                self.assertEqual((attempt["attempt_state"], item["attempts_used"]), ("consumed", 1))
                self.assertFalse(self.abort(lease.lease_id, lambda _: StopConfirmation(False))["ok"])
                self.check_error("SCOPE_CONFLICT", self.submit, "conflict", spec("other"))
                self.assertEqual(self.abort(lease.lease_id, lambda _: StopConfirmation(True))["state"], "ABORTED")
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_tier_retry_binds_only_the_new_turn_before_host_loss(self):
        def worker(request):
            first = PoolBinding("pool", "thread", "first", request.lease_id, request.generation)
            request.on_pool_binding(first)
            request.confirm_start(request.budget.attempt_id)
            second = request.reserve_attempt(request.budget.attempt_id)
            request.on_pool_binding(replace(first, turn_id="second"))
            request.confirm_start(second)
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.engine.submit(self.repo, branch="delivery", request_id="retry",
                                     slices=[spec("one")], max_attempts=2).tickets
        key = ticket.lease_id
        with self.assertRaises(KeyboardInterrupt):
            self.job(key)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.state, lease.turn_id), ("UNKNOWN", "second"))
        stale = StopConfirmation(True, "stopped", "pool", "thread", "first")
        self.assertFalse(self.abort(key, lambda _: stale)["ok"])
        self.assertTrue(self.abort(key, lambda binding: replace(stale, turn_id=binding["turn_id"]))["ok"])

    def test_early_abort_accepts_only_the_authorized_retry_binding(self):
        def worker(request):
            first = PoolBinding("pool", "thread", "first", request.lease_id, request.generation)
            request.on_pool_binding(first)
            request.confirm_start(request.budget.attempt_id)
            request.reserve_attempt(request.budget.attempt_id)
            self.assertEqual(self.abort(request.lease_id)["state"], "UNKNOWN")
            self.check_error("LEASE_MISMATCH", self.engine.bind_lease, self.repo, first,
                             attempt_id=request.budget.attempt_id)
            request.on_pool_binding(replace(first, turn_id="second"))
            return self.edit_worker(request)

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.engine.submit(self.repo, branch="delivery", request_id="abort-retry",
                                     slices=[spec("one")], max_attempts=2).tickets
        key = ticket.lease_id
        with patch.object(_candidate_tree, "export") as export:
            self.check_error("LEASE_MISMATCH", self.job, key)
            export.assert_not_called()
        self.assertEqual(self.wait(key)["state"], "UNKNOWN")
        self.check_error("LEASE_MISMATCH", self.job, key)
        stale = StopConfirmation(True, "stopped", "pool", "thread", "first")
        self.assertFalse(self.abort(key, lambda _: stale)["ok"])
        self.assertTrue(self.abort(key, lambda binding: replace(stale, turn_id=binding["turn_id"]))["ok"])

    def test_disconnect_after_confirmed_start_keeps_both_kinds_of_lease(self):
        def disconnected(request):
            attempt = request.budget.attempt_id
            binding = PoolBinding("pool", "thread", "turn", request.lease_id, request.generation)
            request.on_pool_binding(binding)
            request.confirm_start(attempt)
            return TurnResult(False, 75, reason="pool_unavailable", started_attempt_ids=(attempt,),
                              start_unknown=False)

        self.engine = WorktreeOccEngine(disconnected)
        self.init(self.engine, "manual")
        for mode in ("manual", "async"):
            with self.subTest(mode=mode):
                if mode == "manual":
                    result = self.engine.run_slice(self.repo, "batch", mode)
                else:
                    ticket, = self.submit("disconnect", spec(mode, "src/**")).tickets
                    result = self.job(ticket.lease_id)
                lease, = self.engine.open_leases(self.repo, "delivery")
                self.assertEqual((lease.lease_id, lease.state), (result["lease_id"], "UNKNOWN"))
                self.assertEqual(result["attempt_state"], "consumed")
                self.check_error("SCOPE_CONFLICT", self.submit, "conflict", spec("other"))
                self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, lease.run_id, mode)
                self.assertFalse(self.abort(lease.lease_id, lambda _: StopConfirmation(False))["ok"])
                self.assertEqual((lease.pool_instance_id, lease.thread_id, lease.turn_id), ("pool", "thread", "turn"))
                self.assertFalse(self.abort(lease.lease_id, lambda _: StopConfirmation(True))["ok"])
                proof = StopConfirmation(True, "stopped", "pool", "thread", "turn")
                self.assertEqual(self.abort(lease.lease_id, lambda _: proof)["state"], "ABORTED")
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_open_leases_follow_real_wal_until_terminal_exit(self):
        ticket, = self.submit("observe", spec("one")).tickets
        expected, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((expected.lease_id, expected.state), (ticket.lease_id, ticket.state))
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            lost, = self.engine.open_leases(self.child, "delivery")
            self.assertEqual((lost.lease_id, lost.state), (ticket.lease_id, "UNKNOWN"))
        projection, = self.repo_state.subdir("leases").glob("*.json")
        projection.write_text("invalid")
        self.check_error("SCOPE_CONFLICT", self.submit, "blocked", spec("one"))
        self.assertIs(self.submit("observe", spec("one")).replayed, True)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), (expected,))
        key = ticket.lease_id
        self.job(key)
        submitted, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((submitted.lease_id, submitted.state), (key, "SUBMITTED"))
        self.assertEqual(self.wait(key)["state"], "ABSORBED")
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())
        ticket, = self.submit("stop", spec("two")).tickets
        self.assertEqual(self.abort(ticket.lease_id)["state"], "ABORTED")
        self.check_error("LEASE_MISMATCH", self.job, ticket.lease_id)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())

    def test_abort_reconciles_unpublished_checkout_after_contract_change(self):
        ticket, = self.submit("pending", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        path = self.child / "src/one.txt"
        self.assertEqual(path.read_text(), "one\n")
        path.write_text("local edit")
        self.check_error("DIRTY_WORKTREE", self.abort, key)
        self.assertEqual(path.read_text(), "local edit")
        self.assertTrue(self.repo_state.run(ticket.run_id)["pending_landing"])
        path.write_text("one\n")
        self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(path.exists())
        self.assertEqual(_git.head(self.child), self.base)
        self.assertIsNone(self.repo_state.run(ticket.run_id)["pending_landing"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_wait_replaces_unpublished_success_with_failed_join_on_retry(self):
        ticket, = self.submit("retry", spec("one")).tickets
        self.job(ticket.lease_id)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(ticket.lease_id)
        run = self.repo_state.run(ticket.run_id)
        prior = run["pending_landing"]["verify"]
        self.assertTrue(prior["ok"])
        # An interrupted writer can leave the provisional result on the attempt.
        run["slices"]["one"]["rounds"][-1]["join_verify"] = prior
        self.repo_state.save_run(run)
        with self.verifier(return_value=1) as verify:
            result = self.wait(ticket.lease_id)
            self.assertEqual(result["state"], "ESCALATED")
            self.assertFalse(result["ok"])
            self.assertTrue(result["local_verify"]["ok"])
            self.assertFalse(result["join_verify"]["ok"])
            self.assertEqual(result["verify"], result["join_verify"])
            self.assertEqual(self.wait(ticket.lease_id), result)
            verify.assert_called_once()
        self.assertEqual(_git.head(self.child), self.base)
        self.assertFalse((self.child / "src/one.txt").exists())

    def test_wait_clears_unpublished_wal_before_contract_rejection(self):
        ticket, = self.submit("wal", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)
        with patch.object(_git, "publish_ref", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        self.assertTrue(self.repo_state.run(ticket.run_id)["pending_landing"])
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.check_error("BRANCH_CONTRACT_CHANGED", self.wait, key)
        self.assertIsNone(self.repo_state.run(ticket.run_id)["pending_landing"])
        self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertNotIn("join_verify", self.wait(key))
        self.assertEqual(_git.head(self.child), self.base)

    def test_abort_accounts_for_committed_publication_after_contract_change(self):
        ticket, = self.submit("published", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        tip = _git.head(self.child)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.assertEqual(self.abort(key)["state"], "ABSORBED")
        self.assertEqual(self.repo_state.run(ticket.run_id)["landed"]["landed_oid"], tip)
        self.assertEqual(_git.head(self.child), tip)
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def _interrupt_conflicted_handoff(self, interruption):
        slices = [dict(slice_id=sid, intent="Write one file", verify_cmd=DEFAULT_VERIFY_CMD,
                       scope={"allowed": [f"src/{sid}.txt"]}) for sid in ("one", "two")]
        self.engine.batch_init(self.repo, run_id="batch", branch="delivery", slices=slices)
        for sid in ("one", "two"):
            self.run_and_stage(self.engine, sid)
        (self.child / "src/two.txt").write_text("external\n")
        commit_paths(self.child, "Concurrent change", "src/two.txt")
        with interruption, self.assertRaises(KeyboardInterrupt):
            self.engine.land_batch(self.repo, "batch", handoff=True)
        run = self.repo_state.run("batch")
        self.assertEqual(run["pending_f3_landing"]["conflicted_slices"], ["two"])
        self.assertEqual([row["slice_id"] for row in run["publication_leases"]], ["one"])
        self.check_error("SCOPE_CONFLICT", self.submit, "busy", spec("one"))
        self.submit("other", spec("two"))
        return run

    def test_published_handoff_settles_before_rechecking_conflicted_scope(self):
        run = self._interrupt_conflicted_handoff(self.interrupt_after_advance())
        pending = run["pending_f3_landing"]
        self.assertEqual(_git.head(self.child), pending["landed_oid"])
        with patch.object(_git, "advance") as advance:
            recovered = self.engine.land_batch(self.repo, "batch")
            self.assertEqual(recovered["mode"], "handoff")
            self.assertEqual(recovered["landed_oid"], pending["landed_oid"])
            settled = self.repo_state.run("batch")
            self.assertEqual(settled["partial_landed"], pending)
            self.assertIsNone(settled["pending_f3_landing"])
            self.assertNotIn("publication_leases", settled)
            self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))
            self.check_error("SCOPE_CONFLICT", self.engine.land_batch, self.repo, "batch", handoff=True)
            advance.assert_not_called()
        self.submit("released", spec("one"))

    def test_unpublished_handoff_rechecks_conflicted_scope_after_cancellation(self):
        run = self._interrupt_conflicted_handoff(self.interrupt_after_checkout(self.child))
        with patch.object(_landing, "_prepare") as prepare:
            self.check_error("SCOPE_CONFLICT", self.engine.land_batch, self.repo, "batch")
            prepare.assert_not_called()
        self.assertEqual(_git.head(self.child), run["pending_f3_landing"]["current_tip"])
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertIsNone(self.repo_state.run("batch")["pending_f3_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))

    def test_published_handoff_requires_matching_frozen_lease(self):
        run = self._interrupt_conflicted_handoff(self.interrupt_after_advance())
        run["publication_leases"][0]["generation"] += 1
        self.repo_state.save_run(run)
        self.check_error("LEASE_MISMATCH", self.engine.land_batch, self.repo, "batch")
        self.assertEqual(self.repo_state.run("batch")["pending_f3_landing"], run["pending_f3_landing"])

    def test_contract_change_before_publication_allows_withdrawing_reverified_stage(self):
        ticket, = self.submit("recover", dict(spec("one"), context_refs=["base.txt"], verify_cmd="false")).tickets
        rid = ticket.run_id
        self.job(ticket.lease_id)
        self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")
        self.engine.update_spec(self.repo, rid, "one", patch={"verify_cmd": DEFAULT_VERIFY_CMD})
        staged = self.engine.reverify_slice(self.repo, rid, "one", auto_stage=True)
        before = self.repo_state.run(rid)
        item = before["slices"]["one"]
        self.assertTrue(item["rounds"][-1]["dynamic_read_pins"])
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        with self.assertRaises(BbxError) as denied:
            self.engine.land_batch(self.repo, rid)
        self.assertEqual(denied.exception.code, "BRANCH_CONTRACT_CHANGED")
        self.engine.settle_context_leases(self.unexpected_worker)
        reset = self.engine.recast_slice(self.repo, rid, "one")
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, staged["staged_ref"]))
        after = self.repo_state.run(rid)
        self.assertEqual(before["request"], after["request"])
        for field in ("recovery", "rounds", "attempts_used"):
            self.assertEqual(item[field], after["slices"]["one"][field])
        self.engine.settle_context_leases(self.unexpected_worker)

    def test_escalated_candidate_reverifies_under_new_lease_with_absorbed_sibling(self):
        def worker(request):
            return complete(request)

        one, two = self.submit("recover", spec("one"), {**spec("two"), "verify_cmd": "exit 1"}).tickets
        run_id = one.run_id
        self.job(one.lease_id)
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, run_id, "one")
        self.engine = WorktreeOccEngine(worker)
        original = self.job(two.lease_id)
        self.assertEqual(self.wait(two.lease_id)["state"], "ESCALATED")
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.assertFalse(self.engine.reverify_slice(self.repo, run_id, "two")["ok"])
        self.engine.update_spec(self.repo, run_id, "two", patch={"verify_cmd": DEFAULT_VERIFY_CMD})
        other, = self.submit("other", spec("two")).tickets
        self.check_error("SCOPE_CONFLICT", self.engine.reverify_slice, self.repo, run_id, "two")
        self.abort(other.lease_id, lambda _: StopConfirmation(True))
        verified = self.engine.reverify_slice(self.repo, run_id, "two", auto_stage=True)
        self.assertEqual(verified["staged_oid"], original["pinned_oid"])
        self.assertNotEqual(verified["lease_id"], two.lease_id)
        self.assertGreater(verified["generation"], two.generation)
        self.assertEqual(self.repo_state.run(run_id)["slices"]["two"]["attempts_used"], 1)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.land_batch(self.repo, run_id)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.assertTrue(self.engine.land_batch(self.repo, run_id)["advanced"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        self.assertTrue(all((self.child / f"src/{sid}.txt").is_file() for sid in ("one", "two")))

    def test_merge_conflict_preserves_candidate_for_same_session_rebase_and_publication(self):
        def worker(request):
            if request.session_id:
                self.assertEqual(request.session_id, "original")
                conflict, = json.loads(request.prompt)["rebase_conflicts"]
                self.assertEqual((conflict["target"], conflict["candidate"]), ("target\n", "candidate\n"))
                content = b"resolved\n"
            else:
                content = b"candidate\n"
            return complete(request, "base.txt", session_id="original", contents={"base.txt": content.decode()})

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("conflict", spec("one", "base.txt")).tickets
        key, run_id = ticket.lease_id, ticket.run_id
        original = self.job(key)
        (self.child / "base.txt").write_text("target\n")
        commit_paths(self.child, "Concurrent change", "base.txt")
        replay = _landing._replay

        def advance_before_replay(*args):
            command(self.child, "commit", "--allow-empty", "-m", "New tip")
            return replay(*args)

        with patch.object(_landing, "_replay", side_effect=advance_before_replay):
            self.check_error("BRANCH_CAS_FAILED", self.wait, key)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].state, "SUBMITTED")
        conflict = self.wait(key)
        self.assertEqual((conflict["state"], conflict["reason"]), ("ESCALATED", "BATCH_CONFLICT"))
        self.assertEqual(conflict["candidate_oid"], original["pinned_oid"])
        result = self.engine.run_slice(self.repo, run_id, "one", rebase_target=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertNotEqual(result["lease_id"], key)
        self.assertTrue(self.engine.land_batch(self.repo, run_id)["advanced"])
        self.assertEqual((self.child / "base.txt").read_text(), "resolved\n")

    def test_failed_merged_verification_allows_continuation_but_pins_still_apply(self):
        ticket, = self.submit("verify", spec("one", pins=["base.txt"])).tickets
        key, run_id = ticket.lease_id, ticket.run_id
        self.job(key)
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(key)["state"], "ESCALATED")
        result = self.engine.run_slice(self.repo, run_id, "one", continue_turn=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertGreater(result["generation"], ticket.generation)
        self.assertNotEqual(result["lease_id"], key)
        (self.child / "base.txt").write_text("drift")
        commit_paths(self.child, "Pin changed", "base.txt")
        self.check_error("API_PIN_DRIFT", self.engine.land_batch, self.repo, run_id)

    def test_absorb_group_wal_recovers_after_advance_and_restores_siblings_on_abort(self):
        one, two = self.submit("wal-abort", spec("one"), spec("two")).tickets
        self.job(one.lease_id)
        self.job(two.lease_id)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(one.lease_id)
        state = self.repo_state
        pending = state.run(one.run_id)
        self.assertEqual(pending["pending_f3_landing"]["mode"], "absorb_group")
        anchor = pending["pending_f3_landing"]["anchor_lease"]
        self.assertEqual((anchor["lease_id"], anchor["state"]), (one.lease_id, "SUBMITTED"))
        slot = pending["slices"]["one"]["lease"]
        self.assertEqual(slot, {**anchor, "state": "UNKNOWN", "detail": "",
                                "pool_instance_id": f"publishing-{one.run_id}"})
        self.assertEqual([r["lease_id"] for r in pending["publication_leases"]], [two.lease_id])
        self.assertNotIn("lease", pending["slices"]["two"])
        self.assertTrue(pending["slices"]["two"]["claimed"])
        self.check_error("LEASE_REQUIRED", self.engine.update_spec, self.repo, one.run_id, "two",
                         patch={"intent": "Change during publication"})
        self.assertEqual(state.run(one.run_id), pending)
        self.assertCountEqual([(r.lease_id, r.state) for r in self.engine.open_leases(self.repo, "delivery")],
                              [(one.lease_id, "SUBMITTED"), (two.lease_id, "SUBMITTED")])
        journals, found = _lease_state.pending_leases(state, pending["target_ref"], pending["instance_id"], ())
        self.assertEqual(journals, [one.run_id])
        self.assertEqual([(r.lease_id, r.state) for r in found],
                         [(one.lease_id, "SUBMITTED"), (two.lease_id, "SUBMITTED")])
        for change in ({"state": "ABORTED"}, {"lease_id": two.lease_id}):
            with patch.dict(slot, change):
                self.check_error("LEASE_MISMATCH", _landing.restore_group, pending)
        with patch.dict(pending["slices"]["two"], {"recovery": pending["publication_leases"][0]}):
            self.assertRaises(BbxError, _lease_state.require_manual_publication, pending)
        self.check_error("LEASE_REQUIRED", self.engine.land_batch, self.repo, one.run_id)
        aborted = self.abort(one.lease_id)
        self.assertEqual(aborted["state"], "ABORTED")
        self.assertEqual(_git.head(self.child), self.base)
        restored = state.run(one.run_id)
        self.assertIsNone(restored["pending_f3_landing"])
        self.assertNotIn("publication_leases", restored)
        self.assertEqual(restored["slices"]["two"]["lease"]["state"], "SUBMITTED")
        self.assertEqual(self.wait(two.lease_id)["state"], "ABSORBED")

        three, four = self.submit("wal-finish", spec("three"), spec("four")).tickets
        self.job(three.lease_id)
        self.job(four.lease_id)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(three.lease_id)
        tip = _git.head(self.child)
        self.check_error("LEASE_REQUIRED", self.engine.land_batch, self.repo, three.run_id)
        with (patch.object(_git, "advance", side_effect=AssertionError("second publication")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("second verify"))):
            settled = self.wait(three.lease_id)
            self.assertEqual(settled["state"], "ABSORBED")
            self.assertEqual(settled["group_lease_ids"], [three.lease_id, four.lease_id])
            self.assertEqual(settled["group_landed_oid"], tip)
            self.assertEqual(self.wait(four.lease_id)["state"], "ABSORBED")
        self.assertNotIn("anchor_lease", state.run(three.run_id)["landed"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def _failing_prefix(self, size):
        suffix = f"bad{size}"
        prefix = [dict(spec(f"good{size}{index}"), verify_cmd=f"test ! -f src/{suffix}.txt")
                  for index in range(size)]
        tickets = self.submit(f"prefix-{size}", *prefix,
                              dict(spec(suffix), verify_cmd=f"test -f src/{suffix}.txt")).tickets
        for ticket in tickets:
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        return tickets[:-1], tickets[-1]

    def test_wait_failed_ticket_recovers_published_single_and_group_prefix_once(self):
        for size in (1, 2):
            with self.subTest(size=size):
                prefix, failed = self._failing_prefix(size)
                with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                    self.wait(failed.lease_id)
                tip = _git.head(self.child)
                pending = self.repo_state.run(failed.run_id)
                self.assertIsNone(pending["pending_landing"])
                journal = pending["pending_f3_landing"]
                self.assertEqual(journal["mode"], "absorb_group")
                self.assertEqual(journal["lease_ids"], [t.lease_id for t in prefix])
                self.assertEqual(set(journal["group_verifies"]), {t.slice_id for t in prefix})
                anchor = journal["anchor_lease"]
                self.assertEqual((anchor["lease_id"], anchor["state"]), (prefix[0].lease_id, "SUBMITTED"))
                slot = pending["slices"][prefix[0].slice_id]["lease"]
                self.assertEqual((slot["lease_id"], slot["state"]), (prefix[0].lease_id, "UNKNOWN"))
                self.assertEqual([r["lease_id"] for r in pending["publication_leases"]],
                                 [*journal["lease_ids"][1:], failed.lease_id])
                evidence = journal["first_failure"]
                self.assertEqual(evidence["lease_id"], failed.lease_id)
                self.assertEqual(evidence["failure_attribution"]["failure_class"], "multi_candidate_interaction")
                self.assertNotIn("lease", pending["slices"][failed.slice_id])
                self.assertEqual(pending["publication_leases"][-1]["state"], "SUBMITTED")
                with (patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS")),
                      patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification"))):
                    receipt = self.wait(failed.lease_id)
                    self.assertEqual(receipt["lease_id"], failed.lease_id)
                    self.assertEqual(receipt["state"], "ESCALATED")
                    self.assertEqual(receipt["failure_attribution"], evidence["failure_attribution"])
                    self.assertEqual(receipt["join_verify"], evidence["join_verify"])
                    self.assertEqual(self.wait(failed.lease_id), receipt)
                    for member in prefix:
                        self.assertEqual(self.wait()["lease_id"], member.lease_id)
                self.assertEqual(_git.head(self.child), tip)
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
                settled = self.repo_state.run(failed.run_id)
                self.assertIsNone(settled["pending_landing"])
                self.assertIsNone(settled["pending_f3_landing"])
                self.assertNotIn("publication_leases", settled)
                self.assertNotIn("anchor_lease", settled["partial_landed"])

    def test_legacy_group_with_independently_aborted_failure_releases_published_prefix(self):
        prefix, failed = self._failing_prefix(2)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(failed.lease_id)
        state = self.repo_state
        with state.policy_lock(), state.run_lock(failed.run_id):
            run = state.run(failed.run_id)
            anchor = run["pending_f3_landing"].pop("anchor_lease")
            del run["slices"][anchor["slice_id"]]["lease"]
            run["publication_leases"].insert(0, anchor)
            row = run["publication_leases"].pop()
            _lease_state.transition(row, "ABORTED", "withdrawn")
            run["slices"][failed.slice_id]["lease"] = row
            _lease_state.save_run(state, run)
        with (patch.object(_git, "advance", side_effect=AssertionError("duplicate publication")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification"))):
            for member in prefix:
                self.assertEqual(self.wait(member.lease_id)["state"], "ABSORBED")
        settled = state.run(failed.run_id)
        self.assertEqual(settled["slices"][failed.slice_id]["lease"]["state"], "ABORTED")
        self.assertNotIn("first_failure", settled["partial_landed"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_abort_failed_ticket_cancels_unpublished_group_without_promoting_evidence(self):
        prefix, failed = self._failing_prefix(2)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(failed.lease_id)
        self.assertEqual(self.abort(failed.lease_id)["state"], "ABORTED")
        run = self.repo_state.run(failed.run_id)
        self.assertIsNone(run["pending_f3_landing"])
        self.assertEqual(_git.head(self.child), self.base)
        self.assertNotIn("failure_attribution", run["slices"][failed.slice_id]["rounds"][-1])
        for member in prefix:
            item = run["slices"][member.slice_id]
            self.assertEqual(item["lease"]["state"], "SUBMITTED")
            self.assertNotIn("join_verify", item["rounds"][-1])
        self.assertEqual(self.wait(prefix[0].lease_id)["group_lease_ids"], [t.lease_id for t in prefix])

    def test_abort_prefix_after_publication_preserves_unreported_failure(self):
        prefix, failed = self._failing_prefix(2)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(failed.lease_id)
        self.assertEqual(self.abort(prefix[0].lease_id)["state"], "ABSORBED")
        with patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification")):
            receipt = self.wait(failed.lease_id)
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertEqual(receipt["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_absorb_group_abort_after_advance_settles_all_members(self):
        one, two = self.submit("wal-abort-adv", spec("one"), spec("two")).tickets
        self.job(one.lease_id)
        self.job(two.lease_id)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(one.lease_id)
        tip = _git.head(self.child)
        self.assertEqual(self.abort(one.lease_id)["state"], "ABSORBED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        first_receipt = self.wait()
        self.assertEqual(first_receipt["group_landed_oid"], tip)
        self.assertEqual(self.wait()["landed_oid"], tip)

    def test_streaming_ready_slice_cannot_block_prior_unreported_receipts(self):
        one, two, three, four = self.submit("stream", *(spec(s) for s in ("one", "two", "three", "four"))).tickets
        for ticket in (one, two, three):
            self.job(ticket.lease_id)
        verify_many = _verify.verify_many
        arriving = [four]

        def finish_during_join(*args, **kwargs):
            if arriving:
                self.job(arriving.pop().lease_id)
            return verify_many(*args, **kwargs)

        with patch.object(_verify, "verify_many", side_effect=finish_during_join):
            receipt = self.wait(one.lease_id)
        self.assertEqual(receipt["group_lease_ids"], [one.lease_id, two.lease_id, three.lease_id])
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].state, "SUBMITTED")
        (self.child / "base.txt").write_text("dirty\n")
        with (patch.object(_landing, "_replay", side_effect=AssertionError("unexpected replay")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("unexpected check"))):
            self.assertEqual(self.wait()["lease_id"], two.lease_id)
            selected = self.engine.wait_any(self.repo, branch="delivery", timeout_sec=0,
                                            lease_ids=[four.lease_id, three.lease_id])
            self.assertEqual(selected["lease_id"], three.lease_id)
            self.assertEqual(selected["group_landed_oid"], receipt["group_landed_oid"])
        self.check_error("DIRTY_WORKTREE", self.wait, four.lease_id)
        self.abort(four.lease_id)

    def test_unreported_failure_precedes_ready_suffix_on_dirty_checkout(self):
        one, two, three = self.submit(
            "failure-first", dict(spec("one"), verify_cmd="test ! -f src/two.txt"),
            dict(spec("two"), verify_cmd="test -f src/two.txt"), spec("three"),
        ).tickets
        for ticket in (one, two, three):
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        items = self.repo_state.run(one.run_id)["slices"]
        self.assertEqual(items["two"]["lease"]["state"], "ESCALATED")
        self.assertIs(items["two"]["reported"], False)
        self.assertEqual(items["three"]["lease"]["state"], "SUBMITTED")
        (self.child / "base.txt").write_text("dirty\n")
        with (patch.object(_landing, "_replay", side_effect=AssertionError("unexpected replay")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("unexpected check"))):
            receipt = self.wait()
        self.assertEqual((receipt["lease_id"], receipt["state"]), (two.lease_id, "ESCALATED"))
        self.assertEqual(receipt["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.assertEqual(receipt["failure_attribution"], items["two"]["rounds"][-1]["failure_attribution"])
        self.check_error("DIRTY_WORKTREE", self.wait)
        self.abort(three.lease_id)

    def _drift_first_ready_slice(self, explicit):
        one, two = self.submit("drift-first", spec("one", pins=["base.txt"]), spec("two")).tickets
        for ticket in (one, two):
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        (self.child / "base.txt").write_text("drift\n")
        commit_paths(self.child, "Advance pinned input", "base.txt")
        first = self.wait(one.lease_id) if explicit else self.wait()
        self.assertEqual((first["lease_id"], first["state"], first["reason"]),
                         (one.lease_id, "ESCALATED", "API_PIN_DRIFT"))
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertEqual((self.child / "src/two.txt").read_text(), "two\n")
        items = self.repo_state.run(one.run_id)["slices"]
        self.assertIs(items["one"]["reported"], True)
        self.assertIs(items["two"]["reported"], False)
        self.assertEqual(items["two"]["lease"]["state"], "ABSORBED")
        with patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification")):
            self.assertEqual(self.wait()["lease_id"], two.lease_id)
            self.assertEqual(self.wait(one.lease_id), first)
        self.assertEqual(self.wait()["pending"], [])

    def test_unfiltered_wait_publishes_healthy_peer_before_reporting_first_drift(self):
        self._drift_first_ready_slice(False)

    def test_explicit_wait_for_drift_publishes_healthy_peer(self):
        self._drift_first_ready_slice(True)

    def test_drift_during_join_rebuilds_group_without_reporting_peer(self):
        one, two = self.submit("drift-recheck", spec("one", pins=["base.txt"]), spec("two")).tickets
        for ticket in (one, two):
            self.job(ticket.lease_id)
        verify_many = _verify.verify_many
        changed = False

        def advance_during_join(*args, **kwargs):
            nonlocal changed
            result = verify_many(*args, **kwargs)
            if not changed:
                changed = True
                (self.child / "base.txt").write_text("new input\n")
                commit_paths(self.child, "Change pin during verification", "base.txt")
            return result

        with patch.object(_verify, "verify_many", side_effect=advance_during_join):
            receipt = self.wait(one.lease_id)
        self.assertEqual(receipt["reason"], "API_PIN_DRIFT")
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertTrue((self.child / "src/two.txt").exists())
        self.assertEqual(self.wait()["lease_id"], two.lease_id)
        self.assertEqual(self.wait()["pending"], [])

    def test_concurrent_waiters_claim_distinct_remaining_group_receipts(self):
        one, two, three = self.submit("claim-group", spec("one"), spec("two"), spec("three")).tickets
        for ticket in (one, two, three):
            self.job(ticket.lease_id)
        self.assertEqual(self.wait()["lease_id"], one.lease_id)
        scanned = Barrier(2, timeout=10)

        def scan_together(*args, **kwargs):
            journals, found = _lease_state.pending_leases(*args, **kwargs)
            if found and found[0].lease_id == two.lease_id:
                scanned.wait()
            return journals, found

        with (patch("boxes.worktree_occ._leases._pending_leases", side_effect=scan_together),
              ThreadPoolExecutor(max_workers=2) as pool):
            waits = [pool.submit(self.wait) for _ in range(2)]
            receipts = [future.result() for future in waits]
        self.assertCountEqual([r["lease_id"] for r in receipts], [two.lease_id, three.lease_id])
        self.assertEqual(self.wait()["pending"], [])
        for receipt in receipts:
            self.assertEqual(self.wait(receipt["lease_id"]), receipt)

    def test_unfiltered_wait_rescans_when_submitted_ticket_was_claimed_after_scan(self):
        one, two = self.submit("claim-submitted", spec("one"), spec("two")).tickets
        for ticket in (one, two):
            self.job(ticket.lease_id)
        competing = []

        def settle_after_scan(*args, **kwargs):
            result = _lease_state.pending_leases(*args, **kwargs)
            if not competing:
                competing.append(one.lease_id)
                self.assertEqual(self.wait()["lease_id"], one.lease_id)
            return result

        with patch("boxes.worktree_occ._leases._pending_leases", side_effect=settle_after_scan):
            self.assertEqual(self.wait()["lease_id"], two.lease_id)
        self.assertEqual(self.wait()["pending"], [])

    def test_single_receipt_keeps_its_group_head_and_new_submit_retires_unreported_members(self):
        one, two, three, four = self.submit(
            "single-head", spec("one"), spec("two"), spec("three"), spec("four"),
        ).tickets
        self.job(one.lease_id)
        first = self.wait(one.lease_id)
        first_head = _git.head(self.child)
        self.assertEqual(first["group_lease_ids"], [one.lease_id])
        self.assertEqual(first["group_landed_oid"], first_head)
        self.assertEqual(first["landed_oid"], first_head)
        self.assertEqual(self.wait(one.lease_id), first)
        for ticket in (two, three, four):
            self.job(ticket.lease_id)
        group = self.wait(two.lease_id)
        self.assertEqual(group["group_lease_ids"], [two.lease_id, three.lease_id, four.lease_id])
        self.assertNotEqual(group["group_landed_oid"], first_head)
        self.assertEqual(self.wait(one.lease_id), first)
        self.assertEqual(self.wait()["lease_id"], three.lease_id)
        items = self.repo_state.run(one.run_id)["slices"]
        self.assertIs(items["two"]["reported"], True)
        self.assertIs(items["four"]["reported"], False)
        new, = self.submit("group-two", spec("five")).tickets
        self.assertIs(self.repo_state.run(one.run_id)["slices"]["four"]["reported"], True)
        self.assertEqual(self.wait(), {"ok": True, "timed_out": True, "pending": [new.lease_id]})
        self.abort(new.lease_id)

    def test_unfiltered_wait_skips_delivered_single_ticket_without_reported_field(self):
        one, two = self.submit("single-upgrade", spec("one"), spec("two")).tickets
        self.job(one.lease_id)
        first = self.wait(one.lease_id)
        state = self.repo_state
        with state.policy_lock(), state.run_lock(one.run_id):
            run = state.run(one.run_id)
            del run["slices"]["one"]["reported"]
            _lease_state.save_run(state, run)
        self.job(two.lease_id)
        self.assertEqual(self.wait()["lease_id"], two.lease_id)
        self.assertEqual(self.wait(one.lease_id), first)
        self.assertEqual(self.wait()["pending"], [])

    def test_absorb_group_conflict_truncates_prefix_and_escalates_conflicting_slice(self):
        one, two, three = self.submit(
            "conflict-group", spec("one"), spec("two"), spec("three"),
        ).tickets
        for ticket in (one, two, three):
            self.job(ticket.lease_id)
        (self.child / "src").mkdir(exist_ok=True)
        (self.child / "src/two.txt").write_text("concurrent\n")
        commit_paths(self.child, "Concurrent two edit", "src/two.txt")
        first = self.wait(one.lease_id)
        self.assertEqual(first["state"], "ABSORBED")
        self.assertEqual((self.child / "src/one.txt").read_text(), "one\n")
        second = self.wait(two.lease_id)
        self.assertEqual((second["state"], second["reason"]), ("ESCALATED", "BATCH_CONFLICT"))
        third = self.wait(three.lease_id)
        self.assertEqual(third["state"], "ABSORBED")
        self.assertEqual((self.child / "src/three.txt").read_text(), "three\n")
