"""Codex coordinator identity, reviewed delivery and lock-free merge confirmation."""

from dataclasses import replace
from hashlib import sha256
import json
from unittest.mock import Mock

from boxes.worktree_occ import WorktreeOccEngine, _git
from boxes.worktree_occ._state import file_lock
from contracts.ports.worktree_contract import POLICY_LOCK_FILE, RUN_LOCKS_SUBDIR, BranchContract, MergeConfirmation
from tests.contracts._occ_test_base import OccTestBase, commit_paths
from vocab import BbxError


class OccCoordinatorExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.contract = BranchContract(goal="Change the title", gate="test -f base.txt", agy_session_dir=str(self.root))

    def configure(self, name="delivery", contract=None, **options):
        return self.engine.branch_configure(self.repo, name, contract or self.contract, **options)

    def change(self, name="delivery"):
        child = self.engine.resolve_child_worktree(self.repo, name).child_wt
        (child / "title").write_text(name, encoding="utf-8")
        commit_paths(child, "Add title", "title")
        return _git.head(child)

    def review(self, name="delivery", *, verdict="PASS", aligned=True, frozen=True, digest=None):
        with self.engine.open_branch_review(self.repo, name) as snapshot:
            return self.engine.commit_branch_review(
                self.repo, snapshot, {"verdict": verdict, "intent_aligned": aligned},
                frozen_objective_reviewed=frozen, plan_sha256=digest,
                review_mode="trunk_final" if snapshot.contract.base_ref == "refs/heads/main" else "subbranch",
            )

    def test_legacy_and_invalid_coordinator(self):
        old = self.configure()
        [path] = self.repo_state.subdir("instances").glob("*.json")
        record = json.loads(path.read_bytes())
        record.pop("coordinator")
        path.write_text(json.dumps(record), encoding="utf-8")
        legacy = self.engine.active_branch(self.repo, "delivery")
        self.assertEqual(legacy.coordinator, "agy")
        self.assertEqual(legacy, old)
        record["coordinator"] = "unknown"
        path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(BbxError) as bad:
            self.engine.active_branch(self.repo, "delivery")
        self.assertEqual(bad.exception.code, "BAD_BRANCH_SNAPSHOT")

    def test_binding_follows_instance_and_parent(self):
        with self.assertRaises(BbxError):
            self.engine.active_branch(self.repo, "delivery")
        with self.assertRaises(BbxError):
            self.configure(coordinator="invalid")
        first = self.configure(coordinator="codex")
        modified = self.configure(contract=replace(self.contract, protect=("docs/**",)))
        self.assertEqual(modified, replace(first, contract_version=2, contract=modified.contract))
        [row] = self.engine.status(self.repo)["branches"]
        self.assertEqual((row["coordinator"], row["instance_id"], row["protect"]),
                         ("codex", first.instance_id, ["docs/**"]))
        with self.assertRaises(BbxError) as immutable:
            self.configure(coordinator="agy")
        self.assertEqual(immutable.exception.code, "COORDINATOR_IMMUTABLE")
        child = replace(self.contract, base_ref="feat/delivery")
        with self.assertRaises(BbxError) as mismatch:
            self.configure("bad", child, coordinator="agy")
        self.assertEqual(mismatch.exception.code, "COORDINATOR_MISMATCH")
        self.assertEqual(self.configure("leaf", child).coordinator, "codex")
        self.assertEqual(self.configure(reset=True).coordinator, "codex")

    def test_agy_requires_registered_aligned_fresh_review_without_codex_confirmation(self):
        command = _git.git
        command(self.repo, "branch", "feat/delivery", self.base)
        with self.assertRaises(BbxError) as absent:
            self.engine.merge_main(self.repo, "delivery", self.base)
        self.assertEqual(absent.exception.code, "CHILD_WORKTREE_REQUIRED")
        self.configure()
        tip = self.change()
        for outcome in (None, {"verdict": "ISSUES_FOUND"}, {"aligned": False}, {"frozen": False}):
            if outcome:
                self.review(**outcome)
            with self.assertRaises(BbxError) as denied:
                self.engine.merge_main(self.repo, "delivery", tip)
            self.assertEqual(denied.exception.code, "DELIVERY_REVIEW_REQUIRED")
        self.review()
        child = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt
        command(child, "commit", "--allow-empty", "-m", "Advance")
        tip = _git.head(child)
        with self.assertRaises(BbxError) as stale:
            self.engine.merge_main(self.repo, "delivery", tip)
        self.assertEqual(stale.exception.code, "DELIVERY_REVIEW_REQUIRED")
        self.review()
        self.engine.merge_main(self.repo, "delivery", tip)
        self.assertEqual(_git.head(self.repo), tip)

    def test_only_reviewed_clean_tip_can_ask_and_approval_is_literal(self):
        branch = self.configure(coordinator="codex")
        tip = self.change()
        approve = Mock(return_value=True)
        for outcome in (None, {"verdict": "ISSUES_FOUND"}, {"aligned": False}, {"frozen": False}):
            with self.subTest(outcome=outcome):
                if outcome:
                    self.review(**outcome)
                with self.assertRaises(BbxError) as review:
                    self.engine.merge_main(self.repo, "delivery", tip, confirm=approve)
                self.assertEqual(review.exception.code, "DELIVERY_REVIEW_REQUIRED")
        last = self.review()
        for sha in (tip[:8], self.base):
            with self.assertRaises(BbxError):
                self.engine.merge_main(self.repo, "delivery", sha, confirm=approve)
        dirty = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt / "dirty"
        dirty.touch()
        with self.assertRaises(BbxError) as error:
            self.engine.merge_main(self.repo, "delivery", tip, confirm=approve)
        self.assertEqual(error.exception.code, "DIRTY_CHILD_WORKTREE")
        dirty.unlink()
        untracked = self.repo / "local"
        untracked.touch()
        with self.assertRaises(BbxError) as error:
            self.engine.merge_main(self.repo, "delivery", tip, confirm=approve)
        self.assertEqual(error.exception.code, "DIRTY_WORKTREE")
        untracked.unlink()
        approve.assert_not_called()
        for confirm in (None, lambda _: False, lambda _: "yes"):
            with self.assertRaises(BbxError) as denied:
                self.engine.merge_main(self.repo, "delivery", tip, confirm=confirm)
            self.assertEqual(denied.exception.code, "MERGE_CONFIRMATION_REQUIRED")
            self.assertEqual(_git.head(self.repo), self.base)
        receipt = self.engine.merge_main(self.repo, "delivery", tip, confirm=approve)
        approve.assert_called_once_with(MergeConfirmation(self.repo, "feat/delivery", branch.instance_id, 1,
                                                         self.base, tip, last.diff_stat, False))
        self.assertEqual(_git.head(self.repo), tip)
        with self.assertRaises(BbxError) as sealed:
            self.engine.active_branch(self.repo, "delivery")
        self.assertEqual(sealed.exception.code, "BRANCH_INSTANCE_SEALED")
        self.assertEqual(self.engine.merge_main(self.repo, "delivery", tip), receipt)

    def test_wait_releases_locks_and_checks_review_instance_and_contract_again(self):
        self.configure(coordinator="codex")
        tip = self.change()
        self.init(self.engine, "one")
        state = self.repo_state
        for change in (lambda: self.review(), lambda: self.configure(contract=replace(self.contract, goal="New")),
                       lambda: self.configure(reset=True, coordinator="agy")):
            self.review()

            def confirm(_):
                with file_lock(state.subdir(RUN_LOCKS_SUBDIR) / "batch.lock", blocking=False):
                    with file_lock(state.root / POLICY_LOCK_FILE, blocking=False):
                        pass
                change()
                return True

            with self.assertRaises(BbxError) as stale:
                self.engine.merge_main(self.repo, "delivery", tip, confirm=confirm)
            self.assertEqual(stale.exception.code, "MERGE_CONFIRMATION_STALE")
            self.assertEqual(_git.head(self.repo), self.base)

    def test_plan_and_base_changed_while_waiting(self):
        plan = self.root / "plan.md"
        plan.write_text("original", encoding="utf-8")
        self.configure(contract=replace(self.contract, plan=str(plan), goal=""), coordinator="codex")
        tip = self.change()
        self.review(digest=sha256(plan.read_bytes()).hexdigest())

        def drift(_):
            plan.write_text("changed", encoding="utf-8")
            return True

        with self.assertRaises(BbxError) as stale:
            self.engine.merge_main(self.repo, "delivery", tip, confirm=drift)
        self.assertEqual(stale.exception.code, "DELIVERY_REVIEW_REQUIRED")
        self.assertEqual(_git.head(self.repo), self.base)
        plan.write_text("original", encoding="utf-8")

        def advance(_):
            (self.repo / "new").touch()
            commit_paths(self.repo, "Advance main", "new")
            return True

        with self.assertRaises(BbxError) as changed:
            self.engine.merge_main(self.repo, "delivery", tip, confirm=advance)
        self.assertEqual(changed.exception.code, "NON_FAST_FORWARD")
        self.assertFalse((self.repo / "title").exists())

    def test_delivery_requires_new_review_and_clean_child_but_preserves_dirty_main(self):
        self.configure(coordinator="codex")
        tip = self.change()
        self.review()
        before = self.engine.active_branch(self.repo, "delivery")
        check = self.engine.verified_delivery
        with self.assertRaises(BbxError) as replay:
            check(self.repo, before, tip)
        self.assertEqual(replay.exception.code, "NEW_REVIEW_REQUIRED")
        self.review(verdict="ISSUES_FOUND")
        with self.assertRaises(BbxError):
            check(self.repo, before, tip)
        expected = self.review()
        for invalid in (self.base, tip[:8]):
            with self.assertRaises(BbxError):
                check(self.repo, before, invalid)
        dirty = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt / "untracked"
        dirty.touch()
        with self.assertRaises(BbxError) as unclean:
            check(self.repo, before, tip)
        self.assertEqual(unclean.exception.code, "DIRTY_CHILD_WORKTREE")
        dirty.unlink()
        (self.repo / "base.txt").write_text("local edits", encoding="utf-8")
        after = self.engine.active_branch(self.repo, "delivery")
        self.assertEqual(check(self.repo, before, tip), expected)
        self.assertEqual(self.engine.active_branch(self.repo, "delivery"), after)
        self.assertEqual((self.repo / "base.txt").read_text(), "local edits")
        self.assertEqual(_git.head(self.repo), self.base)
        self.review(aligned=False)
        with self.assertRaises(BbxError):
            check(self.repo, before, tip)

    def test_delivery_checks_instance_version_and_current_evidence(self):
        plan = self.root / "plan.md"
        plan.write_text("task", encoding="utf-8")
        before = self.configure(contract=replace(self.contract, plan=str(plan), goal=""), coordinator="codex")
        tip = self.change()
        self.review(digest=sha256(plan.read_bytes()).hexdigest())
        plan.write_text("changed", encoding="utf-8")
        with self.assertRaises(BbxError) as drift:
            self.engine.verified_delivery(self.repo, before, tip)
        self.assertEqual(drift.exception.code, "DELIVERY_REVIEW_REQUIRED")
        updated = self.configure()
        self.review()
        with self.assertRaises(BbxError) as version:
            self.engine.verified_delivery(self.repo, before, tip)
        self.assertEqual(version.exception.code, "BRANCH_INSTANCE_MISMATCH")
        fresh = self.configure(reset=True)
        self.review()
        with self.assertRaises(BbxError) as identity:
            self.engine.verified_delivery(self.repo, updated, tip)
        self.assertEqual(identity.exception.code, "BRANCH_INSTANCE_MISMATCH")
        (self.repo / "advance").touch()
        commit_paths(self.repo, "Advance main", "advance")
        with self.assertRaises(BbxError) as stale:
            self.engine.verified_delivery(self.repo, fresh, tip)
        self.assertEqual(stale.exception.code, "DELIVERY_REVIEW_REQUIRED")

    def test_child_delivery_requires_clean_matching_tip_without_review(self):
        self.configure(coordinator="codex")
        before = self.configure("leaf", replace(self.contract, base_ref="feat/delivery"))
        tip = self.change("leaf")
        self.assertIsNone(self.engine.verified_delivery(self.repo, before, tip))
        with self.assertRaises(BbxError) as wrong:
            self.engine.verified_delivery(self.repo, before, self.base)
        self.assertEqual(wrong.exception.code, "CHILD_SHA_MISMATCH")
        dirty = self.engine.resolve_child_worktree(self.repo, "leaf").child_wt / "untracked"
        dirty.touch()
        with self.assertRaises(BbxError) as unclean:
            self.engine.verified_delivery(self.repo, before, tip)
        self.assertEqual(unclean.exception.code, "DIRTY_CHILD_WORKTREE")
        dirty.unlink()
        self.review("leaf")
        self.configure(contract=replace(self.contract, goal="New parent"))
        self.assertIsNone(self.engine.verified_delivery(self.repo, before, tip))
        self.review("leaf")
        merged = self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertTrue(merged["merged_child"]["review_passed"])
        with self.assertRaises(BbxError) as sealed:
            self.engine.verified_delivery(self.repo, before, tip)
        self.assertEqual(sealed.exception.code, "BRANCH_INSTANCE_SEALED")
        self.assertEqual(_git.head(self.repo), self.base)
