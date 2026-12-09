"""Resume an interrupted stage and preserve the clone for rebase."""

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from tests.contracts._occ_test_base import OccTestBase, complete
from vocab import BbxError


class OccStageRecoveryExam(OccTestBase):
    def interrupt_reverify_stage(self, engine, sid):
        staged_ref = _git.staged_ref("batch", sid)
        publish = _git.publish_ref

        def interrupt(repo, ref, oid):
            publish(repo, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.reverify_slice(self.repo, "batch", sid, auto_stage=True, expect_round=1)
        return staged_ref

    def test_work_retry_finishes_pending_stage_without_dispatch_or_verification(self):
        def worker(request):
            self.commit(request)
            return complete()

        dispatch = Mock(side_effect=worker)
        engine = WorktreeOccEngine(dispatch)
        options = dict(branch="delivery", run_id="batch", head_start_sec=0,
                       default_verify_cmd="test -f base.txt",
                       slices=[{"slice_id": "resume", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}])
        staged_ref = _git.staged_ref("batch", "resume")
        publish = _git.publish_ref

        def interrupt(repo, ref, oid):
            publish(repo, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.work(self.repo, **options)
        pending = engine.status(self.repo, "batch")["run"]["slices"]["resume"]
        oid = pending["pending_stage"]
        self.assertIsNotNone(oid)
        self.assertIsNone(pending["staged_oid"])

        dispatch.assert_called_once()
        dispatch.reset_mock()
        with self.verifier() as verify:
            result = engine.work(self.repo, **options)
            verify.assert_not_called()
        dispatch.assert_not_called()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["results"][0]["resumed_pending_stage"])
        self.assertEqual(result["results"][0]["staged_oid"], oid)
        self.assertEqual(result["coordinator_wakeups"], 0)
        recovered = engine.status(self.repo, "batch")["run"]["slices"]["resume"]
        self.assertIsNone(recovered["pending_stage"])
        self.assertEqual(recovered["rounds"], pending["rounds"])
        self.assertEqual((Path(result["child_wt"]) / "src/resume.txt").read_text(), "resume\n")

    def test_reverify_auto_stage_checks_expect_round_before_resuming_pending_stage(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "resume")
        _, state = _git.repository(self.repo)
        worker_wt = Path(run["slices"]["resume"]["wt_real"])
        first = engine.run_slice(self.repo, "batch", "resume")
        self.assertTrue(first["ok"], first)
        oid = first["pinned_oid"]
        staged_ref = self.interrupt_reverify_stage(engine, "resume")
        pending = state.run("batch")["slices"]["resume"]
        self.assertEqual(pending["pending_stage"], oid)
        self.assertIsNone(pending["staged_oid"])
        self.assertEqual(pending["rounds"][-1]["round_id"], "r2")
        self.assertEqual(_git.ref_oid(self.repo, staged_ref), oid)
        for expected in (99, 1):
            with self.subTest(expected=expected):
                with self.assertRaises(BbxError) as err:
                    engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=expected)
                self.assertEqual((err.exception.phase, err.exception.code), ("round", "ROUND_CONFLICT"))
                self.assertEqual(state.run("batch")["slices"]["resume"], pending)
                self.assertEqual(_git.ref_oid(self.repo, staged_ref), oid)
                self.assertEqual(_git.head(worker_wt), oid)
        with self.verifier() as verify:
            result = engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=2)
            verify.assert_not_called()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["staged"])
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["staged_ref"], result["round_id"]), (oid, staged_ref, "r2"))
        recovered = state.run("batch")["slices"]["resume"]
        self.assertIsNone(recovered["pending_stage"])
        self.assertEqual(recovered["staged_oid"], oid)
        self.assertEqual(len(recovered["rounds"]), 2)
        self.assertEqual(_git.head(worker_wt), oid)

    def test_reverify_auto_stage_preserves_clone_for_conflict_rebase(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "second")
        worker_wt = Path(run["slices"]["second"]["wt_real"])
        self.assertTrue(engine.run_slice(self.repo, "batch", "first", auto_stage=True)["staged"])
        self.assertTrue(engine.run_slice(self.repo, "batch", "second")["ok"])
        self.interrupt_reverify_stage(engine, "second")
        resumed = engine.reverify_slice(self.repo, "batch", "second", auto_stage=True)
        self.assertTrue(resumed["resumed_pending_stage"])
        self.assertEqual(_git.head(worker_wt), resumed["staged_oid"])

        handoff = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(handoff["advanced"], handoff)
        self.assertTrue(handoff["partial"], handoff)
        self.assertEqual(handoff["conflicted_slices"], ["second"])
        rebased = engine.run_slice(self.repo, "batch", "second", rebase_target=True, auto_stage=True)
        self.assertTrue(rebased["staged"], rebased)
        self.assertEqual(rebased["base_sha"], handoff["landed_oid"])
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertFalse(landed["partial"], landed)
        self.assertEqual((Path(run["child_wt"]) / "src/shared.txt").read_text(), "second\n")


if __name__ == "__main__":
    unittest.main()
