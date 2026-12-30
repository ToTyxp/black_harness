"""Plan tree review history, integration evidence, and snapshot replay."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import _git, _merge, _snapshots
from boxes.worktree_occ._state import write_json
from tests.contracts._occ_plan_tree_base import _OccPlanTreeBase
from tests.contracts._occ_test_base import command, commit_paths
from vocab import BbxError


class OccPlanTreeReviewExam(_OccPlanTreeBase):
    def test_trunk_skip_and_derived_incremental_require_semantic_review(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "feature.txt")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        report = {"verdict": "PASS", "intent_aligned": True}
        for mode in ("gate_only_skip", "incremental"):
            with self.subTest(mode=mode):
                if mode == "incremental":
                    verified = self.change(self.parent, "extra.txt")
                with self.engine.open_branch_review(self.repo, "plan") as review:
                    self.engine.commit_branch_review(
                        self.repo, review, report, review_mode=mode, gate_only_refresh=mode == "gate_only_skip",
                        frozen_objective_reviewed=True, prior_reviewed_sha=review.prior_reviewed_sha,
                    )
                status = next(row for row in self.engine.status(self.repo)["branches"]
                              if row["target_ref"] == self.parent_ref)
                self.assertEqual(status["review_status"], "UNREVIEWED")
                with self.assertRaises(BbxError) as denied:
                    self.engine.merge_main(self.repo, "plan", verified)
                self.assertEqual(denied.exception.code, "DELIVERY_REVIEW_REQUIRED")
                self.assertEqual(_git.head(self.repo), self.base)

    def test_sibling_sync_preserves_chain_and_archive_checks_history_and_base(self):
        protected = replace(self.parent_contract, protect=("upstream*.txt",))
        self.engine.branch_configure(self.repo, "plan", protected)
        first = self.add_child("plan--one")
        second = self.add_child("plan--two")
        one = self.change(first, "one.txt")
        self.change(second, "two.txt")
        self.engine.merge_branch(self.repo, "plan--one", one, cleanup=True)
        command(second, "merge", "--no-edit", self.parent_ref)
        two = _git.head(second)
        self.engine.merge_branch(self.repo, "plan--two", two)

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.merged_children_chain_valid)
            self.assertEqual([row.parent_after for row in review.merged_children], [one, two])
            self.review("plan", "ISSUES_FOUND")
            with self.assertRaises(BbxError) as stale:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.reviews[-1].verdict, "ISSUES_FOUND")
            self.assertTrue(review.merged_children_chain_valid)

        self.review("plan")
        self.change(self.repo, "upstream.txt")
        command(self.parent, "merge", "--no-edit", "main")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.trunk_direct_commit_files, ())
            self.change(self.repo, "upstream-again.txt")
            with self.assertRaises(BbxError) as stale_base:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale_base.exception.code, "BRANCH_REVIEW_CAS_FAILED")

    def test_prior_review_covers_only_landings_before_the_reviewed_integration(self):
        one = self.change(self.add_child("one"), "one.txt")
        self.engine.merge_branch(self.repo, "one", one)
        self.change(self.parent, "integration.txt")
        self.review("plan")
        two = self.change(self.add_child("two"), "two.txt")
        self.change(self.parent, "fix.txt")
        self.engine.merge_branch(self.repo, "two", two)
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertNotEqual(facts.merged_children[-1].parent_after, two)
            self.assertEqual(facts.prior_covered_landings, (one,))

    def test_direct_deletion_after_upstream_sync_survives_equal_interval_trees(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.engine.merge_branch(self.repo, "leaf", tip)
        self.change(self.repo, "upstream.txt")
        command(self.parent, "merge", "--no-edit", "main")
        command(self.parent, "rm", "upstream.txt")
        command(self.parent, "commit", "-m", "Drop upstream file")
        self.assertEqual(_git.diff_paths(self.parent, tip, "HEAD"), ())
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.trunk_direct_commit_files, ("upstream.txt",))

    def test_direct_interval_excludes_clean_sync_but_includes_discarded_upstream_changes(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.engine.merge_branch(self.repo, "leaf", tip)
        self.change(self.repo, "synced.txt")
        command(self.parent, "merge", "--no-edit", "main")
        self.change(self.repo, "discarded.txt")
        command(self.parent, "merge", "--no-edit", "-s", "ours", "main")
        child = self.add_child("second")
        second = self.change(child, "second.txt")
        self.engine.merge_branch(self.repo, "second", second)
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertEqual(facts.trunk_direct_commit_files, ("discarded.txt",))

    def test_review_history_preserves_objective_evidence_and_rejects_stale_plan(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Integrate one.txt.\n")
        digest = sha256(plan.read_bytes()).hexdigest()
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, plan=str(plan)))
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        self.review("plan", "ISSUES_FOUND", plan_sha256=digest)

        for frozen, aligned in ((False, True), (True, False)):
            with self.engine.open_branch_review(self.repo, "plan") as review:
                self.engine.commit_branch_review(
                    self.repo, review, {"verdict": "PASS", "intent_aligned": aligned},
                    frozen_objective_reviewed=frozen, plan_sha256=digest,
                )
        for evidence in (None, sha256(b"Different plan").hexdigest()):
            with self.subTest(evidence=evidence), self.assertRaises(BbxError) as stale:
                self.review("plan", plan_sha256=evidence)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")
        self.review("plan", plan_sha256=digest)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual([(r.verdict, r.intent_aligned, r.frozen_objective_reviewed) for r in review.reviews], [
                ("ISSUES_FOUND", True, True), ("PASS", True, False), ("PASS", False, True), ("PASS", True, True),
            ])
            self.assertTrue(all(r.plan_sha256 == digest for r in review.reviews))

    def test_trunk_contract_update_invalidates_review_and_preserves_merge_facts(self):
        first = self.add_child("plan--one")
        one = self.change(first, "one.txt")
        self.engine.merge_branch(self.repo, "plan--one", one)

        with self.engine.open_branch_review(self.repo, "plan") as review:
            updated = self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, goal="New goal"))
            self.assertEqual(updated.contract_version, review.contract_version + 1)
            self.assertEqual(updated.merged_children, review.merged_children)
            with self.assertRaises(BbxError) as stale:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.merged_children, updated.merged_children)
        second = self.add_child("plan--two")
        two = self.change(second, "two.txt")
        merged = self.engine.merge_branch(self.repo, "plan--two", two)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.merged_children, (*updated.merged_children, merged.merged_child))

    def test_parallel_children_recover_exact_two_parent_commit_and_track_direct_intervals(self):
        self.change(self.parent, "contract.txt")
        first = self.add_child("one")
        second = self.add_child("two")
        third = self.add_child("three")
        one = self.change(first, "one.txt")
        two = self.change(second, "two.txt")
        (third / "one.txt").write_text("parallel change\n")
        commit_paths(third, "Competing change", "one.txt")
        three = _git.head(third)
        ff = self.engine.merge_branch(self.repo, "one", one)
        self.assertEqual(ff.main_after, one)
        self.assertEqual(set(asdict(ff.timing)), {"child_gate_ms", "merge_construct_ms", "cas_checkout_ms"})
        (self.parent / "one.txt").write_text("integration\n")
        commit_paths(self.parent, "Integrate one", "one.txt")
        before = _git.head(self.parent)
        with self.interrupt_after_checkout(self.parent), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "two", two)
        [pending] = self.repo_state.subdir("merges").glob(".*.pending")
        journal = json.loads(pending.read_bytes())
        after = journal["main_after"]
        self.assertNotEqual(after, two)
        self.assertEqual(journal["verified_sha"], two)
        self.assertEqual(_git.head(self.parent), before)
        self.assertTrue((self.parent / "two.txt").exists())
        wrong = _git.line(self.repo, "commit-tree", f"{after}^{{tree}}", "-p", before, "-p", three, "-m", "Wrong source")
        write_json(pending, {**journal, "main_after": wrong})
        with self.assertRaises(BbxError) as mismatch:
            self.engine.merge_branch(self.repo, "two", two)
        self.assertEqual(mismatch.exception.code, "MERGE_RECORD_CONFLICT")
        write_json(pending, journal)
        self.assertEqual(_git.ref_oid(self.repo, f"refs/bbx/v10/pending-merges/{two}"), after)
        with (patch.object(_merge, "_merge_commit", side_effect=AssertionError("reconstructed merge")),
              self.verifier(return_value=0) as gate):
            with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                self.engine.merge_branch(self.repo, "two", two)
            gate.assert_called_once()
            self.assertEqual(_git.head(self.parent), after)
            self.assertEqual(_git.line(self.repo, "show", "-s", "--format=%P", after), f"{before} {two}")
            receipt = self.engine.merge_branch(self.repo, "two", two)
            self.assertEqual(receipt, self.engine.merge_branch(self.repo, "two", two))
        self.assertFalse(pending.exists())
        self.assertIsNone(_git.ref_oid(self.repo, f"refs/bbx/v10/pending-merges/{two}"))
        self.assertEqual(receipt.main_after, after)
        self.assertEqual(receipt.verified_sha, two)
        self.assertEqual(receipt.merged_child.merge_parents, (before, two))
        self.assertEqual(set(asdict(receipt.timing)), set(asdict(ff.timing)))
        (self.parent / "two.txt").write_text("follow up\n")
        commit_paths(self.parent, "Integrate two", "two.txt")
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.trunk_direct_commit_files, ("contract.txt", "one.txt", "two.txt"))
            self.assertFalse(facts.has_direct_branch_runs)
            a, b = facts.merged_children
            self.assertEqual((a.changed_files, b.changed_files), (("one.txt",), ("two.txt",)))
            self.assertEqual(b.merge_parents, (before, two))
            self.assertEqual((b.verified_sha, b.parent_after), (two, after))
        with self.assertRaises(BbxError) as caught:
            self.engine.merge_branch(self.repo, "three", three)
        self.assertEqual(caught.exception.code, "MERGE_OVERLAP_REQUIRES_SYNC")
        self.assertEqual(caught.exception.details["overlap_files"], ["one.txt"])

    def test_legacy_child_journal_receipt_and_snapshot_replay(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "leaf", tip)
        pending, = self.repo_state.subdir("merges").glob(".*.pending")
        journal = json.loads(pending.read_bytes())
        retired = dict(review_passed=True, review_out_path="old.json", parent_contract_version=1,
                       parent_plan_sha256=None, parent_instance_id=journal["parent_instance_id"])
        legacy = {**journal["merged_child"], **retired}
        self.assertEqual(len(legacy), 12)
        write_json(pending, {**journal, "merged_child": {**legacy, "parent_contract_version": True}})
        with self.assertRaises(BbxError) as invalid:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(invalid.exception.code, "BAD_BRANCH_SNAPSHOT")
        self.assertTrue(pending.exists())
        write_json(pending, {**journal, "merged_child": legacy})
        receipt = self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertFalse(pending.exists())
        path = Path(receipt.merge_record)
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["merged_child"], journal["merged_child"])
        self.assertEqual(receipt.parent_instance_id, retired["parent_instance_id"])
        write_json(path, {**saved, "merged_child": legacy})
        instance = _snapshots._instance_path(self.repo_state, self.parent_ref)
        data = json.loads(instance.read_bytes())
        data["merged_children"] = [legacy]
        self.assertNotIn("child_evidence", data)
        write_json(instance, data)
        for _ in range(2):
            self.assertEqual(self.engine.merge_branch(self.repo, "leaf", tip), receipt)
            self.assertEqual(self.engine.active_branch(self.repo, "plan").merged_children, (receipt.merged_child,))
        for bad in ({"extra": None}, {"review_passed": 1}, {"review_out_path": False},
                    {"parent_contract_version": True}, {"parent_plan_sha256": []}, {"parent_instance_id": 1}):
            with self.subTest(bad=bad):
                corrupt = {**legacy, **bad}
                write_json(path, {**saved, "merged_child": corrupt})
                with self.assertRaises(BbxError) as invalid:
                    self.engine.merge_branch(self.repo, "leaf", tip)
                self.assertEqual(invalid.exception.code, "BAD_BRANCH_SNAPSHOT")
                with self.assertRaises(BbxError) as invalid:
                    self.engine.status(self.repo)
                self.assertEqual(invalid.exception.code, "BAD_BRANCH_SNAPSHOT")
                write_json(instance, {**data, "merged_children": [corrupt]})
                with self.assertRaises(BbxError) as invalid:
                    self.engine.active_branch(self.repo, "plan")
                self.assertEqual(invalid.exception.code, "BAD_BRANCH_SNAPSHOT")
                write_json(instance, data)

    def test_child_snapshot_shape_and_stale_index_recompute(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.engine.merge_branch(self.repo, "leaf", tip)
        path = _snapshots._instance_path(self.repo_state, self.parent_ref)
        original = path.read_bytes()
        self.engine.status(self.repo)
        self.assertEqual(path.read_bytes(), original)
        data = json.loads(original)
        [row] = data["merged_children"]
        self.assertEqual(row["changed_files"], ["leaf.txt"])
        self.assertNotIn("child_evidence", data)
        entry = {key: row[key] for key in ("instance_id", "parent_before")}
        entry.update({key: row.pop(key) for key in ("changed_files", "merge_parents")})
        data["child_evidence"] = {f"{tip}:{tip}": entry}
        self.assertEqual(set(row), {"child_ref", "instance_id", "verified_sha", "parent_before", "parent_after"})
        self.assertEqual(set(entry), {"instance_id", "parent_before", "changed_files", "merge_parents"})
        row.update(review_passed=True, parent_contract_version=1, parent_plan_sha256=None, parent_instance_id="old")
        entry["review_out_path"] = 1
        write_json(path, data)
        with self.assertRaises(BbxError) as invalid:
            self.engine.active_branch(self.repo, "plan")
        self.assertEqual(invalid.exception.code, "BAD_BRANCH_SNAPSHOT")
        entry["review_out_path"] = "old.json"
        write_json(path, data)
        self.assertEqual(self.engine.active_branch(self.repo, "plan").merged_children[0].changed_files, ("leaf.txt",))
        entry["changed_files"] = ["stale"]
        self.assertNotEqual(row["parent_before"], tip)
        for mismatch, key, evidence in (
            ("index_key", f"{tip}:{self.base}", entry),
            ("parent_before", f"{tip}:{tip}", {**entry, "parent_before": tip}),
        ):
            with self.subTest(mismatch=mismatch):
                data["child_evidence"] = {key: evidence}
                write_json(path, data)
                stale = path.read_bytes()
                [stored] = self.engine.active_branch(self.repo, "plan").merged_children
                self.assertEqual(stored.changed_files, ())
                self.assertEqual(path.read_bytes(), stale)
                with self.engine.open_branch_review(self.repo, "plan") as facts:
                    self.assertTrue(facts.merged_children_chain_valid)
                    self.assertEqual(facts.merged_children[0].changed_files, ("leaf.txt",))
                self.assertEqual(path.read_bytes(), stale)
