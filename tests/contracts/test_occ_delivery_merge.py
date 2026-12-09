"""Merge delivery, conflict detection, and recovery contracts."""

from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from tests.contracts._occ_test_base import OccTestBase, command, complete
from vocab import BbxError


class OccDeliveryMergeExam(OccTestBase):
    def test_landing_and_merge_recover_after_reference_publication(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "recover")
        with self.verifier(side_effect=self.verify_output):
            result = engine.run_slice(self.repo, "batch", "recover", auto_stage=True)
        self.assertTrue(result["staged"], result)
        advance = _git.advance

        def interrupted(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_delivery.g, "advance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.land_batch(self.repo, "batch")
        pending = engine.status(self.repo, "batch")["run"]["pending_landing"]
        resumed = engine.land_batch(self.repo, "batch")
        self.assertEqual(resumed["landed_oid"], pending["landed_oid"])
        (self.repo / "untracked").touch()
        with self.assertRaises(BbxError) as err:
            engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(err.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(command(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        (self.repo / "untracked").unlink()
        with patch.object(_delivery.g, "advance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        merged = engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(merged["main_before"], self.base)
        self.assertEqual(merged["main_after"], resumed["landed_oid"])

    def test_overlapping_slices_do_not_advance_target(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "alpha", "beta")
        with self.verifier(side_effect=self.verify_output):
            for sid in ("alpha", "beta"):
                result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
                self.assertTrue(result["staged"], result)
        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(err.exception.code, "BATCH_CONFLICT")
        self.assertEqual(command(Path(run["child_wt"]), "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertIsNone(engine.status(self.repo, "batch")["run"]["pending_landing"])

    def test_automatic_merge_recovery_closes_partially_landed_run(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later")
        self.assertTrue(engine.run_slice(self.repo, "batch", "ready", auto_stage=True)["staged"])
        landing = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(landing["partial"])
        verified = landing["landed_oid"]
        advance = _git.advance

        def interrupt(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_git, "advance", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified)
        self.assertEqual(_git.head(self.repo), verified)
        _, state = _git.repository(self.repo)
        pending, = state.subdir("merges").glob(".*.pending")
        self.assertIsNone(state.run("batch").get("merged_verified_sha"))

        self.assertEqual(engine.child_create(self.repo, "delivery").instance_id, run["instance_id"])
        self.assertEqual(state.run("batch")["merged_verified_sha"], verified)
        self.assertFalse(pending.exists())
        receipt, = state.records("merges")
        self.assertEqual(receipt["slice_dispositions"]["batch"],
                         {"ready": "engine_landed", "later": "coordinator_resolved"})
        with self.assertRaises(BbxError) as closed:
            engine.run_slice(self.repo, "batch", "later")
        self.assertEqual(closed.exception.code, "RUN_CLOSED")


if __name__ == "__main__":
    unittest.main()
