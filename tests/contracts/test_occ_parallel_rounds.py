"""Worktree OCC contracts for concurrent dispatch, races, and batch scorecards."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from boxes.worktree_occ._rounds import WORKER_HARNESS_INSTRUCTIONS
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccParallelRoundsExam(OccTestBase):
    def test_parallel_rounds_publish_and_fast_forward(self):
        barrier = Barrier(2, timeout=8)
        fenced = []

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            self.assertEqual(request.sandbox, "worktree")
            self.assertEqual(request.instructions, WORKER_HARNESS_INSTRUCTIONS)
            if sid == "one":
                self.assertEqual((request.model, request.effort), ("custom-worker-model", "high"))
            else:
                self.assertEqual((request.model, request.effort), (None, None))
            self.assertEqual(payload["context_refs"], ["base.txt"])
            barrier.wait()
            self.commit(request, use_step_git=True)
            return complete()

        engine = WorktreeOccEngine(worker, git_fence=fenced.append)
        run = self.init(engine, "one", "two")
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
            self.assertTrue(any(path.name == "step-repo.git" for path in fenced))
        state_root = self.repo / ".git" / "bbx"
        for lock in (".policy.lock", "runs/batch.lock", "slices/batch__one.lock", "slices/batch__two.lock"):
            self.assertTrue((state_root / lock).is_file())

        landed = engine.land_batch(child, "batch")
        self.assertEqual(landed, engine.land_batch(self.repo, "batch"))
        self.assertEqual(len(landed["commit_map"]), 2)
        self.assertEqual(command(child, "status", "--porcelain").stdout, "")
        self.assertTrue((child / "src/two.txt").is_file())
        self.assertFalse((self.repo / "src/two.txt").exists())
        merged = engine.merge_main(child, "feat/delivery", landed["landed_oid"], cleanup=True)
        self.assertEqual(merged["main_before"], self.base)
        self.assertEqual(merged["main_after"], landed["landed_oid"])
        self.assertEqual(merged["run_ids"], ["batch"])
        self.assertEqual(json.loads(Path(merged["merge_record"]).read_bytes())["main_after"], landed["landed_oid"])
        self.assertTrue((self.repo / "src/one.txt").is_file())
        self.assertEqual(command(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse(child.exists())
        self.assertEqual(merged, engine.merge_main(self.repo, "feat/delivery", landed["landed_oid"]))
        self.assertEqual(len(engine.gc(self.repo, apply=True)["removed_clones"]), 2)

    def test_work_rejects_multislice_race_before_initializing(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        with self.assertRaises(BbxError) as err:
            engine.work(self.repo, branch="delivery", goal="Race", slices=[{"slice_id": "a"}, {"slice_id": "b"}],
                        race=2)
        self.assertEqual((err.exception.phase, err.exception.code, err.exception.exit_code),
                         ("work", "INVALID_RACE_MODE", 2))
        self.assertIsNone(_git.ref_oid(self.repo, "refs/heads/feat/delivery"))

    def test_work_lands_single_slice_race_winner(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        result = engine.work(
            self.repo, branch="delivery", goal="Race", race=2, default_verify_cmd="test -f base.txt",
            slices=[{"slice_id": "race", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}],
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["results"][0]["race_candidates"]), 2)
        self.assertEqual(result["changed_files"], ["src/race.txt"])

    def test_race_protects_verifier_cancels_losers_and_recovers_adoption(self):
        barrier = Barrier(3, timeout=12)
        callbacks = []
        original_head = None

        def worker(request):
            if request.cancel_check is None:
                self.commit(request, destination="src/original.txt")
                return TurnResult(True, 0, session_id="original-session", worker_state="completed")
            wt = Path(request.cwd)
            index = int(wt.name.split("-")[1])
            callbacks.append(index)
            self.assertIsNone(request.session_id)
            self.assertEqual(parsed_prompt(request)["expected_head_sha"], original_head)
            barrier.wait()
            if index == 1:
                self.commit(request)
                return TurnResult(True, 0, session_id="temporary-session", worker_state="completed")
            deadline = monotonic() + 12
            while not request.cancel_check() and monotonic() < deadline:
                sleep(0.01)
            self.assertTrue(request.cancel_check())
            self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "racer")), original_head)
            return TurnResult(False, 75, reason="CANCELLED")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "racer", command_line="python3 tests/check.py")
        wt = Path(run["slices"]["racer"]["wt_real"])
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "racer", race=3)
        self.assertEqual(err.exception.code, "UNPROTECTED_VERIFY_TARGET")
        self.assertEqual(callbacks, [])
        self.assertEqual(engine.status(self.repo, "batch")["run"]["slices"]["racer"]["rounds"], [])
        engine.update_spec(self.repo, "batch", "racer", patch={
            "verify_cmd": "test -f base.txt && test ! -e tests/check.py",
            "scope": {"allowed": ["src/**"], "protected": ["tests/**"]},
        })
        original = engine.run_slice(self.repo, "batch", "racer")
        self.assertTrue(original["ok"], original)
        original_head = original["head_sha"]
        rename = Path.rename

        def interrupted(source, target):
            if target == wt and source.name.startswith(".race-"):
                raise KeyboardInterrupt
            return rename(source, target)

        with patch.object(Path, "rename", interrupted), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "racer", race=3, auto_stage=True)
        pending = engine.status(self.repo, "batch")["run"]["slices"]["racer"]["pending_race"]
        self.assertTrue(Path(pending["backup_dir"]).is_dir())
        self.assertFalse(wt.exists())
        recovered = engine.run_slice(self.repo, "batch", "racer", race=3)
        self.assertTrue(recovered["staged"], recovered)
        self.assertEqual(recovered["race_winner"], 1)
        self.assertEqual([row["reason"] for row in recovered["race_candidates"]], ["", "CANCELLED", "CANCELLED"])
        self.assertEqual(sorted(callbacks), [1, 2, 3])
        self.assertTrue(wt.is_dir())
        self.assertTrue((wt / "src/original.txt").is_file())
        self.assertEqual(recovered["full_commits"][0], original_head)
        self.assertEqual(list(wt.parent.glob(".race-*")), [])
        item = engine.status(self.repo, "batch")["run"]["slices"]["racer"]
        self.assertIsNone(item["pending_race"])
        self.assertIsNone(item["session_id"])

    def test_race_all_blocked_reports_no_reverify_candidate(self):
        def worker(request):
            self.commit(request)
            return TurnResult(True, 0, worker_state="blocked")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "racer")
        wt = Path(run["slices"]["racer"]["wt_real"])
        result = engine.run_slice(self.repo, "batch", "racer", race=2)
        self.assertEqual(result["reason"], "RACE_NO_WINNER")
        self.assertIn("No race candidate is available for reverify", result["hint"])
        self.assertEqual([row["reason"] for row in result["race_candidates"]], ["WORKER_NOT_COMPLETED"] * 2)
        self.assertEqual(list(wt.parent.glob(".race-*")), [])
        self.assertEqual(_git.head(wt), self.base)
        self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref("batch", "racer")))
        engine.update_spec(self.repo, "batch", "racer", patch={"verify_cmd": "test -f src/racer.txt"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "racer")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

    def test_run_batch_head_start_is_bounded_and_scorecard_preserves_slice_errors(self):
        first = Event()
        siblings = Barrier(2, timeout=12)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "head":
                if first.is_set():
                    return complete()
                self.commit(request)
                first.set()
                return TurnResult(True, 0, session_id="head-session", worker_state="completed")
            self.assertTrue(first.is_set())
            siblings.wait()
            if sid == "breaker":
                return TurnResult(False, 75, reason="TURN_LOOP_BREAKER")
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "head", "broken", "breaker", "sibling")
        engine.update_spec(self.repo, "batch", "broken", patch={"verify_cmd": ""})
        with self.verifier(side_effect=[5, 0, 0]):
            result = engine.run_batch(self.repo, "batch", head_start_sec=30, auto_stage=True)
        self.assertFalse(result["ok"])
        self.assertEqual([row["slice_id"] for row in result["results"]], ["head", "broken", "breaker", "sibling"])
        self.assertEqual([row["reason"] for row in result["results"]],
                         ["", "SPEC_INCOMPLETE", "TURN_LOOP_BREAKER", ""])
        self.assertEqual(result["loop_breakers_tripped"], 1)
        self.assertEqual(result["auto_healed_slices"], 1)
        self.assertEqual(result["coordinator_wakeups"], 5)
        self.assertGreaterEqual(result["batch_wall_ms"], result["critical_path_ms"])
        self.assertLess(result["batch_wall_ms"], 30000)
        self.assertGreater(result["parallel_speedup_ratio"], 0)

    def test_work_reports_dirty_child_and_retries_landing_without_dispatch(self):
        calls = []

        def worker(request):
            self.commit(request)
            calls.append(_git.head(request.cwd))
            return complete()

        engine = WorktreeOccEngine(worker)
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        dirty = child / "untracked.txt"
        dirty.write_text("local change\n", encoding="utf-8")
        options = dict(branch="delivery", goal="Land", run_id="dirty", default_verify_cmd="test -f base.txt",
                       slices=[{"slice_id": "ready", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}])
        failed = engine.work(self.repo, **options)
        self.assertFalse(failed["ok"], failed)
        self.assertEqual((failed["phase"], failed["code"], failed["reason"]),
                         ("land", "DIRTY_WORKTREE", "DIRTY_WORKTREE"))
        self.assertEqual((failed["run_id"], failed["child_wt"], failed["error"]), ("dirty", str(child), str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        self.assertEqual(_git.head(child), self.base)
        dirty.unlink()
        result = engine.work(self.repo, **options)
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, [result["landed_oid"]])
        self.assertEqual(result["coordinator_wakeups"], 0)


if __name__ == "__main__":
    unittest.main()
