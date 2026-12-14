"""Parallel rounds and preservation of staged work."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from boxes.worktree_occ._rounds import WORKER_HARNESS_INSTRUCTIONS
from contracts.model_policy import resolve_role_turn_policy
from contracts.runner_contract import TurnResult
from contracts.worktree_contract import BranchContract
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, complete, parsed_prompt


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
                defaults = resolve_role_turn_policy("worker")
                self.assertEqual((request.model, request.effort), (defaults.model, defaults.effort))
            self.assertEqual(payload["context_refs"], ["base.txt"])
            barrier.wait()
            self.edit(request)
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
            self.assertTrue(any(path.name == ".git" and path.parent.name == "branch_jj" for path in fenced))
        state_root = self.repo / ".git" / "bbx"
        for lock in (".policy.lock", "runs/batch.lock", "slices/batch__one.lock", "slices/batch__two.lock"):
            self.assertTrue((state_root / lock).is_file())

        landed = engine.land_batch(child, "batch")
        self.assertEqual(landed, engine.land_batch(self.repo, "batch"))
        self.assertEqual(len(landed["commit_map"]), 2)
        self.assertEqual(command(child, "status", "--porcelain").stdout, "")
        self.assertTrue((child / "src/two.txt").is_file())
        self.assertFalse((self.repo / "src/two.txt").exists())
        self.approve_delivery(engine)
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

    def test_work_head_start_is_bounded_and_scorecard_preserves_slice_errors(self):
        first = Event()
        siblings = Barrier(2, timeout=12)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "head":
                if first.is_set():
                    return complete(request)
                self.edit(request)
                first.set()
                return complete(request, session_id="head-session")
            self.assertTrue(first.is_set())
            siblings.wait()
            if sid == "breaker":
                return TurnResult(False, 75, reason="TURN_LOOP_BREAKER")
            self.edit(request)
            return complete(request)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "head", "broken", "breaker", "sibling")
        slices = [{"slice_id": sid, "spec": run["manifest"][sid]} for sid in run["planned_slices"]]
        engine.update_spec(self.repo, "batch", "broken", patch={"verify_cmd": ""})
        for sid in ("breaker", "sibling"):
            engine.update_spec(self.repo, "batch", sid, patch={"scope": {"allowed": [f"src/{sid}.txt"]}})
        with self.verifier(side_effect=[5, 0, 0]), patch("boxes.worktree_occ._engine._HEAD_START_SEC", 30):
            result = engine.work(self.repo, branch="delivery", goal="Exam", run_id="batch", slices=slices)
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
            self.edit(request)
            calls.append(_git.head(request.cwd))
            return complete(request)

        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract())
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        dirty = child / "untracked.txt"
        dirty.write_text("local change\n", encoding="utf-8")
        options = dict(branch="delivery", goal="Land", run_id="dirty", default_verify_cmd=DEFAULT_VERIFY_CMD,
                       slices=[{"slice_id": "ready", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}])
        failed = engine.work(self.repo, **options)
        self.assertFalse(failed["ok"], failed)
        self.assertEqual((failed["phase"], failed["code"], failed["reason"]),
                         ("land", "DIRTY_WORKTREE", "DIRTY_WORKTREE"))
        self.assertEqual((failed["run_id"], failed["child_wt"], failed["error"]), ("dirty", str(child), str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        self.assertEqual(_git.head(child), self.base)
        state = self.repo_state
        stored = state.run("dirty")
        stored["manifest"]["ready"].update(acceptance=[], disambiguation=[])
        state.save_run(stored)
        dirty.unlink()
        result = engine.work(self.repo, **options)
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, [self.base])
        self.assertEqual(result["coordinator_wakeups"], 0)


if __name__ == "__main__":
    unittest.main()
