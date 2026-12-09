"""Merge delivery, conflict detection, and recovery contracts."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from boxes.worktree_occ._state import write_json
from contracts.worktree_contract import BranchContract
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

    def test_merge_recovery_and_cleanup_are_owned_by_the_branch_instance(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        contract = BranchContract(goal="Deliver", agy_session_dir=str(self.root))
        first = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        command(child, "commit", "--allow-empty", "-m", "Delivery")
        verified = _git.head(child)
        _, state = _git.repository(self.repo)
        advance = _git.advance

        def fail_after_merge(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with engine.open_branch_review(self.repo, "delivery") as review:
            with patch.object(_git, "advance", side_effect=fail_after_merge), self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, "delivery", verified)
            records = state.subdir("merges")
            pending, = records.glob(".*.pending")
            old_record = json.loads(pending.read_bytes())
            del old_record["cleanup"]
            write_json(pending, old_record)
            self.assertEqual(engine.child_create(self.repo, "delivery").instance_id, first.instance_id)
            sealed = _delivery.load_branch_snapshot(state, first.target_ref)
            self.assertEqual(sealed.merged_verified_sha, verified)
            self.assertEqual(list(state.subdir("merges").glob(".*.pending")), [])
            self.assertTrue(child.is_dir())
            self.assertEqual(engine.status(self.repo)["branches"], [])
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True})
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        first_receipt = engine.merge_main(self.repo, "delivery", verified)
        second = engine.branch_configure(self.repo, "delivery", contract, reset=True)
        self.assertNotEqual(second.instance_id, first.instance_id)
        self.assertEqual(_git.head(child), verified)
        with patch.object(_git, "advance", side_effect=fail_after_merge), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        third = engine.branch_configure(self.repo, "delivery", contract)
        self.assertNotIn(third.instance_id, (first.instance_id, second.instance_id))
        self.assertEqual(_git.head(child), verified)
        receipts = {row["instance_id"]: row for row in state.records("merges")}
        self.assertEqual(set(receipts), {first.instance_id, second.instance_id})
        self.assertEqual(receipts[first.instance_id]["main_before"], first_receipt["main_before"])
        self.assertIsNone(third.merged_verified_sha)
        third_receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(third_receipt["instance_id"], third.instance_id)
        self.assertFalse(child.exists())
        self.assertIsNone(_delivery.load_branch_snapshot(state, third.target_ref))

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
