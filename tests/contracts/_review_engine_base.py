"""Shared ReviewPort fixtures using immutable OCC facts and isolated port doubles."""

from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from boxes.review_engine import ReviewEngine
from contracts.ports.guard_contract import SecurityGuardPort
from contracts.ports.ledger_contract import FactLedgerPort
from contracts.ports.review_contract import ReviewOutcome, ReviewRequest
from contracts.ports.runner_contract import CodexRunnerPort, TurnResult
from contracts.ports.worktree_contract import (
    BranchContract, BranchReviewRecord, BranchReviewSnapshot, CowHandle, MergedChildRecord, VerifyResult,
    WorktreeOccPort,
)


PROMPTS = Path(__file__).resolve().parents[2] / "boxes/conductor/prompts"
PASS = {"verdict": "PASS", "intent_aligned": True, "problem_summary": "Gate passed.",
        "issues": [], "assumptions": [], "open_items": []}
ISSUE = {"severity": "P1", "title": "Wrong result", "location": "a.py:3", "fix": "Return the value."}
BLOCKED = {**PASS, "verdict": "ISSUES_FOUND", "issues": [ISSUE]}
BASE, PRIOR, HEAD = "a" * 40, "b" * 40, "c" * 40


class ReviewEngineBase(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.occ = Mock(spec=WorktreeOccPort)
        self.occ.verify_checkout.return_value = VerifyResult(True, 0, "make check", "", "", False)
        self.occ.commit_branch_review.side_effect = self.archive
        self.runner = Mock(spec=CodexRunnerPort)
        self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(PASS))
        self.guard = Mock(spec=SecurityGuardPort)
        self.guard.validate_bbx_paths.return_value = None
        self.guard.validate_verify_command.return_value = None
        self.ledger = Mock(spec=FactLedgerPort)
        self.event = Mock(return_value="event")
        self.engine = ReviewEngine(self.occ, self.runner, self.guard, self.ledger, PROMPTS, self.event)
        self.request = ReviewRequest(self.root, "feat/tree")
        self.contract = BranchContract(goal="Deliver feature", gate="make check", protect=("locked/**",))
        self.review = BranchReviewSnapshot(
            "feat/tree", "refs/heads/feat/tree", self.root / "child", self.root / "cow", "instance", 2,
            self.contract, HEAD, BASE, "2 files changed", None, False, changed_files=("a.py", "b.py"),
        )

        self.stopped = Mock()
        self.occ.create_cow_sandbox.return_value = nullcontext(CowHandle(self.root / "runner", self.stopped))

    def archive(self, repo, review, report, *, validate_output, out, agy_session_dir, **metadata):
        for key in ("preflight_gate_ms", "review_llm_ms"):
            elapsed = metadata.pop(key)
            self.assertIs(type(elapsed), int)
            self.assertGreaterEqual(elapsed, 0)
        path = self.root / "archive.json"
        validate_output(path, True)
        if out:
            validate_output(out, False)
        return BranchReviewRecord(len(review.reviews) + 1, review.contract_version, review.head_sha,
                                  review.main_base_sha, review.diff_stat, str(path), report["verdict"],
                                  report["intent_aligned"], base_ref=review.base_ref, **metadata)

    def run_review(self, review=None, **kwargs):
        self.occ.open_branch_review.return_value = nullcontext(review or self.review)
        outcome = self.engine.run_review(replace(self.request, **kwargs))
        self.assertIsInstance(outcome, ReviewOutcome)
        return outcome.to_dict(), outcome.exit_code

    def turn(self):
        return self.runner.run_turn.call_args.args[0]

    def prompt(self):
        return json.loads(self.turn().prompt)

    def history(self, report=BLOCKED, **overrides):
        path = self.root / "prior.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        row = BranchReviewRecord(1, 2, PRIOR, BASE, "", str(path), report["verdict"], report["intent_aligned"],
                                 frozen_objective_reviewed=True)
        return replace(self.review, reviews=(replace(row, **overrides),), prior_review=str(path),
                       prior_reviewed_sha=PRIOR, incremental_ancestor_valid=True, incremental_changed_files=("a.py",),
                       merge_base_sha=BASE, prior_merge_base_sha=BASE)

    def child(self, name="a", **overrides):
        child = MergedChildRecord(f"refs/heads/feat/tree--{name}", name, PRIOR, BASE, HEAD,
                                  changed_files=(f"{name}.py",), merge_parents=(BASE, PRIOR))
        return replace(child, **overrides)

    def tree(self, *children, **overrides):
        return replace(self.review, merged_children=children, merged_children_chain_valid=True, **overrides)

    def sync(self, review, **overrides):
        upstream = "d" * 40
        return replace(review, main_base_sha=upstream, merge_base_sha=upstream,
                       zero_overlap_sync_proven=True, **overrides)
