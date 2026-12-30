"""Parallel rounds and preservation of staged work."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _group_bisect, _landing, _verify
from boxes.worktree_occ._worker import WORKER_HARNESS_INSTRUCTIONS
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract, VerifyResult
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccParallelRoundsExam(OccTestBase):
    def test_parallel_rounds_publish_and_fast_forward(self):
        barrier = Barrier(2, timeout=8)
        fenced = []

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            self.assertEqual(request.sandbox, "readonly")
            self.assertEqual(request.instructions, WORKER_HARNESS_INSTRUCTIONS)
            if sid == "one":
                self.assertEqual((request.model, request.effort), ("custom-worker-model", "high"))
            else:
                defaults = resolve_role_turn_policy("worker")
                self.assertEqual((request.model, request.effort), (defaults.model, defaults.effort))
            self.assertEqual(payload["context_refs"], ["base.txt"])
            barrier.wait()
            return complete(request)

        engine = WorktreeOccEngine(worker, git_fence=fenced.append)
        run = self.init(engine, "one", "two")
        for sid in run["planned_slices"]:
            engine.update_spec(self.repo, "batch", sid, patch={"scope": {"allowed": [f"src/{sid}.txt"]}})
        child = Path(run["child_wt"])
        _, state = _git.repository(child)
        self.assertEqual(state.common, self.repo / ".git")
        with state.run_lock("batch"), state.run_lock("batch"):
            self.assertEqual(engine.status(child, "batch")["run"]["base_sha"], self.base)
        with self.verifier(side_effect=self.verify_output), ThreadPoolExecutor(2) as threads:
            first = threads.submit(
                engine.run_slice, self.repo, "batch", "one", model="custom-worker-model", effort="high", auto_stage=True
            )
            second = threads.submit(engine.run_slice, child, "batch", "two", auto_stage=True)
            results = [future.result(timeout=20) for future in (first, second)]
        for result in results:
            self.assertTrue(result["staged"], result)
            self.assertEqual(command(self.repo, "rev-parse", result["staged_ref"]).stdout.strip(),
                             result["staged_oid"])
            self.assertEqual(fenced, [self.repo / ".git"])
        state_root = self.repo / ".git" / "bbx"
        state = self.repo_state
        for lock in (".policy.lock", state.lock_path("batch"), state.lock_path("batch", "one"),
                     state.lock_path("batch", "two")):
            self.assertTrue((state_root / lock).is_file())

        landed = engine.land_batch(child, "batch")
        self.assertEqual(landed, engine.land_batch(self.repo, "batch"))
        self.assertEqual(len(landed["commit_map"]), 2)
        self.assertEqual(command(child, "status", "--porcelain").stdout, "")
        self.assertTrue((child / "src/two.txt").is_file())
        self.assertFalse((self.repo / "src/two.txt").exists())
        self.approve_delivery(engine)
        merged = engine.merge_main(child, "feat/delivery", landed["landed_oid"], cleanup=True)
        self.assertEqual(merged.main_before, self.base)
        self.assertEqual(merged.main_after, landed["landed_oid"])
        self.assertEqual(merged.run_ids, ("batch",))
        self.assertEqual(json.loads(Path(merged.merge_record).read_bytes())["main_after"], landed["landed_oid"])
        self.assertTrue((self.repo / "src/one.txt").is_file())
        self.assertEqual(command(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse(child.exists())
        self.assertEqual(merged, engine.merge_main(self.repo, "feat/delivery", landed["landed_oid"]))
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_clones"], [])

    def test_parallel_jobs_isolate_worker_failure_and_reject_incomplete_batch(self):
        siblings = Barrier(2, timeout=12)

        def worker(request):
            siblings.wait()
            if parsed_prompt(request)["slice_id"] == "breaker":
                return TurnResult(False, 75, reason="TURN_LOOP_BREAKER")
            return self.edit_worker(request)

        engine = WorktreeOccEngine(worker)
        slices = [{"slice_id": sid, "intent": "Write a file", "scope": {"allowed": [f"src/{sid}.txt"]},
                   "verify_cmd": "test -f base.txt"} for sid in ("breaker", "sibling")]
        with self.assertRaises(BbxError) as error:
            engine.submit(self.repo, branch="delivery", request_id="bad",
                          slices=[*slices, {"slice_id": "broken", "scope": {"allowed": ["other"]}}])
        self.assertEqual(error.exception.code, "SPEC_INCOMPLETE")
        self.assertFalse(engine.open_leases(self.repo, "delivery"))
        receipt = engine.submit(self.repo, branch="delivery", request_id="parallel", slices=slices)
        tickets = receipt.tickets
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(engine.run_job, self.repo, lease_id=t.lease_id, generation=t.generation)
                    for t in tickets]
            self.assertEqual([job.result()["reason"] for job in jobs], ["TURN_LOOP_BREAKER", ""])
        for ticket, expected in zip(tickets, ("ESCALATED", "ABSORBED")):
            result = engine.wait_any(self.repo, branch="delivery", lease_ids=[ticket.lease_id], timeout_sec=0)
            self.assertEqual(result["state"], expected, result)

    def test_group_checkout_failure_does_not_blame_an_unstarted_command(self):
        (self.repo / "src/one.txt").write_text("one\n", encoding="utf-8")
        commit_paths(self.repo, "Candidate", "src/one.txt")
        source = _git.head(self.repo)
        self.assertTrue(_verify.verify(self.repo, source, DEFAULT_VERIFY_CMD).ok)
        command(self.repo, "checkout", "-b", "advanced", self.base)
        (self.repo / "unrelated.txt").write_text("unrelated\n", encoding="utf-8")
        commit_paths(self.repo, "Advance target", "unrelated.txt")
        advanced = _git.head(self.repo)
        command(self.repo, "cherry-pick", source)
        replayed = _git.head(self.repo)
        self.assertNotEqual(source, replayed)

        for tip, landed, executed_class in (
            (self.base, source, "nondeterministic_command"),
            (advanced, replayed, "interaction_failure"),
        ):
            with self.subTest(tip=tip):
                candidate = _group_bisect.GroupCandidate(
                    "one", "lease", source, "ref", DEFAULT_VERIFY_CMD, {}, landed, True,
                )
                with patch.object(_verify, "_checkout", side_effect=OSError("checkout unavailable")), \
                        self.verifier() as execute:
                    outcome = _group_bisect.evaluate_group(self.repo, self.base, tip, [], set(), [candidate])
                execute.assert_not_called()
                self.assertEqual(outcome.healthy, ())
                self.assertEqual(outcome.failed, candidate)
                self.assertIsNone(outcome.attribution)
                self.assertEqual(outcome.failed_result["reason"], "VERIFY_SETUP_FAILED")
                self.assertEqual(outcome.failed_result["output_tail"], "checkout unavailable")
                self.assertEqual(outcome.failed_result["command"], DEFAULT_VERIFY_CMD)

                with self.verifier(return_value=1) as execute:
                    outcome = _group_bisect.evaluate_group(self.repo, self.base, tip, [], set(), [candidate])
                execute.assert_called_once()
                self.assertEqual(outcome.failed_result["reason"], "VERIFY_NONZERO_EXIT")
                self.assertEqual(outcome.attribution["failure_class"], executed_class)

    def test_group_mixed_failure_preserves_first_command_without_attribution(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "joined", "ref", "a", {}, "joined", True)
        failed = VerifyResult(False, 1, "a", "command failed", "VERIFY_NONZERO_EXIT", False)
        for reason, code in (("VERIFY_SETUP_FAILED", 1), ("VERIFY_POSTCHECK_FAILED", 0),
                             ("VERIFY_EXECUTION_FAILED", 1)):
            with self.subTest(reason=reason):
                incomplete = VerifyResult(False, code, "b", "incomplete", reason, False)
                with patch.object(_verify, "verify_many", return_value={"b": incomplete, "a": failed}):
                    outcome = _group_bisect.evaluate_group(
                        self.repo, self.base, "tip", [("prior", "b")], set(), [candidate],
                    )
                self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(failed))
                self.assertIsNone(outcome.attribution)

    def test_group_mixed_prefix_checks_real_prior_failure_before_attribution(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "source", "ref", "c", {}, "joined", True)
        prior = [("prior-b", "b"), ("prior-a", "a")]
        for real, missing in (("a", "b"), ("b", "a")):
            for reason, code in (("VERIFY_SETUP_FAILED", 1), ("VERIFY_EXECUTION_FAILED", 1),
                                 ("VERIFY_POSTCHECK_FAILED", 0)):
                with self.subTest(real=real, reason=reason):
                    joined = {
                        missing: VerifyResult(False, code, missing, "incomplete", reason, False),
                        real: VerifyResult(False, 1, real, "joined", "VERIFY_NONZERO_EXIT", False),
                        "c": VerifyResult(True, 0, "c", "", "", False),
                    }
                    healthy = {cmd: VerifyResult(True, 0, cmd, "", "", False) for cmd in ("a", "b")}
                    broken = {**healthy, real: VerifyResult(False, 1, real, "broken", "VERIFY_NONZERO_EXIT", False)}
                    with (patch.object(_verify, "verify_many", side_effect=[joined, broken]) as verify,
                          self.assertRaises(BbxError) as error):
                        _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [candidate])
                    verify.assert_called_with(self.repo, "tip", ["a", "b"])
                    self.assertEqual(error.exception.code, "BASELINE_VERIFY_FAILED")
                    self.assertIn(f"tip {real}\nbroken", str(error.exception))
                    with patch.object(_verify, "verify_many", side_effect=[joined, healthy]):
                        outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [candidate])
                    self.assertIsNone(outcome.attribution)
                    self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(joined["a"]))

    def test_group_postcheck_nonzero_exit_triggers_baseline_without_blaming_candidate(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "source", "ref", "own", {}, "joined", True)
        prior = [("prior", "check")]
        joined_postcheck_fail = {
            "check": VerifyResult(False, 1, "check", "nonzero + log error", "VERIFY_POSTCHECK_FAILED", False),
            "own": VerifyResult(True, 0, "own", "", "", False),
        }
        for reason in ("VERIFY_NONZERO_EXIT", "VERIFY_POSTCHECK_FAILED"):
            with self.subTest(baseline_reason=reason):
                broken = {"check": VerifyResult(False, 1, "check", "broken tip", reason, False)}
                with (patch.object(_verify, "verify_many", side_effect=[joined_postcheck_fail, broken]) as verify,
                      self.assertRaises(BbxError) as error):
                    _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [candidate])
                verify.assert_called_with(self.repo, "tip", ["check"])
                self.assertEqual(error.exception.code, "BASELINE_VERIFY_FAILED")
                self.assertIn("tip check\nbroken tip", str(error.exception))
        healthy = {"check": VerifyResult(True, 0, "check", "", "", False)}
        with patch.object(_verify, "verify_many", side_effect=[joined_postcheck_fail, healthy]) as verify:
            outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [candidate])
        verify.assert_called_with(self.repo, "tip", ["check"])
        self.assertIsNone(outcome.attribution)
        self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(joined_postcheck_fail["check"]))
        tip_postcheck_fail = {"check": VerifyResult(False, 1, "check", "log error", "VERIFY_POSTCHECK_FAILED", False)}
        with patch.object(_verify, "verify_many", side_effect=[joined_postcheck_fail, tip_postcheck_fail]):
            outcome = _group_bisect.evaluate_group(
                self.repo, self.base, "tip", prior, {("tip", "check")}, [candidate],
            )
        self.assertIsNone(outcome.attribution)
        tip_zero_postcheck = {"check": VerifyResult(False, 0, "check", "log error", "VERIFY_POSTCHECK_FAILED", False)}
        with patch.object(_verify, "verify_many", side_effect=[joined_postcheck_fail, tip_zero_postcheck]):
            outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [candidate])
        self.assertIsNone(outcome.attribution)

    def test_multi_slice_group_uses_terminal_prior_failure_when_first_prefix_setup_fails(self):
        first = _group_bisect.GroupCandidate("one", "l1", "s1", "r1", "own1", {}, "t1", True)
        second = _group_bisect.GroupCandidate("two", "l2", "s2", "r2", "own2", {}, "t2", True)
        prior = [("prior", "check")]
        setup_t1 = {
            cmd: VerifyResult(False, 1, cmd, "t1 checkout", "VERIFY_SETUP_FAILED", False)
            for cmd in ("check", "own1")
        }
        for term_reason in ("VERIFY_NONZERO_EXIT", "VERIFY_POSTCHECK_FAILED"):
            terminal = {
                "check": VerifyResult(False, 1, "check", "terminal fail", term_reason, False),
                "own1": VerifyResult(True, 0, "own1", "", "", False),
                "own2": VerifyResult(True, 0, "own2", "", "", False),
            }
            broken_tip = {"check": VerifyResult(False, 1, "check", "broken tip", "VERIFY_NONZERO_EXIT", False)}
            with (self.subTest(term_reason=term_reason),
                  patch.object(_verify, "verify_many", side_effect=[terminal, setup_t1, broken_tip]) as verify,
                  self.assertRaises(BbxError) as error):
                _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [first, second])
            verify.assert_called_with(self.repo, "tip", ["check"])
            self.assertEqual(error.exception.code, "BASELINE_VERIFY_FAILED")
            self.assertIn("tip check\nbroken tip", str(error.exception))
            healthy_tip = {"check": VerifyResult(True, 0, "check", "", "", False)}
            with patch.object(_verify, "verify_many", side_effect=[terminal, setup_t1, healthy_tip]) as verify:
                outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [first, second])
            verify.assert_called_with(self.repo, "tip", ["check"])
            self.assertEqual(outcome.failed, first)
            self.assertIsNone(outcome.attribution)
            self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(setup_t1["check"]))
        setup_t2 = {
            cmd: VerifyResult(False, 1, cmd, "t2 checkout", "VERIFY_SETUP_FAILED", False)
            for cmd in ("check", "own1", "own2")
        }
        with patch.object(_verify, "verify_many", side_effect=[setup_t2, setup_t1]) as verify:
            outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", prior, set(), [first, second])
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(outcome.failed, first)
        self.assertIsNone(outcome.attribution)
        self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(setup_t1["check"]))

    def test_group_setup_only_skips_baseline_with_prior_obligations(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "source", "ref", "b", {}, "joined", True)
        joined = {cmd: VerifyResult(False, 1, cmd, "checkout", "VERIFY_SETUP_FAILED", False) for cmd in ("b", "a")}
        with patch.object(_verify, "verify_many", return_value=joined) as verify:
            outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", [("prior", "a")], set(), [candidate])
        verify.assert_called_once_with(self.repo, "joined", ["a", "b"])
        self.assertIsNone(outcome.attribution)
        self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(joined["a"]))

    def test_group_incomplete_execution_is_not_nondeterministic(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "source", "ref", "a", {}, "source", True)
        for reason, code in (("VERIFY_POSTCHECK_FAILED", 0), ("VERIFY_EXECUTION_FAILED", 1)):
            with self.subTest(reason=reason):
                incomplete = VerifyResult(False, code, "a", "incomplete", reason, False)
                with patch.object(_verify, "verify_many", return_value={"a": incomplete}):
                    outcome = _group_bisect.evaluate_group(self.repo, self.base, "tip", [], set(), [candidate])
                self.assertIsNone(outcome.attribution)
                self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(incomplete))

    def test_group_mixed_baseline_raises_for_real_failure_in_either_order(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "source", "ref", "a", {}, "joined", True)
        joined = {cmd: VerifyResult(False, 1, cmd, "joined", "VERIFY_NONZERO_EXIT", False) for cmd in ("a", "b")}
        for real, missing in (("a", "b"), ("b", "a")):
            with self.subTest(real=real):
                baseline = {
                    real: VerifyResult(False, 1, real, "baseline failed", "VERIFY_NONZERO_EXIT", False),
                    missing: VerifyResult(False, 1, missing, "checkout", "VERIFY_SETUP_FAILED", False),
                }
                with (patch.object(_verify, "verify_many", side_effect=[joined, baseline]),
                      self.assertRaises(BbxError) as error):
                    _group_bisect.evaluate_group(
                        self.repo, self.base, "tip", [("prior-b", "b"), ("prior-a", "a")], set(), [candidate],
                    )
                self.assertEqual(error.exception.code, "BASELINE_VERIFY_FAILED")
                self.assertIn(f"tip {real}\nbaseline failed", str(error.exception))

    def test_group_baseline_setup_failure_preserves_diagnostic(self):
        candidate = _group_bisect.GroupCandidate("one", "lease", "source", "ref", "check", {}, "joined", True)
        failed = VerifyResult(False, 1, "check", "failed", "VERIFY_NONZERO_EXIT", False)
        setup = VerifyResult(False, 1, "check", "baseline checkout", "VERIFY_SETUP_FAILED", False, setup_ms=17)
        with patch.object(_verify, "verify_many", side_effect=[{"check": failed}, {"check": setup}]):
            outcome = _group_bisect.evaluate_group(
                self.repo, self.base, "tip", [("prior", "check")], {("tip", "check")}, [candidate],
            )
        self.assertIsNone(outcome.attribution)
        self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(setup))

    def test_group_probe_setup_failure_cannot_establish_interaction(self):
        first = _group_bisect.GroupCandidate("one", "l1", "first", "r1", "a", {}, "first", True)
        second = _group_bisect.GroupCandidate("two", "l2", "solo", "r2", "b", {}, "joined", True)
        passed = VerifyResult(True, 0, "a", "", "", False)
        failed = VerifyResult(False, 1, "b", "joined failure", "VERIFY_NONZERO_EXIT", False)
        setup = VerifyResult(False, 1, "b", "probe checkout", "VERIFY_SETUP_FAILED", False, setup_ms=23)
        checks = [{"a": passed, "b": failed}, {"a": passed}, {"b": setup}]
        with patch.object(_verify, "verify_many", side_effect=checks), patch.object(_landing, "_replay", return_value="solo"):
            outcome = _group_bisect.evaluate_group(self.repo, self.base, self.base, [], set(), [first, second])
        self.assertEqual(outcome.healthy, (first,))
        self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(failed))
        self.assertEqual(outcome.attribution["failure_class"], "inconclusive_attribution")
        self.assertEqual(outcome.attribution["probe_failure"]["verify"], _group_bisect.verify_dict(setup))

    def test_group_probe_postcheck_failure_preserves_joined_failure(self):
        first = _group_bisect.GroupCandidate("one", "l1", "first", "r1", "a", {}, "first", True)
        second = _group_bisect.GroupCandidate("two", "l2", "solo", "r2", "b", {}, "joined", True)
        passed = VerifyResult(True, 0, "a", "", "", False)
        failed = VerifyResult(False, 1, "b", "joined failure", "VERIFY_NONZERO_EXIT", False)
        postcheck = VerifyResult(False, 0, "b", "probe evidence", "VERIFY_POSTCHECK_FAILED", False)
        checks = [{"a": passed, "b": failed}, {"a": passed}, {"b": postcheck}]
        with (patch.object(_verify, "verify_many", side_effect=checks),
              patch.object(_landing, "_replay", return_value="solo")):
            outcome = _group_bisect.evaluate_group(self.repo, self.base, self.base, [], set(), [first, second])
        self.assertEqual(outcome.healthy, (first,))
        self.assertEqual(outcome.failed_result, _group_bisect.verify_dict(failed))
        self.assertEqual(outcome.attribution["failure_class"], "inconclusive_attribution")
        self.assertEqual(outcome.attribution["probe_failure"]["verify"], _group_bisect.verify_dict(postcheck))

    def test_dirty_child_retries_landing_without_dispatch(self):
        calls = []

        def worker(request):
            calls.append(json.loads(request.prompt)["base_sha"])
            return complete(request)

        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract())
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        dirty = child / "untracked.txt"
        dirty.write_text("local change\n", encoding="utf-8")
        self.init(engine, "ready", run_id="dirty")
        staged = self.run_and_stage(engine, "ready", run_id="dirty")
        with self.assertRaises(BbxError) as failed:
            engine.land_batch(self.repo, "dirty", handoff=True)
        self.assertEqual(failed.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(str(failed.exception), str(child))
        self.assertEqual(_git.head(child), self.base)
        dirty.unlink()
        result = engine.land_batch(self.repo, "dirty", handoff=True)
        self.assertEqual(result["slice_heads"]["ready"], staged["staged_oid"])
        self.assertEqual(_git.head(child), result["landed_oid"])
        self.assertEqual(calls, [self.base])


if __name__ == "__main__":
    unittest.main()
