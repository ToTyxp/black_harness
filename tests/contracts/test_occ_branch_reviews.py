"""Review pinning, freshness, and archival for delivery branch snapshots."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from boxes.worktree_occ._state import write_json
from contracts.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccBranchReviewExam(OccTestBase):
    def test_branch_work_inherits_only_latest_blocking_review_of_frozen_contract(self):
        prompts = []

        def worker(request):
            payload = parsed_prompt(request)
            self.assertTrue(payload.keys().isdisjoint({
                "gate", "instance_id", "contract_version", "acceptance", "disambiguation", "intent",
            }), payload)
            prompts.append(payload)
            self.assertIn("resolve all P0/P1 blocking issues", request.instructions)
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        plan = self.root / "plan.md"
        plan.write_text("# Delivery\n", encoding="utf-8")
        contract = BranchContract(plan=str(plan), protect=("base.txt",), gate="test -f base.txt",
                                  agy_session_dir=str(self.root))
        instance = engine.branch_configure(self.repo, "delivery", contract)
        [status] = engine.status(self.repo)["branches"]
        self.assertEqual(status["branch"], "feat/delivery")
        self.assertEqual(status["plan"], str(plan))
        self.assertEqual(status["goal"], "")
        self.assertNotIn("agy_session_dir", status)

        def review(verdict):
            with engine.open_branch_review(self.repo, "delivery") as case:
                self.assertEqual(case.contract.gate, contract.gate)
                return engine.commit_branch_review(self.repo, case, {"verdict": verdict, "intent_aligned": True})

        def work(sid):
            result = engine.work(self.repo, branch="delivery", run_id=sid, default_verify_cmd="test -f base.txt",
                                 slices=[{"slice_id": sid, "scope": {"allowed": ["src/**"],
                                                                    "protected": ["src/protected.txt"]}}])
            self.assertTrue(result["ok"], result)
            return prompts[-1]

        issues = review("ISSUES_FOUND")
        repair = work("repair")
        self.assertEqual(repair["prior_review"], issues.out_path)
        self.assertEqual(repair["plan"], str(plan))
        self.assertEqual(repair["agy_session_dir"], str(self.root))
        frozen_spec = engine.status(self.repo, "repair")["run"]["slices"]["repair"]["spec"]
        self.assertEqual(frozen_spec["instance_id"], instance.instance_id)
        self.assertEqual(frozen_spec["contract_version"], instance.contract_version)
        self.assertEqual((frozen_spec["acceptance"], frozen_spec["disambiguation"], frozen_spec["intent"]), ([], [], ""))
        self.assertNotIn("gate", frozen_spec)
        self.assertEqual(repair["scope"]["protected"], ["src/protected.txt", "base.txt"])
        self.assertNotIn("goal", repair)
        review("PASS")
        self.assertNotIn("prior_review", work("feature"))
        review("ISSUES_FOUND")
        engine.branch_configure(self.repo, "delivery", replace(contract, gate="test -d src"))
        self.assertNotIn("prior_review", work("new-contract"))
        self.assertEqual(plan.read_text(encoding="utf-8"), "# Delivery\n")

    def test_reviews_pin_both_oids_and_append_with_cas(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        contract = BranchContract(goal="Review", agy_session_dir=str(self.root))
        instance = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        report = {"verdict": "PASS", "intent_aligned": True}

        def status():
            return engine.status(self.repo)["branches"][0]["review_status"]

        self.assertEqual(status(), "UNREVIEWED")
        (child / "untracked").touch()
        with self.assertRaises(BbxError) as dirty, engine.open_branch_review(self.repo, "delivery"):
            self.fail("Opened a review on a dirty checkout")
        self.assertEqual(dirty.exception.code, "DIRTY_CHILD_WORKTREE")
        (child / "untracked").unlink()
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            with self.assertRaises(BbxError):
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": "true"})
            self.assertEqual(status(), "UNREVIEWED")
            first = engine.commit_branch_review(self.repo, review, report, out=self.root / "export.json")
            self.assertEqual(json.loads((self.root / "export.json").read_bytes()), report)
        self.assertEqual(status(), "FRESH")
        command(child, "commit", "--allow-empty", "-m", "Move child")
        self.assertEqual(status(), "HEAD_ADVANCED")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertEqual(review.prior_review, first.out_path)
            second = engine.commit_branch_review(self.repo, review, report)

        (self.repo / "src/protected.txt").write_text("main\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        self.assertEqual(status(), "MAIN_DRIFTED")
        head, main = _git.head(child), _git.head(self.repo)
        expected = command(child, "diff", "--shortstat", f"{main}...{head}").stdout.strip()
        self.assertNotEqual(expected, command(child, "diff", "--shortstat", main, head).stdout.strip())
        sandbox_at = _delivery.cow_sandbox_at

        def advance_after_pin(repo, pinned_head, pinned_main):
            command(child, "commit", "--allow-empty", "-m", "Move child again")
            command(self.repo, "commit", "--allow-empty", "-m", "Move main again")
            return sandbox_at(repo, pinned_head, pinned_main)

        with (patch.object(_delivery, "cow_sandbox_at", side_effect=advance_after_pin),
              engine.open_branch_review(self.repo, "delivery") as review):
            self.assertEqual((review.head_sha, review.main_base_sha), (head, main))
            self.assertEqual((_git.head(review.sandbox_cwd), _git.ref_oid(review.sandbox_cwd, _git.MAIN_REF)),
                             (head, main))
            self.assertEqual(review.diff_stat, expected)
            self.assertTrue(review.base_refresh_only)
            self.assertEqual(review.prior_review, second.out_path)
            with ThreadPoolExecutor(2) as workers:
                reports = list(workers.map(lambda _: engine.commit_branch_review(self.repo, review, report), range(2)))
            self.assertEqual(sorted(row.round for row in reports), [3, 4])
            self.assertTrue(all(row.base_refresh_only for row in reports))
            archive_dir = self.root / "scratch" / "bbx-reviews" / instance.instance_id
            self.assertEqual(sorted(path.name for path in archive_dir.iterdir()), [f"r{n}.json" for n in range(1, 5)])
            with self.assertRaises(BbxError):
                engine.commit_branch_review(self.repo, review, {**report, "verdict": "ISSUES_FOUND"},
                                            out=Path(first.out_path))
            self.assertEqual(json.loads(Path(first.out_path).read_bytes()), report)
            self.assertEqual(status(), "HEAD_ADVANCED")
            rotated = engine.branch_configure(self.repo, "delivery", contract, reset=True)
            self.assertNotEqual(rotated.instance_id, instance.instance_id)
            self.assertEqual(rotated.reviews, ())
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        self.assertFalse(review.sandbox_cwd.exists())
        self.assertEqual(status(), "UNREVIEWED")

    def test_registered_branches_sharing_a_verified_sha_have_independent_receipts(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        first = engine.child_create(self.repo, "delivery")
        command(first.child_wt, "commit", "--allow-empty", "-m", "Shared delivery")
        verified = _git.head(first.child_wt)
        command(self.repo, "branch", "feat/parallel", verified)
        second = engine.child_create(self.repo, "parallel")
        advance = _git.advance

        def interrupt(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        for child in (first, second):
            with patch.object(_git, "advance", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, child.branch, verified, cleanup=True)
        _, state = _git.repository(self.repo)
        records = state.subdir("merges")
        self.assertEqual(len(list(records.glob(".*.pending"))), 2)

        earlier = engine.merge_main(self.repo, first.branch, verified)
        self.assertFalse(Path(first.child_wt).exists())
        self.assertTrue(Path(second.child_wt).exists())
        later = engine.merge_main(self.repo, second.branch, verified)
        self.assertFalse(Path(second.child_wt).exists())
        self.assertEqual(list(records.glob(".*.pending")), [])
        self.assertNotEqual(earlier["merge_record"], later["merge_record"])
        for child, receipt in ((first, earlier), (second, later)):
            self.assertEqual(receipt["instance_id"], child.instance_id)
            self.assertEqual(receipt["target_ref"], child.target_ref)
            self.assertEqual(engine.merge_main(self.repo, child.branch, verified, cleanup=True), receipt)
        command(self.repo, "branch", "feat/unregistered", verified)
        with self.assertRaises(BbxError) as conflict:
            engine.merge_main(self.repo, "unregistered", verified)
        self.assertEqual(conflict.exception.code, "MERGE_RECORD_CONFLICT")

    def test_review_archive_retries_failed_publication_without_overwriting_reports(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        instance = engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review"))
        report = {"verdict": "PASS", "intent_aligned": True}
        with (engine.open_branch_review(self.repo, "delivery") as review,
              patch.object(_delivery.tempfile, "gettempdir", return_value=str(self.root))):
            archive = self.root / "bbx-reviews" / instance.instance_id / "r1.json"
            with (patch.object(_delivery, "save_branch_snapshot", side_effect=OSError("snapshot write failed")),
                  self.assertRaisesRegex(OSError, "snapshot write failed")):
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(list(archive.parent.iterdir()), [])
            self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")

            orphan = archive.with_name(".r1.json.pending")
            write_json(archive, {"existing": True})
            with self.assertRaises(FileExistsError):
                engine.commit_branch_review(self.repo, review, report)
            self.assertEqual(json.loads(archive.read_bytes()), {"existing": True})
            os.link(archive, orphan)
            recorded = engine.commit_branch_review(self.repo, review, report)
            self.assertEqual((recorded.round, recorded.out_path), (1, str(archive)))
            self.assertEqual(json.loads(archive.read_bytes()), report)
            self.assertEqual(list(archive.parent.iterdir()), [archive])


if __name__ == "__main__":
    unittest.main()
