"""Race winner, cancellation, and verifier protection contracts."""

from pathlib import Path
from threading import Barrier
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, complete, parsed_prompt
from vocab import BbxError


class OccRaceExam(OccTestBase):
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


if __name__ == "__main__":
    unittest.main()
