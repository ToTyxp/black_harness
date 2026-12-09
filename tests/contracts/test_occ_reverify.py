"""Reverify against the latest worker receipt and frozen contract."""

import unittest

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, complete, parsed_prompt
from vocab import BbxError


class OccReverifyExam(OccTestBase):
    def test_blocked_reverify_uses_latest_worker_contract_across_rounds(self):
        calls = []

        def worker(request):
            payload = parsed_prompt(request)
            self.assertNotIn("gate", payload)
            calls.append(payload["round_id"])
            self.commit(request, destination=f"src/{calls[-1]}.txt")
            return TurnResult(True, 0, worker_state="blocked", summary="Verification is unavailable")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "blocked", command_line="exit 1")
        # Model a stored slice from when the branch gate was inherited.
        _, state = _git.repository(self.repo)
        run["slices"]["blocked"]["spec"]["gate"] = "test -f base.txt"
        state.save_run(run)

        def update(**patch):
            engine.update_spec(self.repo, "batch", "blocked", patch=patch)

        def denied(last, reason, *, round_number):
            with self.assertRaises(BbxError) as caught:
                engine.reverify_slice(self.repo, "batch", "blocked", expect_round=round_number)
            failure = caught.exception
            self.assertEqual(failure.code, "NO_COMPLETED_CANDIDATE")
            for detail in ("blocked", last["head_sha"], last["round_id"], "worker_state=blocked", reason, "bbx run"):
                self.assertIn(detail, failure.message)

        r1 = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(r1["fence_ok"], r1)
        self.assertEqual(r1["spec"]["gate"], "test -f base.txt")
        denied(r1, "verify_cmd is unchanged", round_number=1)
        update(verify_cmd="exit 2", intent="Different intent")
        denied(r1, "intent, acceptance criteria, or scope differs", round_number=1)
        update(intent="Write a file", acceptance=["Different acceptance"])
        denied(r1, "intent, acceptance criteria, or scope differs", round_number=1)
        update(acceptance=[])
        r2 = engine.run_slice(self.repo, "batch", "blocked", expect_round=1)
        denied(r2, "verify_cmd is unchanged", round_number=2)
        update(verify_cmd="exit 3")
        r3 = engine.run_slice(self.repo, "batch", "blocked", expect_round=2)
        update(verify_cmd="exit 8", scope={"allowed": ["**"], "protected": ["src/protected.txt"]})
        denied(r3, "intent, acceptance criteria, or scope differs", round_number=3)
        update(scope=r3["spec"]["scope"])
        synthetic = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=3)
        self.assertEqual(synthetic["reason"], "VERIFY_NONZERO_EXIT")
        self.assertEqual(synthetic["turn"]["worker_state"], "completed")
        update(verify_cmd="exit 3")
        denied(r3, "verify_cmd is unchanged", round_number=4)
        update(verify_cmd="test -f src/r3.txt")
        verified = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=4, auto_stage=True)
        self.assertEqual(verified["staged_oid"], r3["head_sha"])
        self.assertEqual(calls, ["r1", "r2", "r3"])
        self.assertTrue(engine.land_batch(self.repo, "batch")["advanced"])

    def test_blocked_reverify_rejects_latest_unsuccessful_turn_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
                return TurnResult(True, 0, worker_state="blocked")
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
                self.commit(request)
                return complete()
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
