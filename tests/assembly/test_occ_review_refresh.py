"""Review pinning, freshness, and archival for delivery branch snapshots."""

from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import Mock, patch

from boxes.review_engine import ReviewEngine
from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.review_contract import ReviewRequest
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths


class OccReviewRefreshTests(OccTestBase):
    def test_plan_change_at_refresh_archives_full_review_without_repeating_gate(self):
        occ = WorktreeOccEngine(self.unexpected_worker)
        session = self.home / ".gemini/antigravity/brain/exam"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_bytes(b"v1")
        contract = BranchContract(plan=str(plan), gate="make check", agy_session_dir=str(session))
        occ.branch_configure(self.repo, "delivery", contract)
        child = occ.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "Makefile").write_text("check:\n\t@test -d src\n")
        commit_paths(child, "Add review gate", "Makefile")
        report = {"verdict": "PASS", "intent_aligned": True, "problem_summary": "Reviewed v1",
                  "issues": [], "assumptions": [], "open_items": []}
        with occ.open_branch_review(self.repo, "delivery") as review:
            first = occ.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True,
                                             plan_sha256=review.plan_sha256, review_mode="trunk_final")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        command(child, "merge", "--no-edit", "main")

        updated = {**report, "problem_summary": "Reviewed v2"}
        runner, guard = Mock(), Mock()
        runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(updated))
        guard.validate_bbx_paths.return_value = guard.validate_verify_command.return_value = None
        prompts = Path(__file__).resolve().parents[2] / "boxes/conductor/prompts"
        engine = ReviewEngine(occ, runner, guard, Mock(), prompts, Mock(return_value="event"))
        archive = occ.commit_branch_review

        def change_plan_at_refresh(*args, **kwargs):
            if kwargs["gate_only_refresh"]:
                plan.write_bytes(b"v2")
            return archive(*args, **kwargs)

        with (patch.object(occ, "commit_branch_review", side_effect=change_plan_at_refresh),
              patch.object(occ, "verify_checkout", wraps=occ.verify_checkout) as gate):
            outcome = engine.run_review(ReviewRequest(self.repo, "delivery"))
        self.assertEqual(outcome.exit_code, 0)
        gate.assert_called_once()
        runner.run_turn.assert_called_once()
        self.assertEqual(outcome.receipt["review_mode"], "trunk_final")
        original, final = occ.active_branch(self.repo, "delivery").reviews
        self.assertEqual(original, first)
        self.assertEqual((final.round, final.plan_sha256), (2, sha256(b"v2").hexdigest()))
        self.assertFalse(final.gate_only_refresh)
        path = Path(final.out_path)
        self.assertEqual(json.loads(path.read_bytes()), updated)
        self.assertEqual(path.stat().st_mode & 0o777, 0o400)
        self.assertEqual(set(path.parent.iterdir()), {Path(first.out_path), path})
