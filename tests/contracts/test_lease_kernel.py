"""Lease admission, detached host handoff and compare-and-swap publication."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
import os
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from assembly import bbx_job_host
from boxes.worktree_occ import (
    WorktreeOccEngine, _budget, _candidate_tree, _delivery, _git, _jj_backend, _lease_state, _state,
)
from boxes.worktree_occ._state import State, file_lock
from contracts.ports.ledger_contract import FactLedgerPort
from contracts.ports.runner_contract import PoolBinding, StopConfirmation, TurnResult
from contracts.ports.worktree_contract import POLICY_LOCK_FILE, BranchContract, WorkerEvents
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths, complete
from vocab import BbxError


def spec(sid, pattern=None, pins=()):
    return {"slice_id": sid, "scope": {"allowed": [pattern or f"src/{sid}.txt"]},
            "intent": "Write one file", "read_pins": pins, "verify_cmd": DEFAULT_VERIFY_CMD}


class _LeaseKernelBase(OccTestBase):
    def setUp(self):
        super().setUp()
        self.runtime = SimpleNamespace(config_dir=self.root, log_dir=self.root)
        self.engine = WorktreeOccEngine(self.edit_worker)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        self.child = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt

    def job(self, key, generation=1):
        return self.engine.run_job(self.repo, lease_id=key, generation=generation)

    def submit(self, key, *slices):
        return self.engine.submit(self.repo, branch="delivery", request_id=key, slices=slices)

    def wait(self, *keys):
        return self.engine.wait_any(self.repo, branch="delivery", lease_ids=keys, timeout_sec=0)

    def abort(self, key, callback=None):
        return self.engine.abort_lease(self.repo, branch="delivery", lease_id=key, confirm_stopped=callback)

    def check_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(BbxError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)


class LeaseAdmissionExam(_LeaseKernelBase):
    @patch.object(_jj_backend, "require_version")
    def test_large_delegations_keep_independent_scope_limits(self, _version):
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

    @patch.object(_jj_backend, "require_version")
    def test_scope_limits_apply_per_lease_in_either_batch_order(self, _version):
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
        with patch.object(_jj_backend, "require_version"):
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
        with patch.object(_jj_backend, "require_version"):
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

    def test_concurrent_replay_is_atomic_for_the_whole_batch(self):
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.submit, "same", spec("one"), spec("two")) for _ in range(2)]
            a, b = [future.result(timeout=5) for future in futures]
        self.assertEqual({a.replayed, b.replayed}, {True, False})
        self.assertEqual(a, replace(b, replayed=a.replayed))
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            for receipt in (a, b):
                bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual([call.args[0][-2:] for call in spawn.call_args_list],
                         [[ticket.lease_id, str(ticket.generation)] for ticket in a.tickets])
        self.assertTrue(self.wait()["timed_out"])
        self.check_error("REQUEST_CONFLICT", self.submit, "same", spec("one"))
        self.check_error("SCOPE_CONFLICT", self.submit, "bad", spec("x", "SRC/**"))
        self.check_error("SCOPE_CONFLICT", self.submit, "bad", spec("a", "lib/é/**"), spec("b", "LIB/é/new"))
        self.assertEqual(len(self.engine.open_leases(self.repo, "delivery")), 2)

    def test_index_failure_warns_without_reissuing_or_relaunching_tickets(self):
        write = _state.write_json

        def fail_index(path, data):
            if path.parent.name == "leases":
                raise PermissionError("private index path")
            write(path, data)

        with patch.object(_state, "write_json", side_effect=fail_index):
            first = self.submit("readonly", spec("one"))
            replay = self.submit("readonly", spec("one"))
        self.assertTrue(first.ok)
        self.assertIs(first.replayed, False)
        self.assertEqual(first.lease_index_warning, "PermissionError")
        self.assertEqual(replay, replace(first, replayed=True))
        [ticket] = first.tickets
        self.assertEqual(ticket.state, "ACTIVE")
        saved = self.repo_state.run(first.run_id)["request"]["receipt"]
        self.assertEqual(saved["tickets"], [asdict(ticket)])
        self.assertNotIn("lease_index_warning", saved)
        self.check_error("SCOPE_CONFLICT", self.submit, "overlap", spec("one"))
        recovered = self.submit("readonly", spec("one"))
        self.assertEqual(recovered, replace(replay, lease_index_warning=None))
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            for receipt in (first, replay, recovered):
                bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
        spawn.assert_called_once()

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
            with self.verifier(side_effect=AssertionError("host verifies")):
                for key in (first, second):
                    self.job(key)
                    self.check_error("LEASE_MISMATCH", self.job, key)
            self.engine = WorktreeOccEngine(self.unexpected_worker)
            state = self.repo_state
            run = state.run(batch.run_id)
            (Path(run["slices"]["one"]["wt_real"]) / "src/one.txt").write_text("draft changed")
            self.assertEqual(self.wait(first)["state"], "ABSORBED")
            self.assertEqual((self.child / "src/one.txt").read_text(), "one\n")

            def verify(checkout, *args):
                with file_lock(state.root / ".policy.lock", blocking=False):
                    self.assertTrue((checkout / "src/one.txt").exists())
                    self.assertTrue((checkout / "src/two.txt").exists())
                return 0

            with self.verifier(side_effect=verify) as checks:
                self.assertEqual(self.wait(second)["state"], "ABSORBED")
                checks.assert_called_once()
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
        self.check_error("API_PIN_DRIFT", self.wait, key)
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertEqual(self.abort(key)["state"], "ABORTED")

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
            self.assertEqual(self.wait(key)["state"], "ABSORBED")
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

    def test_failed_launch_keeps_complete_tickets_and_blocks_unconfirmed_retry(self):
        result = self.submit("lost", spec("one"), spec("two"))
        self.assertEqual(len(self.engine.open_leases(self.repo, "delivery")), 2)
        with patch.object(bbx_job_host.subprocess, "Popen", side_effect=OSError("no host")):
            self.check_error("JOB_HOST_START_FAILED", bbx_job_host.launch_jobs, self.runtime, self.repo, result)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.assertEqual(replace(result, replayed=True), self.submit("lost", spec("one"), spec("two")))
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual([row.state for row in self.engine.open_leases(self.repo, "delivery")], ["UNKNOWN"] * 2)
            self.assertEqual(self.wait()["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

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

    def test_launch_interrupted_after_registration_never_restarts_batch(self):
        result = self.submit("crash", spec("one"), spec("two"))
        with (patch.object(bbx_job_host.subprocess, "Popen", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            bbx_job_host.launch_jobs(self.runtime, self.repo, result)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        replay = self.submit("crash", spec("one"), spec("two"))
        self.assertIs(replay.replayed, True)
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            bbx_job_host.launch_jobs(self.runtime, self.repo, replay)
            spawn.assert_not_called()
        self.assertEqual(len(replay.tickets), 2)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual([row.state for row in self.engine.open_leases(self.repo, "delivery")], ["UNKNOWN"] * 2)

    def test_changed_binding_cannot_authorize_a_host_or_stop(self):
        ticket, = self.submit("original", spec("one")).tickets
        state = self.repo_state
        run = state.run(ticket.run_id)
        run["slices"]["one"]["lease"]["request_id"] = "wrong"
        state.save_run(run)
        self.check_error("LEASE_MISMATCH", self.job, ticket.lease_id)
        self.check_error("LEASE_MISMATCH", self.abort, ticket.lease_id, lambda _: StopConfirmation(True))

    def test_wait_allows_host_claim_after_submitter_exit(self):
        with patch.object(_jj_backend, "require_version"):
            ticket, = self.submit("handoff", spec("one")).tickets
        key = ticket.lease_id

        def claim(_delay):
            # Stop immediately after claim so the job outcome is independent of workspace setup.
            with patch.object(_jj_backend, "create_worker", side_effect=BbxError("job", "SETUP_FAILED")):
                self.check_error("SETUP_FAILED", self.job, key)

        with (patch.object(os, "kill", side_effect=ProcessLookupError),
              patch("boxes.worktree_occ._leases.sleep", side_effect=claim) as poll):
            self.assertEqual(self.wait(key)["state"], "UNKNOWN")
            result = self.engine.wait_any(self.repo, branch="delivery", lease_ids=[key], timeout_sec=5)
        self.assertEqual((result["state"], result["detail"]), ("ESCALATED", "SETUP_FAILED"))
        poll.assert_called_once()

    def test_wait_distinguishes_expired_handoff_from_lost_claimed_host(self):
        with patch.object(_jj_backend, "require_version"):
            ticket, = self.submit("lost", spec("one")).tickets
        key = ticket.lease_id

        def wait(timeout):
            return self.engine.wait_any(self.repo, branch="delivery", lease_ids=[key], timeout_sec=timeout)

        def lost_host(*args):
            with patch("boxes.worktree_occ._leases.sleep", side_effect=AssertionError("claimed host lost")):
                self.assertEqual(wait(5)["detail"], "JOB_HOST_LOST")
            raise BbxError("job", "INTERRUPTED")

        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(wait(0.01)["detail"], "JOB_HOST_LOST")
            with patch.object(_jj_backend, "create_worker", side_effect=lost_host):
                self.check_error("INTERRUPTED", self.job, key)
        self.assertEqual(self.wait(key)["state"], "UNKNOWN")


class LeaseWaitInstanceExam(_LeaseKernelBase):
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


class DelegatedLeaseExam(_LeaseKernelBase):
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
        with patch.object(_jj_backend, "require_version"):
            ticket, = self.engine.submit(self.repo, **request).tickets
            self.engine.abort_delegation(self.repo, branch=self.branch)
        self.engine.gc(self.repo, apply=True)
        held, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual(held.lease_id, ticket.lease_id)
        self.assertEqual(self.engine.status(self.repo)["total_runs"], 1)

    def failed_workspace(self):
        with patch.object(_jj_backend, "require_version"):
            ticket, = self.dispatch("workspace", spec("one")).tickets
        with patch.object(_jj_backend, "create_worker", side_effect=BbxError("worktree", "CREATE_FAILED")):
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

    def test_admission_shrink_and_late_job_fences(self):
        with patch.object(_jj_backend, "require_version"):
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
        with patch.object(_jj_backend, "require_version"):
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
        with patch.object(_jj_backend, "require_version"):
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


class LeaseRecoveryExam(_LeaseKernelBase):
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
        self.runtime.occ = self.engine
        self.runtime.ledger = Mock(spec=FactLedgerPort)
        with patch.object(bbx_job_host, "build_runtime", return_value=self.runtime):
            self.assertEqual(bbx_job_host.main([str(self.repo), key, str(ticket.generation)]), 0)
        self.runtime.ledger.append_event.assert_not_called()
        self.check_error("LEASE_MISMATCH", self.job, key)
        self.assertEqual(self.wait(key)["state"], "ABSORBED")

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
        with patch.object(_jj_backend, "create_worker", side_effect=BbxError("worktree", "CREATE_FAILED")):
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

        with (patch.object(_jj_backend, "create_worker", side_effect=before_workspace),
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

        with patch.object(_jj_backend, "inspect_worker", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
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

        with patch.object(_jj_backend, "inspect_worker", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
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
        self.assertTrue(self.abort(key, lambda _: replace(stale, turn_id="second"))["ok"])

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
        self.assertTrue(self.abort(key, lambda _: replace(stale, turn_id="second"))["ok"])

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

    def test_escalated_candidate_reverifies_under_new_lease_with_absorbed_sibling(self):
        def worker(request):
            self.edit(request)
            return complete(request, worker_state="blocked")

        one, two = self.submit("recover", spec("one"), {**spec("two"), "verify_cmd": "exit 1"}).tickets
        run_id = one.run_id
        self.job(one.lease_id)
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, run_id, "one")
        self.engine = WorktreeOccEngine(worker)
        original = self.job(two.lease_id)
        self.assertEqual(self.wait(two.lease_id)["state"], "ESCALATED")
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.check_error("NO_COMPLETED_CANDIDATE", self.engine.reverify_slice, self.repo, run_id, "two")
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
                self.assertEqual((Path(request.cwd) / "base.txt").read_text(), "target\n")
                self.assertIn("+candidate", (Path(request.cwd) / ".task-tmp/prior-slice.patch").read_text())
                content = b"resolved\n"
            else:
                content = b"candidate\n"
            self.write_content(request, "base.txt", content)
            return complete(request, "base.txt", session_id="original")

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("conflict", spec("one", "base.txt")).tickets
        key, run_id = ticket.lease_id, ticket.run_id
        original = self.job(key)
        (self.child / "base.txt").write_text("target\n")
        commit_paths(self.child, "Concurrent change", "base.txt")
        replay = _delivery._replay

        def advance_before_replay(*args):
            command(self.child, "commit", "--allow-empty", "-m", "New tip")
            return replay(*args)

        with patch.object(_delivery, "_replay", side_effect=advance_before_replay):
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
