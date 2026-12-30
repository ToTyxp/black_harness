"""Plan tree configuration, merge recovery, and aggregate review evidence."""

from dataclasses import replace
from inspect import Parameter, signature
import json
from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import _snapshots, _git, _lease_state, _merge
from boxes.worktree_occ._state import file_lock, write_json
from contracts.ports.worktree_contract import POLICY_LOCK_FILE, WorktreeOccPort
from tests.contracts._occ_plan_tree_base import _OccPlanTreeBase
from tests.contracts._occ_test_base import command, commit_paths
from vocab import BbxError


class OccPlanTreeMergeExam(_OccPlanTreeBase):
    def test_child_base_is_frozen_and_used_for_creation_review_and_status(self):
        base_specified = signature(WorktreeOccPort.branch_configure).parameters["base_specified"]
        self.assertEqual(base_specified.kind, Parameter.KEYWORD_ONLY)
        self.assertIsNone(base_specified.default)
        parent_head = self.change(self.parent, "parent.txt")
        child = self.add_child("plan--one")
        self.assertEqual(_git.head(child), parent_head)
        self.assertEqual(self.engine.resolve_child_worktree(self.repo, "plan--one").base_ref, self.parent_ref)
        updated = self.engine.branch_configure(self.repo, "plan--one", self.parent_contract)
        self.assertEqual(updated.contract.base_ref, self.parent_ref)
        with self.assertRaises(BbxError) as immutable:
            self.engine.branch_configure(self.repo, "plan--one", self.parent_contract, base_specified=True)
        self.assertEqual(immutable.exception.code, "BASE_BRANCH_IMMUTABLE")
        with self.assertRaises(BbxError) as cycle:
            self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, base_ref="feat/plan--one"),
                                         reset=True)
        self.assertEqual(cycle.exception.code, "BASE_BRANCH_CYCLE")

        with patch("boxes.worktree_occ._review.cow_sandbox_at") as checkout:
            with self.assertRaises(BbxError) as denied:
                self.review("plan--one")
            checkout.assert_not_called()
        self.assertEqual((denied.exception.code, denied.exception.exit_code), ("SUBBRANCH_REVIEW_DISALLOWED", 2))
        with self.engine.open_branch_review(self.repo, "plan") as trunk:
            for forged in (replace(trunk, base_ref=self.parent_ref),
                           replace(trunk, target_ref=self.parent_ref + "--one")):
                with self.assertRaises(BbxError) as denied:
                    self.engine.commit_branch_review(self.repo, forged, {"verdict": "PASS", "intent_aligned": True})
                self.assertEqual(denied.exception.code, "SUBBRANCH_REVIEW_DISALLOWED")
                self.assertEqual(denied.exception.exit_code, 2)
        status = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
        self.assertEqual(status["feat/plan--one"]["base_sha"], parent_head)
        self.assertEqual(status["feat/plan--one"]["review_status"], "UNREVIEWED")

    def landed_child(self):
        child = self.add_child("plan--one")
        receipt = self.engine.submit(
            self.repo, branch="plan--one", request_id="leaf", run_id="child-run", default_verify_cmd="test -f base.txt",
            slices=[{"slice_id": "leaf", "intent": "Add leaf", "scope": {"allowed": ["src/**"]}}],
        )
        [ticket] = receipt.tickets
        key = ticket.lease_id
        self.engine.run_job(self.repo, lease_id=key, generation=ticket.generation)
        result = self.engine.wait_any(self.repo, branch="plan--one", lease_ids=[key], timeout_sec=0)
        self.assertEqual(result["state"], "ABSORBED", result)
        return child, result["landed_oid"]

    def test_delegation_recovers_included_child_while_unrelated_merge_is_pending(self):
        _, verified = self.landed_child()
        self.engine.branch_configure(self.repo, "other", self.parent_contract)
        self.engine.branch_configure(self.repo, "other--two", replace(self.child_contract, base_ref="feat/other"))
        other_tip = self.change(self.checkout("other--two"), "other.txt")
        with self.interrupt_after_checkout(self.checkout("other")), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "other--two", other_tip)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "plan--one", verified)

        state = self.repo_state
        records = state.subdir("merges")
        included = records / f".{verified}.pending"
        unrelated = records / f".{other_tip}.pending"
        self.assertEqual(json.loads(included.read_bytes())["run_ids"], ["child-run"])
        before = unrelated.read_bytes()
        opened = self.engine.open_delegation(self.repo, branch="plan", deputy_id="docs", allow=["docs/**"],
                                             goal="Document plan", gate="true")
        self.assertEqual(opened["base_sha"], verified)
        self.assertEqual(state.run("child-run")["merged_verified_sha"], verified)
        self.assertFalse(included.exists())
        self.assertEqual(unrelated.read_bytes(), before)

    def test_merge_recovery_updates_parent_then_main_and_gc(self):
        child, verified = self.landed_child()
        worker = Path(self.engine.status(self.repo, "child-run")["run"]["slices"]["leaf"]["wt_real"])
        with self.assertRaises(BbxError) as wrong_route:
            self.engine.merge_main(self.repo, "plan--one", verified)
        self.assertEqual(wrong_route.exception.code, "SUBBRANCH_USE_MERGE_BRANCH")
        (self.parent / "untracked").touch()
        with self.assertRaises(BbxError) as dirty:
            self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(dirty.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(_git.head(self.parent), self.base)
        (self.parent / "untracked").unlink()
        with self.interrupt_after_checkout(self.parent), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(_git.head(self.parent), self.base)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(_git.head(self.parent), verified)
        self.assertTrue((self.parent / "src/leaf.txt").exists())
        self.assertEqual(_git.head(self.repo), self.base)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.merged_children_chain_valid)
            self.assertEqual(review.trunk_direct_commit_files, ())
            self.assertFalse(review.has_direct_branch_runs)
            self.assertFalse(child.exists())
            gate = self.engine.verify_checkout(review.sandbox_cwd, review.contract.gate)
            self.assertTrue(gate.ok, gate)
            self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                             frozen_objective_reviewed=True, review_mode="trunk_final")

        receipt = self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(receipt.dest_ref, self.parent_ref)
        [child_record] = self.engine.branch_configure(self.repo, "plan", self.parent_contract).merged_children
        self.assertEqual(child_record, receipt.merged_child)
        self.assertEqual(child_record.parent_before, self.base)
        self.assertEqual(child_record.parent_after, verified)
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_clones"], [])
        self.engine.merge_main(self.repo, "plan", verified, cleanup=True)
        self.assertEqual(self.engine.merge_branch(self.repo, "plan--one", verified), receipt)
        self.assertFalse(worker.exists())
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_clones"], [])

    def test_historical_child_pass_cannot_replace_gate(self):
        child = self.add_child("leaf")
        tip = self.change(child, "feature.txt")
        path = _snapshots._instance_path(self.repo_state, "refs/heads/feat/leaf")
        data = json.loads(path.read_bytes())
        data["reviews"] = [dict(round=1, contract_version=1, reviewed_sha=tip, main_base_sha=self.base,
                                diff_stat="", out_path="old.json", verdict="PASS", intent_aligned=True,
                                frozen_objective_reviewed=True, base_ref=self.parent_ref, review_mode="subbranch",
                                parent_instance_id=self.engine.active_branch(self.repo, "plan").instance_id,
                                parent_contract_version=1, parent_plan_sha256=None)]
        write_json(path, data)
        status = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
        self.assertEqual(status["feat/leaf"]["review_status"], "UNREVIEWED")
        with self.verifier(return_value=1) as gate, self.assertRaises(BbxError) as failed:
            self.engine.merge_branch(self.repo, "leaf", tip)
        gate.assert_called_once()
        self.assertEqual(failed.exception.code, "CHILD_GATE_FAILED")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_unreviewed_child_merges_without_review_credit(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "unreviewed.txt")
        self.merge_without_review_credit("plan--one", verified)

    def test_gc_retains_pending_merge_until_parent_moves(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.change(self.parent, "parent.txt")
        orphan = self.add_child("unrelated")
        command(self.repo, "worktree", "remove", str(orphan))
        command(self.repo, "branch", "-D", "feat/unrelated")
        with self.interrupt_after_checkout(self.parent), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "leaf", tip)
        records = self.repo_state.subdir("merges")
        pending = records / f".{tip}.pending"
        ref = f"refs/bbx/v10/pending-merges/{tip}"
        after = json.loads(pending.read_bytes())["main_after"]
        collected = self.engine.gc(self.repo, apply=True)
        self.assertIn("refs/heads/feat/unrelated", collected["removed_branches"])
        self.assertEqual(_git.ref_oid(self.repo, ref), after)
        command(self.parent, "read-tree", "--reset", "-u", "HEAD")
        self.change(self.parent, "new.txt")
        self.engine.gc(self.repo)
        self.assertTrue(pending.exists())
        self.engine.gc(self.repo, apply=True)
        self.assertFalse(pending.exists())
        self.assertFalse((records / f"{tip}.history").exists())
        self.assertIsNone(_git.ref_oid(self.repo, ref))

    def test_diverged_gate_rejects_composite_even_with_cached_child(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        snapshot = self.engine.active_branch(self.repo, "leaf")
        _snapshots.save_branch_snapshot(self.repo_state, replace(
            snapshot, gate_verified_sha=tip, gate_verified_contract_version=snapshot.contract_version))
        parent = self.change(self.parent, "parent.txt")

        def reject(checkout, writable, frozen, log):
            self.assertTrue((checkout / "leaf.txt").exists())
            self.assertTrue((checkout / "parent.txt").exists())
            return 1

        with self.verifier(side_effect=reject), self.assertRaises(BbxError) as error:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(error.exception.code, "CHILD_GATE_FAILED")
        self.assertEqual(_git.head(self.parent), parent)

    def timed_child_merge(self, branch, tip):
        now = 0

        def delayed(operation, seconds):
            def run(*args, **kwargs):
                nonlocal now
                now += seconds
                return operation(*args, **kwargs)
            return run

        with (
            patch.object(_merge, "monotonic", lambda: now),
            patch.object(_merge, "_child_delta", delayed(_merge._child_delta, 1)),
            patch.object(_merge, "_merge_commit", delayed(_merge._merge_commit, 3)),
            patch.object(_merge, "_check_composite", delayed(_merge._check_composite, 5)),
            patch.object(_merge._verify, "verify_at", delayed(_merge._verify.verify_at, 11)),
            patch.object(_git, "advance", delayed(_git.advance, 17)),
        ):
            receipt = self.engine.merge_branch(self.repo, branch, tip)
        return json.loads(Path(receipt.merge_record).read_bytes())["timing"]

    def test_diverged_merge_times_both_construction_passes_separately_from_gate_and_cas(self):
        tip = self.change(self.add_child("leaf"), "leaf.txt")
        self.change(self.parent, "parent.txt")
        self.assertEqual(self.timed_child_merge("leaf", tip), {
            "merge_construct_ms": (1 + 3 + 1 + 5) * 1000,
            "child_gate_ms": 11000, "cas_checkout_ms": 17000,
        })

    def test_fast_forward_timing_counts_only_executed_passes_on_gate_cache_hit(self):
        tip = self.change(self.add_child("fresh"), "fresh.txt")
        self.assertEqual(self.timed_child_merge("fresh", tip), {
            "merge_construct_ms": 2000, "child_gate_ms": 11000, "cas_checkout_ms": 17000,
        })
        tip = self.change(self.add_child("cached"), "cached.txt")
        snapshot = self.engine.active_branch(self.repo, "cached")
        _snapshots.save_branch_snapshot(self.repo_state, replace(
            snapshot, gate_verified_sha=tip, gate_verified_contract_version=snapshot.contract_version))
        self.assertEqual(self.timed_child_merge("cached", tip), {
            "merge_construct_ms": 1000, "child_gate_ms": 0, "cas_checkout_ms": 17000,
        })

    def test_shared_child_tip_preserves_distinct_git_facts(self):
        first = self.add_child("one")
        second = self.add_child("two")
        tip = self.change(first, "shared.txt")
        command(second, "merge", "--ff-only", tip)
        self.engine.merge_branch(self.repo, "one", tip)
        self.engine.merge_branch(self.repo, "two", tip)

        snapshot = self.engine.active_branch(self.repo, "plan")
        a, b = snapshot.merged_children
        self.assertNotEqual(a.instance_id, b.instance_id)
        self.assertEqual((a.parent_after, b.parent_after), (tip, tip))
        self.assertEqual((a.changed_files, b.changed_files), (("shared.txt",), ()))
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.merged_children, snapshot.merged_children)


