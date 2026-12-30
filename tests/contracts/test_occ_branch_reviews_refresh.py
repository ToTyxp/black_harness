"""Review refresh and synchronization evidence for delivery branch snapshots."""

from collections import namedtuple
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _clones, _snapshots, _git, _review
from boxes.worktree_occ._state import write_json
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError


def split_reviews(data):
    index = {}
    for row in data["reviews"]:
        entry = {key: row[key] for key in _snapshots._REVIEW_BINDING}
        entry.update({key: row.pop(key) for key in _snapshots._REVIEW_EVIDENCE_FIELDS})
        index[str(row["round"])] = entry
    data["review_evidence"] = index


class OccBranchReviewRefreshExam(OccTestBase):
    def _reviewed_branch(self, *, aligned=True):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "base.txt").write_text("child\n", encoding="utf-8")
        command(child, "commit", "-am", "Change child")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_sync_proven)
            record = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": aligned}, frozen_objective_reviewed=True,
                review_mode="trunk_final",
            )
        return engine, child, record

    def test_clean_sync_merge_can_archive_a_gate_only_refresh(self):
        engine, child, first = self._reviewed_branch()
        self.assertFalse(first.gate_only_refresh)
        (self.repo / "src/protected.txt").write_text("main\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        command(child, "merge", "--no-edit", "main")
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].round, first.round)
            self.assertFalse(review.base_refresh_only)
            with self.assertRaises(BbxError) as missing_mode:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            self.assertEqual(missing_mode.exception.code, "INVALID_REVIEW_REPORT")
            record = engine.commit_branch_review(
                self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip",
                prior_reviewed_sha=first.reviewed_sha,
            )
            self.assertEqual((record.reviewed_sha, record.main_base_sha), (_git.head(child), _git.head(self.repo)))
            self.assertTrue(record.gate_only_refresh)
            self.assertTrue(record.frozen_objective_reviewed)
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        [branch] = engine.status(self.repo)["branches"]
        self.assertEqual(branch["review_status"], "FRESH")
        self.assertIs(branch["latest_review"]["gate_only_refresh"], True)

        state = self.repo_state
        snapshot_path = _snapshots._instance_path(state, review.target_ref)
        snapshot_data = json.loads(snapshot_path.read_bytes())
        split_reviews(snapshot_data)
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
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertFalse(review.reviews[-1].frozen_objective_reviewed)

    def test_git_sync_proof_is_independent_of_frozen_objective_evidence(self):
        engine, _, _ = self._reviewed_branch()
        state = self.repo_state
        snapshot_path = _snapshots._instance_path(state, "refs/heads/feat/delivery")
        snapshot_data = json.loads(snapshot_path.read_bytes())
        split_reviews(snapshot_data)
        del snapshot_data["review_evidence"]
        write_json(snapshot_path, snapshot_data)
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "UNREVIEWED")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertFalse(review.reviews[-1].frozen_objective_reviewed)

    def test_review_timings_stay_in_intervals_and_follow_each_archive_into_history(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        self.run_and_stage(engine, "one")
        verified = engine.land_batch(self.repo, "batch")["landed_oid"]
        report = {"verdict": "ISSUES_FOUND", "intent_aligned": True}
        cases = (
            ({"preflight_gate_ms": True, "review_llm_ms": -1}, {}),
            ({"preflight_gate_ms": 2.5, "review_llm_ms": 0}, {"review_llm_ms": 0}),
            ({"preflight_gate_ms": 17, "review_llm_ms": 83}, {"preflight_gate_ms": 17, "review_llm_ms": 83}),
        )
        expected = {}
        for supplied, durations in cases:
            with engine.open_branch_review(self.repo, "delivery") as review:
                self.assertEqual(review.head_sha, verified)
                record = engine.commit_branch_review(self.repo, review, report, **supplied)
                expected[record.out_path] = {"started_at": review.started_at, **durations}
                self.assertEqual(json.loads(Path(record.out_path).read_bytes()), report)

        self.approve_delivery(engine)
        path = _snapshots._instance_path(self.repo_state, review.target_ref)
        data = json.loads(path.read_bytes())
        self.assertNotIn("review_evidence", data)
        intervals = data["gate_evidence"]["review_times"]
        approval = data["reviews"][-1]
        self.assertEqual((approval["reviewed_sha"], approval["verdict"]), (verified, "PASS"))
        self.assertNotIn(approval["out_path"], expected)
        expected[approval["out_path"]] = {"started_at": intervals[approval["out_path"]]["started_at"]}
        self.assertEqual(intervals.keys(), expected.keys())
        for row in data["reviews"]:
            self.assertTrue({"preflight_gate_ms", "review_llm_ms"}.isdisjoint(row))
            out = row["out_path"]
            self.assertTrue(intervals[out]["ended_at"])
            expected[out]["ended_at"] = intervals[out]["ended_at"]
            self.assertEqual(intervals[out], expected[out])

        # Persisted timing evidence is independently checked when publishing history.
        intervals[data["reviews"][0]["out_path"]].update(preflight_gate_ms=-1, review_llm_ms=False)
        write_json(path, data)
        receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        history = json.loads(Path(receipt.merge_record).with_suffix(".history").read_bytes())
        self.assertEqual([row["out_path"] for row in history["reviews"]], list(expected))
        for row in history["reviews"]:
            keys = ("started_at", "ended_at", "preflight_gate_ms", "review_llm_ms")
            self.assertEqual({key: row[key] for key in keys if key in row}, expected[row["out_path"]])

    def test_inline_review_evidence_survives_snapshot_rewrite(self):
        _, _, first = self._reviewed_branch()
        state = self.repo_state
        target = "refs/heads/feat/delivery"
        snapshot_path = _snapshots._instance_path(state, target)
        snapshot_data = json.loads(snapshot_path.read_bytes())
        self.assertNotIn("review_evidence", snapshot_data)
        split_reviews(snapshot_data)
        write_json(snapshot_path, snapshot_data)

        snapshot = _snapshots.load_branch_snapshot(state, target)
        self.assertEqual(snapshot.reviews, (first,))
        _snapshots.save_branch_snapshot(state, snapshot)
        self.assertIn("frozen_objective_reviewed", json.loads(snapshot_path.read_bytes())["reviews"][0])
        self.assertEqual(_snapshots.load_branch_snapshot(state, target), snapshot)

    def test_archive_rejects_rebinding_a_refresh_or_stale_semantic_evidence(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        plan = self.root / "plan.md"
        plan.write_bytes(b"v1")
        engine.branch_configure(self.repo, "delivery", BranchContract(plan=str(plan), agy_session_dir=str(self.root)))
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            def reject(mode, digest, *, refresh=False):
                with self.assertRaises(BbxError) as error:
                    engine.commit_branch_review(self.repo, review, report, gate_only_refresh=refresh,
                                                review_mode=mode, plan_sha256=digest)
                self.assertEqual(error.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")

            reject("trunk_final", None)
            reject("trunk_final", sha256(b"stale").hexdigest())
            plan.write_bytes(b"v2")
            reject("gate_only_skip", sha256(b"v2").hexdigest(), refresh=True)
            reject("trunk_final", review.plan_sha256)
        self.assertEqual(engine.active_branch(self.repo, "delivery").reviews, ())

    def test_plan_refresh_requires_matching_digest_and_supports_legacy_records(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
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
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].plan_sha256, digest)
            for mismatched in (None, sha256(b"Changed plan").hexdigest()):
                with self.assertRaises(BbxError) as error:
                    engine.commit_branch_review(
                        self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip",
                        plan_sha256=mismatched,
                    )
                self.assertEqual(error.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")

        state = self.repo_state
        snapshot_path = _snapshots._instance_path(state, "refs/heads/feat/delivery")
        snapshot_data = json.loads(snapshot_path.read_bytes())
        split_reviews(snapshot_data)
        del snapshot_data["review_evidence"][str(record.round)]["plan_sha256"]
        write_json(snapshot_path, snapshot_data)
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertIsNone(review.reviews[-1].plan_sha256)

    def test_sync_merge_with_manual_edit_is_ineligible(self):
        engine, child, _ = self._reviewed_branch()
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        command(child, "merge", "--no-commit", "main")
        (child / "src/protected.txt").write_text("extra edit\n", encoding="utf-8")
        command(child, "commit", "-am", "Sync main and edit")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_sync_proven)

    def test_clean_sync_merge_is_ineligible_when_merge_base_changes_review_diff(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Review", agy_session_dir=str(self.root)))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        for checkout, message in ((self.repo, "Set main defaults"), (child, "Set branch defaults")):
            (checkout / "settings.txt").write_text("enabled\n", encoding="utf-8")
            commit_paths(checkout, message, "settings.txt")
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
            self.assertFalse(review.zero_overlap_sync_proven)
            self.assertEqual(review.prior_reviewed_sha, first.reviewed_sha)

    def test_base_refresh_rejects_overlap_with_source_of_rename(self):
        engine, _, _ = self._reviewed_branch()
        command(self.repo, "mv", "base.txt", "new\nbase.txt")
        command(self.repo, "commit", "-m", "Rename on main")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.base_refresh_only)
            self.assertFalse(review.zero_overlap_sync_proven)

    def test_sync_proof_and_review_history_are_independent_and_version_bound(self):
        engine, _, _ = self._reviewed_branch(aligned=False)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        report = {"verdict": "PASS", "intent_aligned": True}
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertFalse(review.reviews[-1].intent_aligned)
            engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main again")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            engine.commit_branch_review(
                self.repo, review, {**report, "verdict": "ISSUES_FOUND"}, frozen_objective_reviewed=True,
            )
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main after issues")
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.reviews[-1].verdict, "ISSUES_FOUND")
            engine.commit_branch_review(self.repo, review, report, frozen_objective_reviewed=True)
        command(self.repo, "commit", "--allow-empty", "-m", "Advance main after pass")
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="New objective"))
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertFalse(review.zero_overlap_sync_proven)
            self.assertIsNone(review.prior_reviewed_sha)
            self.assertNotEqual(review.reviews[-1].contract_version, review.contract_version)

    def test_amended_prior_commit_missing_from_isolated_clone_allows_full_trunk_review(self):
        engine, child, first = self._reviewed_branch()
        (child / "base.txt").write_text("amended child\n", encoding="utf-8")
        command(child, "commit", "--amend", "-am", "Amend reviewed commit")
        with (patch.object(_clones, "_plain_objects", return_value=False),
              engine.open_branch_review(self.repo, "delivery") as review):
            self.assertFalse(_git.commit_exists(review.sandbox_cwd, first.reviewed_sha))
            self.assertEqual(review.prior_reviewed_sha, first.reviewed_sha)
            self.assertFalse(review.incremental_ancestor_valid)
            self.assertEqual(review.incremental_changed_files, ())
            self.assertFalse(review.zero_overlap_sync_proven)
            self.assertIsNone(review.prior_merge_base_sha)
            self.assertEqual(review.prior_covered_landings, ())
            second = engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                review_mode="trunk_final", frozen_objective_reviewed=True,
            )
            self.assertEqual(second.round, 2)
        self.assertEqual(engine.status(self.repo)["branches"][0]["review_status"], "FRESH")

    def test_optional_ancestor_propagates_git_execution_errors_without_masking(self):
        engine, child, _ = self._reviewed_branch()
        (child / "base.txt").write_text("next\n", encoding="utf-8")
        command(child, "commit", "-am", "Advance child")
        real_git = _git.git

        def fail_rev_parse(repo, *args, **kwargs):
            if args[:3] == ("rev-parse", "--verify", "--quiet"):
                return real_git(self.root, *args, **kwargs)
            return real_git(repo, *args, **kwargs)

        with patch.object(_git, "git", side_effect=fail_rev_parse):
            with self.assertRaises(BbxError) as failure:
                with engine.open_branch_review(self.repo, "delivery"):
                    self.fail("Expected GIT_FAILED on rev-parse execution error")
            self.assertEqual(failure.exception.code, "GIT_FAILED")

    def test_open_branch_review_memoizes_commit_queries_within_single_snapshot_only(self):
        engine, child, _ = self._reviewed_branch()
        (self.repo / "upstream.txt").write_text("main change\n", encoding="utf-8")
        commit_paths(self.repo, "Advance main", "upstream.txt")
        command(child, "merge", "--no-edit", "main")

        merge_base_pairs = []
        real_umb = _review._unique_merge_base

        def record_umb(repo, base, head):
            merge_base_pairs.append(tuple(sorted((base, head))))
            return real_umb(repo, base, head)

        with (patch.object(_review, "_unique_merge_base", side_effect=record_umb),
              engine.open_branch_review(self.repo, "delivery") as first_sync):
            self.assertTrue(first_sync.zero_overlap_sync_proven)
            self.assertEqual(len(merge_base_pairs), len(set(merge_base_pairs)))
            first_pairs = list(merge_base_pairs)
            engine.commit_branch_review(
                self.repo, first_sync, {"verdict": "PASS", "intent_aligned": True},
                gate_only_refresh=True, review_mode="gate_only_skip",
                prior_reviewed_sha=first_sync.prior_reviewed_sha,
            )

        # Advancing and syncing main again starts a fresh checkout with zero cross-call memoization.
        (self.repo / "upstream2.txt").write_text("second main change\n", encoding="utf-8")
        commit_paths(self.repo, "Advance main again", "upstream2.txt")
        command(child, "merge", "--no-edit", "main")
        merge_base_pairs.clear()
        with (patch.object(_review, "_unique_merge_base", side_effect=record_umb),
              engine.open_branch_review(self.repo, "delivery") as second_sync):
            self.assertTrue(second_sync.zero_overlap_sync_proven)
            self.assertEqual(len(merge_base_pairs), len(set(merge_base_pairs)))
            self.assertNotEqual(second_sync.main_base_sha, first_sync.main_base_sha)
            self.assertTrue(merge_base_pairs and merge_base_pairs != first_pairs)


if __name__ == "__main__":
    unittest.main()
