"""Lease admission, detached host handoff and compare-and-swap publication."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import os
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _candidate_tree, _git
from boxes.worktree_occ._state import file_lock
from contracts.runner_contract import PoolBinding, StopConfirmation, TurnResult
from contracts.worktree_contract import BranchContract, WorkerEvents
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths
from vocab import BbxError


def spec(sid, pattern=None, pins=()):
    return {"slice_id": sid, "scope": {"allowed": [pattern or f"src/{sid}.txt"]},
            "intent": "Write one file", "read_pins": pins, "verify_cmd": DEFAULT_VERIFY_CMD}


class LeaseKernelExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.launched = []
        self.engine = WorktreeOccEngine(self.edit_worker, job_launcher=self.launch)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        self.child = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt

    def launch(self, repo, ticket):
        self.launched.append(asdict(ticket))
        return os.getpid()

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

    def test_concurrent_replay_is_atomic_for_the_whole_batch(self):
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.submit, "same", spec("one"), spec("two")) for _ in range(2)]
            a, b = [future.result(timeout=5) for future in futures]
        self.assertEqual(a, b)
        self.assertEqual(a["tickets"], self.launched)
        self.assertEqual(len(self.launched), 2)
        self.assertTrue(self.wait()["timed_out"])
        self.check_error("REQUEST_CONFLICT", self.submit, "same", spec("one"))
        self.check_error("SCOPE_CONFLICT", self.submit, "bad", spec("x", "SRC/**"))
        self.check_error("SCOPE_CONFLICT", self.submit, "bad", spec("a", "lib/é/**"), spec("b", "LIB/é/new"))
        self.assertEqual(len(self.engine.open_leases(self.repo, "delivery")), 2)

    def test_host_exports_once_wait_rechecks_manifest_and_merged_tree_without_locks(self):
        batch = self.submit("batch", spec("one"), spec("two"))
        first, second = [t["lease_id"] for t in batch["tickets"]]
        with patch.object(_candidate_tree, "export", wraps=_candidate_tree.export) as export:
            with self.verifier(side_effect=AssertionError("host verifies")):
                for key in (first, second):
                    self.engine.run_lease_job(self.repo, key)
                    self.check_error("LEASE_MISMATCH", self.engine.run_lease_job, self.repo, key)
            self.engine = WorktreeOccEngine(self.unexpected_worker)
            state = self.repo_state
            run = state.run(batch["run_id"])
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
        ticket, = self.submit("pins", spec("one", pins=["base.txt"]))["tickets"]
        key = ticket["lease_id"]
        self.engine.run_lease_job(self.repo, key)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].read_pins[0].blob_oid,
                         _git.line(self.repo, "rev-parse", "HEAD:base.txt"))
        state = self.repo_state
        run = state.run(ticket["run_id"])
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
        ticket, = self.submit("race", spec("one"))["tickets"]
        key = ticket["lease_id"]
        self.engine.run_lease_job(self.repo, key)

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
        ticket, = self.submit("stop", spec("one", "src/**"))["tickets"]
        key = ticket["lease_id"]
        self.engine.bind_lease(self.repo, PoolBinding("pool", "thread", "turn", key, ticket["generation"]))
        self.assertEqual(self.abort(key)["state"], "UNKNOWN")
        wrong = StopConfirmation(True, pool_instance_id="pool", thread_id="thread", turn_id="other")
        self.assertFalse(self.abort(key, lambda _: wrong)["ok"])
        self.check_error("SCOPE_CONFLICT", self.submit, "blocked", spec("two", "src/NEW.py"))

        def confirm(binding):
            self.assertEqual(binding["request_id"], "stop")
            self.assertEqual(binding["lease_id"], key)
            self.assertEqual(binding["generation"], ticket["generation"])
            return replace(wrong, turn_id="turn")

        self.assertEqual(self.abort(key, confirm)["state"], "ABORTED")
        self.check_error("LEASE_MISMATCH", self.engine.run_lease_job, self.repo, key)
        self.submit("blocked", spec("two", "src/NEW.py"))

    def test_review_archive_merge_and_recovery_verbs_are_fenced(self):
        self.init(self.engine, "manual")
        self.run_and_stage(self.engine, "manual")
        with self.engine.open_branch_review(self.repo, "delivery") as review:
            ticket, = self.submit("live", spec("one"))["tickets"]
            self.check_error("OPEN_LEASES", self.engine.commit_branch_review, self.repo, review,
                             {"verdict": "PASS", "intent_aligned": True}, agy_session_dir=str(self.root))
        with self.assertRaises(BbxError) as caught, self.engine.open_branch_review(self.repo, "delivery"):
            self.fail("reviewed an active branch")
        self.assertEqual(caught.exception.code, "OPEN_LEASES")
        self.check_error("OPEN_LEASES", self.engine.merge_main, self.repo, "delivery", self.base)
        run_id = ticket["run_id"]
        self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, run_id, "one")
        self.check_error("LEASE_REQUIRED", self.engine.land_batch, self.repo, run_id)
        self.check_error("LEASE_REQUIRED", self.engine.update_spec, self.repo, run_id, "one", patch={})
        self.check_error("SCOPE_CONFLICT", self.engine.land_batch, self.repo, "batch")

    def test_failed_launch_keeps_complete_tickets_and_blocks_unconfirmed_retry(self):
        observations = []

        def fail(repo, ticket):
            observations.append(len(self.engine.open_leases(repo, "delivery")))
            raise OSError("no host")

        self.engine = WorktreeOccEngine(self.unexpected_worker, job_launcher=fail)
        result = self.submit("lost", spec("one"), spec("two"))
        self.assertEqual(observations, [2, 2])
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.assertEqual(result, self.submit("lost", spec("one"), spec("two")))
        self.assertEqual([row.state for row in self.engine.open_leases(self.repo, "delivery")], ["UNKNOWN"] * 2)
        self.assertEqual(self.wait()["state"], "UNKNOWN")

    def test_job_scope_change_and_parallel_reservation_cover_unclaimed_jobs(self):
        self.engine.branch_configure(self.repo, "delivery", BranchContract(max_parallel=2))
        a, b = self.submit("pair", spec("one"), spec("two"))["tickets"]
        self.check_error("BUDGET_PARALLEL_EXCEEDED", self.submit, "extra", spec("three"))
        self.check_error("SCOPE_CONFLICT", self.engine.update_spec, self.repo, a["run_id"], "one",
                         patch={"scope": {"allowed": ["src/TWO.txt"]}})
        self.engine.update_spec(self.repo, a["run_id"], "one", patch={"scope": {"allowed": ["other/**"]}})
        self.engine.run_lease_job(self.repo, a["lease_id"])
        self.assertEqual(self.wait(a["lease_id"])["detail"], "GIT_FENCE_DENY")
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].lease_id, b["lease_id"])

    def test_shared_pool_exit_parks_bound_jobs_and_fences_late_host(self):
        def worker(request):
            self.assertEqual((request.lease_id, request.generation), (a["lease_id"], a["generation"]))
            self.assertEqual(request.budget.attempt_id, a["attempt_id"])
            return TurnResult(False, 75, session_id="one", pool_instance_id="shared", pool_exited=True)

        self.engine = WorktreeOccEngine(worker, job_launcher=self.launch)
        a, b, c = self.submit("pool", spec("one"), spec("two"), spec("three"))["tickets"]
        for ticket in (a, b, c):
            self.engine.bind_lease(self.repo, PoolBinding(
                "other" if ticket is c else "shared", ticket["slice_id"], None,
                ticket["lease_id"], ticket["generation"],
            ))
        self.engine.run_lease_job(self.repo, a["lease_id"])
        self.assertEqual({row.slice_id: row.state for row in self.engine.open_leases(self.repo, "delivery")},
                         {"one": "UNKNOWN", "two": "UNKNOWN", "three": "ACTIVE"})
        self.check_error("LEASE_MISMATCH", self.engine.run_lease_job, self.repo, b["lease_id"])

    def test_preflight_is_charged_once_and_failure_prevents_launch(self):
        charges = []

        def reserve(repo, key):
            charges.append(key)
            return "event" if len(charges) > 1 else ""

        events = WorkerEvents(reserve, lambda *args: "finished")
        self.engine = WorktreeOccEngine(self.edit_worker, job_launcher=self.launch, worker_events=events)
        self.check_error("LEDGER_WRITE_FAILED", self.submit, "denied", spec("one"))
        self.assertEqual(self.launched, [])
        receipt = self.submit("accepted", spec("one"))
        ticket, = receipt["tickets"]
        self.assertEqual(charges[-1], ticket["attempt_id"])
        self.assertEqual(self.submit("accepted", spec("one")), receipt)
        self.engine.run_lease_job(self.repo, ticket["lease_id"])
        self.assertEqual(len(charges), 2)

    def test_abort_inside_unlocked_verify_rejects_late_publication(self):
        ticket, = self.submit("abort", spec("one"))["tickets"]
        key = ticket["lease_id"]
        self.engine.run_lease_job(self.repo, key)

        def abort(*args):
            self.assertTrue(self.abort(key)["ok"])
            return 0

        with self.verifier(side_effect=abort):
            self.check_error("LEASE_MISMATCH", self.wait, key)
        self.assertEqual(_git.head(self.child), self.base)

    def test_two_waiters_cannot_overwrite_a_concurrent_publication(self):
        a, b = (self.submit(sid, spec(sid))["tickets"][0]["lease_id"] for sid in ("one", "two"))
        for key in (a, b):
            self.engine.run_lease_job(self.repo, key)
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
        def interrupted(repo, ticket):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(self.unexpected_worker, job_launcher=interrupted)
        with self.assertRaises(KeyboardInterrupt):
            self.submit("crash", spec("one"), spec("two"))
        self.engine = WorktreeOccEngine(self.unexpected_worker, job_launcher=self.launch)
        replay = self.submit("crash", spec("one"), spec("two"))
        self.assertEqual(self.launched, [])
        self.assertEqual(len(replay["tickets"]), 2)
        self.assertEqual([row.state for row in self.engine.open_leases(self.repo, "delivery")], ["UNKNOWN"] * 2)

    def test_changed_binding_cannot_authorize_a_host_or_stop(self):
        ticket, = self.submit("original", spec("one"))["tickets"]
        state = self.repo_state
        run = state.run(ticket["run_id"])
        run["slices"]["one"]["lease"]["request_id"] = "wrong"
        state.save_run(run)
        self.check_error("LEASE_MISMATCH", self.engine.run_lease_job, self.repo, ticket["lease_id"])
        self.check_error("LEASE_MISMATCH", self.abort, ticket["lease_id"], lambda _: StopConfirmation(True))
