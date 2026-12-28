"""Reverify against the latest worker receipt and frozen contract."""

import unittest

from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, complete, parsed_prompt
from vocab import BbxError


class OccReverifyExam(OccTestBase):
    def test_missing_authority_on_current_reverify_is_not_legacy(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        engine.run_slice(self.repo, "batch", "one")
        engine.reverify_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        del run["slices"]["one"]["rounds"][-1]["runner_authority"]
        state.save_run(run)
        with self.assertRaises(BbxError) as mismatch:
            engine.update_spec(self.repo, "batch", "one", patch={
                "edits": [dict(op="create", path="src/one.txt", new="replacement")]})
        self.assertEqual(mismatch.exception.code, "LEASE_MISMATCH")
        self.assertEqual(state.run("batch"), run)

    def test_legacy_reverify_fences_changed_edits_through_its_exporter(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        engine.run_slice(self.repo, "batch", "one")
        engine.reverify_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["one"]
        worker, verified = item["rounds"]
        for row in item["rounds"]:
            del row["dynamic_read_pins"]
            (engine._config_dir / "context-leases" / (row["lease_id"] + ".json")).unlink()
        del worker["candidate_delta"], verified["runner_authority"]
        state.save_run(run)
        patch = dict(edits=[dict(op="create", path="src/one.txt", new="rebuilt")])
        engine.update_spec(self.repo, "batch", "one", patch=patch)
        self.assertEqual(state.run("batch")["slices"]["one"]["rounds"], item["rounds"])
        with self.assertRaises(BbxError) as pending:
            engine.settle_context_leases(self.unexpected_worker)
        self.assertEqual(pending.exception.code, "CONTEXT_LEASE_PENDING")
        with self.assertRaises(BbxError) as denied:
            engine.reverify_slice(self.repo, "batch", "one")
        self.assertEqual(denied.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        self.assertTrue(engine.run_slice(self.repo, "batch", "one")["ok"])
        engine.settle_context_leases(self.unexpected_worker)

    def test_blocked_without_a_previous_candidate_cannot_reverify(self):
        engine = WorktreeOccEngine(lambda req: TurnResult(True, 0, worker_state="blocked"))
        self.init(engine, "blocked")
        row = engine.run_slice(self.repo, "batch", "blocked")
        self.assertNotIn("pinned_oid", row)
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "exit 2"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

    def test_blocked_reverify_rejects_latest_unsuccessful_turn_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                return complete(request)
            return TurnResult(False, 75, worker_state="blocked", can_retry_salvage=True)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "blocked")
        first = engine.run_slice(self.repo, "batch", "blocked")
        second = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(second["fence_ok"], second)
        self.assertEqual(second["pinned_oid"], first["pinned_oid"])
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "test -f src/blocked.txt"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertIn("r2", caught.exception.message)
        self.assertIn("no successful blocked receipt", caught.exception.message)

    def test_latest_blocked_round_overrides_completed_receipt_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                return complete(request)
            return TurnResult(True, 0, worker_state="blocked")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "blocked")
        first = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(first["ok"], first)
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "exit 1"})
        blocked = engine.run_slice(self.repo, "batch", "blocked", expect_round=1)
        self.assertTrue(blocked["fence_ok"], blocked)
        self.assertEqual(blocked["pinned_oid"], first["pinned_oid"])

        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked", expect_round=2)
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertIn("latest worker round r2, worker_state=blocked", caught.exception.message)
        self.assertIn("verify_cmd is unchanged", caught.exception.message)

        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "test -f src/blocked.txt"})
        verified = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=2)
        self.assertTrue(verified["ok"], verified)
        self.assertEqual(verified["pinned_oid"], first["pinned_oid"])


if __name__ == "__main__":
    unittest.main()
