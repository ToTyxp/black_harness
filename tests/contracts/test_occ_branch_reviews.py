"""Review pinning, freshness, and archival for delivery branch snapshots."""

from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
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
            second = engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)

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
            self.assertTrue(review.zero_overlap_eligible)
            self.assertEqual(review.last_passed_round, second.round)
            self.assertEqual(review.prior_review, second.out_path)
            gate = (
                f'test "$(git rev-parse HEAD)" = {head} '
                f'&& test "$(git rev-parse refs/heads/main)" = {main} '
                f'&& git cat-file -e {self.base}^{{commit}} '
                '&& test "$HOME" = "$TMPDIR" && test "$HOME" != "$PWD" '
                '&& test "$PORT" = 0 && test "$PYTHONDONTWRITEBYTECODE" = 1 '
                '&& touch "$TMPDIR/gate-probe" && printf "%s\\n" "$TMPDIR"'
            )
            checked = engine.verify_checkout(review.sandbox_cwd, gate)
            self.assertTrue(checked["ok"], checked)
            self.assertFalse(Path(checked["output_tail"].strip()).exists())
            for gate, code, reason in (("exit 7", 7, "VERIFY_NONZERO_EXIT"),
                                       ("echo 'Ran 0 tests'", 0, "VERIFY_VACUOUS")):
                with self.subTest(gate=gate):
                    checked = engine.verify_checkout(review.sandbox_cwd, gate)
                    self.assertEqual((checked["ok"], checked["exit_code"], checked["reason"]), (False, code, reason))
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

    def _reviewed_branch(self, *, aligned=True):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_eligible)
            record = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": aligned}, frozen_objective_reviewed=True,
            )
        return engine, child, record

    def test_verify_checkout_discards_artifacts_and_rejects_changes_to_pinned_state(self):
        engine, _, _ = self._reviewed_branch()
        with engine.open_branch_review(self.repo, "delivery") as review:
            checkout = review.sandbox_cwd
            checked = engine.verify_checkout(checkout, 'touch build-output && printf "%s\\n" "$PWD"')
            self.assertTrue(checked["ok"], checked)
            gate_checkout = Path(checked["output_tail"].strip())
            self.assertNotEqual(gate_checkout, checkout)
            self.assertFalse(gate_checkout.exists())
            for gate, detail in (
                ("git checkout --detach HEAD^", "pinned HEAD"),
                ("git update-ref refs/heads/main HEAD", "pinned refs/heads/main"),
                ("echo modified > base.txt", "tracked checkout or index"),
                ("git rm --cached base.txt", "tracked checkout or index"),
                ("git update-index --assume-unchanged base.txt && echo modified > base.txt",
                 "tracked checkout or index"),
            ):
                with self.subTest(gate=gate):
                    checked = engine.verify_checkout(checkout, gate)
                    self.assertEqual((checked["ok"], checked["exit_code"], checked["reason"]),
                                     (False, 1, "VERIFY_CHECKOUT_CHANGED"))
                    self.assertIn(detail, checked["output_tail"])
                    self.assertEqual((_git.head(checkout), _git.ref_oid(checkout, _git.MAIN_REF)),
                                     (review.head_sha, review.main_base_sha))
                    self.assertEqual(command(checkout, "status", "--porcelain").stdout, "")

    def test_clean_sync_merge_can_archive_a_gate_only_refresh(self):
        engine, child, first = self._reviewed_branch()
        self.assertFalse(first.gate_only_refresh)
        (self.repo / "src/protected.txt").write_text("main\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        command(child, "merge", "--no-edit", "main")
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_eligible)
            self.assertEqual(review.last_passed_round, first.round)
            self.assertFalse(review.base_refresh_only)
            record = engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            self.assertEqual((record.reviewed_sha, record.main_base_sha), (_git.head(child), _git.head(self.repo)))
            self.assertTrue(record.gate_only_refresh)
            self.assertTrue(record.frozen_objective_reviewed)
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        [branch] = engine.status(self.repo)["branches"]
        self.assertEqual(branch["review_status"], "FRESH")
        self.assertIs(branch["latest_review"]["gate_only_refresh"], True)

        _, state = _git.repository(self.repo)
        snapshot_path = _delivery._instance_path(state, review.target_ref)
        snapshot_data = json.loads(snapshot_path.read_bytes())
        # The rollback reader ignores extra snapshot keys and unpacks each review row.
        LegacyReview = namedtuple("LegacyReview", (
            "round", "contract_version", "reviewed_sha", "main_base_sha", "diff_stat",
            "out_path", "verdict", "intent_aligned", "base_refresh_only",
        ))
        ordinary, refresh = (LegacyReview(**row) for row in snapshot_data["reviews"])
        self.assertEqual((ordinary.round, ordinary.out_path), (first.round, first.out_path))
        self.assertEqual((refresh.round, refresh.reviewed_sha, refresh.main_base_sha),
                         (record.round, _git.head(child), _git.head(self.repo)))
        evidence = snapshot_data["review_evidence"]
        self.assertFalse(evidence[str(ordinary.round)]["gate_only_refresh"])
        self.assertTrue(evidence[str(refresh.round)]["gate_only_refresh"])

        del evidence[str(refresh.round)]
        write_json(snapshot_path, snapshot_data)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main without latest review evidence")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_eligible)

    def test_review_record_without_frozen_objective_evidence_cannot_refresh(self):
        engine, _, _ = self._reviewed_branch()
        _, state = _git.repository(self.repo)
        snapshot_path = _delivery._instance_path(state, "refs/heads/feat/delivery")
        snapshot_data = json.loads(snapshot_path.read_bytes())
        del snapshot_data["review_evidence"]
        write_json(snapshot_path, snapshot_data)
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "FRESH")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertFalse(review.zero_overlap_eligible)
            self.assertIsNone(review.last_passed_round)

    def test_inline_review_evidence_survives_snapshot_rewrite(self):
        _, _, first = self._reviewed_branch()
        _, state = _git.repository(self.repo)
        target = "refs/heads/feat/delivery"
        snapshot_path = _delivery._instance_path(state, target)
        snapshot_data = json.loads(snapshot_path.read_bytes())
        snapshot_data["reviews"][0].update(snapshot_data.pop("review_evidence")[str(first.round)])
        write_json(snapshot_path, snapshot_data)

        snapshot = _delivery.load_branch_snapshot(state, target)
        self.assertEqual(snapshot.reviews, (first,))
        _delivery.save_branch_snapshot(state, snapshot)
        self.assertNotIn("frozen_objective_reviewed", json.loads(snapshot_path.read_bytes())["reviews"][0])
        self.assertEqual(_delivery.load_branch_snapshot(state, target), snapshot)

    def test_plan_refresh_requires_matching_digest_and_supports_legacy_records(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        plan = self.root / "plan.md"
        plan.write_bytes(b"Deliver the feature.\n")
        digest = sha256(plan.read_bytes()).hexdigest()
        engine.branch_configure(self.repo, "delivery", BranchContract(plan=str(plan), agy_session_dir=str(self.root)))
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            record = engine.commit_branch_review(
                self.repo, review, report, frozen_objective_reviewed=True, plan_sha256=digest,
            )
        self.assertEqual(record.plan_sha256, digest)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_eligible)
            self.assertEqual(review.last_plan_sha256, digest)
            for mismatched in (None, sha256(b"Changed plan").hexdigest()):
                with self.assertRaises(BbxError) as error:
                    engine.commit_branch_review(
                        self.repo, review, report, gate_only_refresh=True, plan_sha256=mismatched,
                    )
                self.assertEqual(error.exception.code, "INVALID_REVIEW_REPORT")

        _, state = _git.repository(self.repo)
        snapshot_path = _delivery._instance_path(state, "refs/heads/feat/delivery")
        snapshot_data = json.loads(snapshot_path.read_bytes())
        del snapshot_data["review_evidence"][str(record.round)]["plan_sha256"]
        write_json(snapshot_path, snapshot_data)
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertFalse(review.zero_overlap_eligible)

    def test_sync_merge_with_manual_edit_is_ineligible(self):
        engine, child, _ = self._reviewed_branch()
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        command(child, "merge", "--no-commit", "main")
        (child / "src/protected.txt").write_text("extra edit\n", encoding="utf-8")
        command(child, "commit", "-am", "Sync main and edit")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_eligible)

    def test_clean_sync_merge_is_ineligible_when_merge_base_changes_review_diff(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        for checkout, message in ((self.repo, "Set main defaults"), (child, "Set branch defaults")):
            (checkout / "settings.txt").write_text("enabled\n", encoding="utf-8")
            command(checkout, "add", "settings.txt")
            command(checkout, "commit", "-m", message)
        intermediate = _git.head(child)
        command(child, "rm", "settings.txt")
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child and drop settings")
        with engine.open_branch_review(self.repo, "delivery") as review:
            first = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True}, frozen_objective_reviewed=True,
            )

        command(self.repo, "merge", "--no-edit", intermediate)
        command(child, "merge", "--no-edit", "main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            prior = f"{first.main_base_sha}...{first.reviewed_sha}"
            current = f"{review.main_base_sha}...{review.head_sha}"
            self.assertEqual(command(review.sandbox_cwd, "diff", "--name-only", prior).stdout.splitlines(),
                             ["base.txt"])
            self.assertEqual(command(review.sandbox_cwd, "diff", "--name-only", current).stdout.splitlines(),
                             ["base.txt", "settings.txt"])
            self.assertFalse(review.zero_overlap_eligible)
            self.assertIsNone(review.last_passed_round)

    def test_base_refresh_rejects_overlap_with_source_of_rename(self):
        engine, _, _ = self._reviewed_branch()
        command(self.repo, "mv", "base.txt", "new\nbase.txt")
        command(self.repo, "commit", "-m", "Rename on main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertFalse(review.zero_overlap_eligible)

    def test_gate_only_refresh_requires_latest_aligned_pass_on_current_contract(self):
        engine, _, _ = self._reviewed_branch(aligned=False)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_eligible)
            with self.assertRaises(BbxError):
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main again")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_eligible)
            engine.commit_branch_review(
                self.repo, review, {**report, "verdict": "ISSUES_FOUND"}, frozen_objective_reviewed=True,
            )
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main after issues")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_eligible)
            engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main after pass")
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="New objective"))
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_eligible)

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