class OccPlanTreeGateExam(_OccPlanTreeBase):
    def test_disjoint_merge_gates_diverged_tip(self):
        first = self.add_child("one")
        second = self.add_child("two")
        one = self.change(first, "one.txt")
        two = self.change(second, "two.txt")
        self.engine.merge_branch(self.repo, "one", one)
        with self.verifier(return_value=0) as gate:
            receipt = self.engine.merge_branch(self.repo, "two", two)
        gate.assert_called_once()
        self.assertEqual(receipt.merged_child.merge_parents, (one, two))
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.merged_children[-1], receipt.merged_child)
            self.assertEqual(facts.trunk_direct_commit_files, ())

    def test_diverged_child_gate_runs_after_parent_advance_and_cannot_relax_main(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.change(self.parent, "first.txt")
        self.change(self.parent, "second.txt")
        with self.verifier(return_value=0) as gate:
            merged = self.merge_without_review_credit("leaf", tip)
        gate.assert_called_once()

        self.change(self.repo, "upstream.txt")
        prior = self.engine.active_branch(self.repo, "plan")
        self.review("plan")
        with self.assertRaises(BbxError) as delivery:
            self.engine.verified_delivery(self.repo, prior, merged.main_after)
        self.assertEqual(delivery.exception.code, "DELIVERY_REVIEW_REQUIRED")
        with self.assertRaises(BbxError) as merge:
            self.engine.merge_main(self.repo, "plan", merged.main_after)
        self.assertEqual(merge.exception.code, "NON_FAST_FORWARD")

    def test_parent_and_child_share_one_protection_budget_for_repeated_patterns(self):
        patterns = tuple(f"protected/{index}" for index in range(600))
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, protect=patterns))
        self.engine.branch_configure(self.repo, "leaf", replace(self.child_contract, protect=patterns))
        tip = self.change(self.checkout("leaf"), "src/allowed")
        self.assertEqual(self.engine.merge_branch(self.repo, "leaf", tip).main_after, tip)

    def test_fast_forward_checks_parent_protection_on_link_target(self):
        contract = replace(self.parent_contract, protect=("SRC/PROTECTED.txt",))
        self.engine.branch_configure(self.repo, "plan", contract)
        child = self.add_child("leaf")
        (child / "src/link").symlink_to("protected.txt")
        commit_paths(child, "Add link", "src/link")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "leaf", _git.head(child))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("src/protected.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_diverged_merge_resolves_child_link_through_parent_tree(self):
        self.child_contract = replace(self.child_contract, protect=("src/protected.txt",))
        self.change(self.parent, "src/hop")
        child = self.add_child("leaf")
        (child / "src/link").symlink_to("hop")
        commit_paths(child, "Add link", "src/link")
        (self.parent / "src/hop").unlink()
        (self.parent / "src/hop").symlink_to("protected.txt")
        commit_paths(self.parent, "Redirect hop", "src/hop")
        current = _git.head(self.parent)
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "leaf", _git.head(child))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("src/protected.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), current)

    def test_merge_checks_parent_unicode_question_mark_protection(self):
        protected = replace(self.parent_contract, protect=("src/?.py",))
        self.engine.branch_configure(self.repo, "plan", protected)
        child = self.add_child("plan--one")
        tip = self.change(child, "src/é.py")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "plan--one", tip)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_merge_checks_trunk_protection_on_rename_source(self):
        protected = replace(self.parent_contract, protect=("BASE.*",))
        self.engine.branch_configure(self.repo, "plan", protected)
        child = self.add_child("plan--one")
        command(child, "mv", "base.txt", "renamed.txt")
        command(child, "commit", "-m", "Rename protected file")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "plan--one", _git.head(child))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("base.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_unlocked_pinned_gate_rechecks_versions_and_open_leases(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        state = self.repo_state
        active = self.engine.active_branch(self.repo, "leaf")
        run = {"target_ref": active.target_ref, "instance_id": active.instance_id, "run_id": "leaf",
               "slices": {}, "pending_landing": None, "landed": None}
        state.save_run(run)

        def concurrent_change(checkout, writable, cmd, log):
            self.assertNotEqual(checkout, child)
            self.assertEqual(_git.head(checkout), tip)
            self.assertEqual(_git.ref_oid(checkout, self.parent_ref), self.base)
            with (file_lock(state.root / POLICY_LOCK_FILE, blocking=False),
                  file_lock(state.lock_path("leaf"), blocking=False)):
                pass
            self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, goal="changed"))
            return 0

        with self.verifier(side_effect=concurrent_change), self.assertRaises(BbxError) as race:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(race.exception.code, "BRANCH_CAS_FAILED")
        self.assertIsNone(self.engine.active_branch(self.repo, "leaf").gate_verified_sha)

        def concurrent_lease(*args):
            item = {"slice_id": "new", "generation": 1, "spec": {"scope": {"allowed": ["src/**"]}}}
            _lease_state.new_lease(run, item, "request", "attempt")
            run["slices"]["new"] = item
            state.save_run(run)
            return 0

        with self.verifier(side_effect=concurrent_lease), self.assertRaises(BbxError) as lease:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(lease.exception.code, "OPEN_LEASES")
        self.assertEqual(_git.head(self.parent), self.base)
        self.assertIsNone(self.engine.active_branch(self.repo, "leaf").gate_verified_sha)

    def test_gate_version_cache_and_rollback_evidence(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "leaf", tip)
        active = self.engine.active_branch(self.repo, "leaf")
        self.assertEqual((active.gate_verified_sha, active.gate_verified_contract_version), (tip, 1))
        path = _snapshots._instance_path(self.repo_state, active.target_ref)
        data = json.loads(path.read_bytes())
        self.assertNotIn("gate_verified_sha", data)
        self.assertNotIn("gate_verified_contract_version", data)
        self.assertEqual(data["gate_evidence"]["verified_sha"], tip)
        with self.verifier(side_effect=AssertionError("repeated gate")), patch.object(
            _git, "advance", side_effect=KeyboardInterrupt
        ), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "leaf", tip)
        updated = self.engine.branch_configure(self.repo, "leaf", replace(self.child_contract, gate="exit 3"))
        self.assertEqual(updated.contract_version, 2)
        self.assertIsNone(updated.gate_verified_sha)
        self.assertIsNone(updated.gate_verified_contract_version)
        rewritten = json.loads(path.read_bytes())
        rewritten["gate_evidence"] = data["gate_evidence"]
        write_json(path, rewritten)
        self.assertIsNone(self.engine.active_branch(self.repo, "leaf").gate_verified_sha)
        with self.assertRaises(BbxError) as failed:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(failed.exception.code, "CHILD_GATE_FAILED")
        self.assertEqual(failed.exception.details["gate_result"]["exit_code"], 3)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_child_protection_and_directory_file_merge_conflict(self):
        self.child_contract = replace(self.child_contract, protect=("**/private",))
        child = self.add_child("leaf")
        tip = self.change(child, "src/private")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        other = self.add_child("other")
        (other / "dir").mkdir()
        tip = self.change(other, "dir/file")
        before = self.change(self.parent, "dir")
        with self.assertRaises(BbxError) as conflict:
            self.engine.merge_branch(self.repo, "other", tip)
        self.assertEqual(conflict.exception.code, "MERGE_CONFLICT")
        self.assertEqual(_git.head(self.parent), before)
