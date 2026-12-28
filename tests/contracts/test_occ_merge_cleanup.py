"""Merge cleanup preserves dirty, locked, and open worktrees."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _journals, _landing, _snapshots, _git
from boxes.worktree_occ._state import write_json
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract, DelegationLease, MergeReceipt
from tests._support.lease import spec
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError


class OccMergeCleanupExam(OccTestBase):
    def test_repeated_resets_retain_proof_through_move_and_cleanup_before_first_rollback(self):
        engine = WorktreeOccEngine(self.edit_worker)
        parent = self.root / "project"
        parent.mkdir()
        self.repo = self.repo.rename(parent / "repo")
        retired = []
        for rid in ("first", "second"):
            run = self.init(engine, rid, run_id=rid)
            retired.append(run["instance_id"])
            self.assertTrue(self.run_and_stage(engine, rid, run_id=rid)["dynamic_read_pins"])
            engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"), reset=True)
        self.repo = parent.rename(self.root / "moved") / "repo"
        self.init(engine, "new")
        self.run_and_stage(engine, "new")
        verified = engine.land_batch(self.repo, "batch")["landed_oid"]
        self.approve_delivery(engine)
        receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertIsNone(_snapshots.load_branch_snapshot(self.repo_state, receipt.target_ref))
        history = self.merge_history(receipt)
        self.assertEqual(history["reset_instances"], retired)
        locators = list((engine._config_dir / "context-leases").glob("*.json"))
        self.assertEqual(len(locators), 2)
        self.assertTrue(all(json.loads(path.read_bytes())["repo"] == str(self.repo) for path in locators))
        path = Path(receipt.merge_record).with_suffix(".history")
        for invalid in (dict(instance_id=retired[0]), dict(verified_sha=self.base), dict(target_ref="refs/heads/other"),
                        dict(reset_instances=[])):
            write_json(path, {**history, **invalid})
            with self.assertRaises(BbxError) as pending:
                engine.settle_context_leases(self.unexpected_worker)
            self.assertEqual(pending.exception.code, "CONTEXT_LEASE_PENDING")
            self.assertTrue(all(locator.exists() for locator in locators))
        write_json(path, history)
        engine.settle_context_leases(self.unexpected_worker)
        self.assertFalse(any(locator.exists() for locator in locators))

    def test_only_matching_permanent_receipt_retires_unlanded_candidate_after_cleanup(self):
        engine = WorktreeOccEngine(self.edit_worker)
        ticket, = engine.submit(self.repo, branch="delivery", request_id="failed", slices=[
            dict(spec("old"), context_refs=["base.txt"], verify_cmd="false"),
        ]).tickets
        engine.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        self.assertEqual(engine.wait_any(self.repo, branch="delivery", timeout_sec=0)["state"], "ESCALATED")
        self.init(engine, "new")
        self.run_and_stage(engine, "new")
        verified = engine.land_batch(self.repo, "batch")["landed_oid"]
        self.approve_delivery(engine)
        receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(receipt.run_ids, ("batch",))
        self.assertIsNone(_snapshots.load_branch_snapshot(self.repo_state, receipt.target_ref))
        path = Path(receipt.merge_record)
        pending = path.rename(path.with_name(f".{path.stem}.pending"))
        record = json.loads(pending.read_bytes())
        write_json(path, {key: record[key] for key in ("target_ref", "instance_id", "verified_sha")})
        with self.assertRaises(BbxError) as incomplete:
            engine.settle_context_leases(self.unexpected_worker)
        self.assertEqual(incomplete.exception.code, "MERGE_RECORD_CONFLICT")
        path.unlink()
        for change in (None, dict(instance_id="inst_other"), dict(target_ref="refs/heads/feat/other")):
            if change:
                write_json(path, {**record, **change})
            with self.assertRaises(BbxError) as blocked:
                engine.settle_context_leases(self.unexpected_worker)
            self.assertEqual(blocked.exception.code, "CONTEXT_LEASE_PENDING")
        pending.replace(path)
        engine.settle_context_leases(self.unexpected_worker)
        self.assertFalse(list((self.home / "config/context-leases").glob("*.json")))
        self.assertFalse(self.repo_state.run(ticket.run_id).get("merged_verified_sha"))

    def merge_history(self, receipt):
        path = Path(receipt.merge_record)
        record = json.loads(path.read_bytes())
        MergeReceipt(**{**record, "merge_record": str(path), "run_ids": tuple(record["run_ids"])})
        history = json.loads(path.with_suffix(".history").read_bytes())
        self.assertEqual(_journals._merge_owner(history), _journals._merge_owner(record))
        return history

    def assert_utc_order(self, *timestamps):
        times = [datetime.fromisoformat(value) for value in timestamps]
        self.assertTrue(all(t.tzinfo == timezone.utc for t in times))
        self.assertEqual(times, sorted(times))

    def test_failed_worker_persists_round_interval(self):
        engine = WorktreeOccEngine(lambda req: TurnResult(False, 1, reason="NO_WORKER"))
        self.init(engine, "one")
        result = engine.run_slice(self.repo, "batch", "one")
        self.assertFalse(result["ok"])
        run = self.repo_state.run("batch")
        attempt, = run["slices"]["one"]["rounds"]
        self.assertEqual(attempt["state"], "finished")
        self.assert_utc_order(run["created_at"], attempt["started_at"], attempt["ended_at"])

    def test_merge_main_keeps_each_review_history_across_resets_without_cleanup(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Deliver", gate="test -f base.txt", agy_session_dir=str(self.root))
        state = self.repo_state
        receipts = {}
        for index in range(3):
            snapshot = engine.branch_configure(self.repo, "delivery", contract, reset=index > 0)
            opened, = state.records("instances")
            created = opened["gate_evidence"]["created_at"]
            reviews = [self.approve_delivery(engine) for _ in range(index + 1)]
            receipt = engine.merge_main(self.repo, "delivery", self.base)
            stored = self.merge_history(receipt)
            sealed, = state.records("instances")
            self.assertEqual(stored["created_at"], created)
            self.assertEqual(stored["merged_at"], sealed["gate_evidence"]["ended_at"])
            self.assertEqual([row["out_path"] for row in stored["reviews"]], [r.out_path for r in reviews])
            for row in stored["reviews"]:
                self.assertEqual(row["reviewed_sha"], self.base)
                self.assert_utc_order(created, row["started_at"], row["ended_at"], stored["merged_at"])
            receipts[snapshot.instance_id] = (receipt, stored)
        self.assertEqual(len(receipts), 3)
        self.assertEqual({row["instance_id"] for row in state.records("merges")}, set(receipts))
        self.assertEqual(engine.merge_main(self.repo, "delivery", self.base, cleanup=True), receipt)
        for receipt, stored in receipts.values():
            self.assertEqual(self.merge_history(receipt), stored)

    def test_child_cleanup_keeps_instance_and_delegation_metadata(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        gate = "test -f base.txt"
        parent = engine.branch_configure(self.repo, "plan", BranchContract(goal="Plan", gate=gate))
        state = self.repo_state
        for delegated in (False, True):
            if delegated:
                opened = engine.open_delegation(self.repo, branch="plan", deputy_id="api", allow=["src/**"],
                                                gate=gate, goal="Deliver")
                branch, key = opened["child_branch"], opened["delegation_id"]
                active, = state.records("delegations")
                self.assertEqual(DelegationLease(**active).state, "ACTIVE")
            else:
                branch, key = "leaf", None
                engine.branch_configure(self.repo, branch, BranchContract(goal="Deliver", gate=gate,
                                                                          base_ref=parent.target_ref))
            child = engine.resolve_child_worktree(self.repo, branch).child_wt
            snapshot = engine.active_branch(self.repo, branch)
            path = _snapshots._instance_path(state, snapshot.target_ref)
            created = json.loads(path.read_bytes())["gate_evidence"]["created_at"]
            receipt = engine.merge_branch(self.repo, branch, self.base, cleanup=True)
            self.assertFalse(path.exists())
            self.assertFalse(child.exists())
            stored = self.merge_history(receipt)
            self.assertEqual((stored["child_wt"], stored["created_at"], stored["base_ref"], stored["delegation_id"]),
                             (str(child), created, parent.target_ref, key))
            self.assert_utc_order(created, stored["merged_at"])
            if delegated:
                closed, = state.records("delegations")
                self.assertEqual(DelegationLease(**closed).state, "ABSORBED")
                self.assertEqual(closed["created_ts"], active["created_ts"])
                self.assert_utc_order(datetime.fromtimestamp(closed["created_ts"], timezone.utc).isoformat(),
                                      created, stored["merged_at"],
                                      datetime.fromtimestamp(closed["updated_ts"], timezone.utc).isoformat())

    def test_merge_cleanup_rejects_dirty_child_before_advancing_main(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract())
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        tracked = child / "base.txt"
        tracked.write_text("verified change\n", encoding="utf-8")
        command(child, "commit", "-am", "Verified change")
        verified = _git.head(child)

        def reject_dirty_child():
            with self.assertRaises(BbxError) as caught:
                engine.merge_main(self.repo, "delivery", verified, cleanup=True)
            self.assertEqual(caught.exception.code, "DIRTY_CHILD_WORKTREE")
            self.assertEqual(_git.head(self.repo), self.base)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "base\n")
            self.assertEqual(_git.head(child), verified)
            self.assertEqual(engine.status(self.repo)["merges"], [])

        untracked = child / "untracked.txt"
        untracked.touch()
        reject_dirty_child()
        untracked.unlink()
        tracked.write_text("unverified change\n", encoding="utf-8")
        reject_dirty_child()
        command(child, "add", "base.txt")
        reject_dirty_child()
        command(child, "restore", "--staged", "--worktree", "base.txt")

        self.approve_delivery(engine)
        merged = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(merged.main_after, verified)
        self.assertEqual(_git.head(self.repo), verified)
        self.assertFalse(child.exists())

    def test_merge_cleanup_rejects_locked_child_before_advancing_main(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract())
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        command(child, "commit", "--allow-empty", "-m", "Verified change")
        verified = _git.head(child)
        state = self.repo_state
        records = state.subdir("merges")
        before = list(records.iterdir()) if records.exists() else []

        for options in ((), ("--reason", "Keep checkout")):
            with self.subTest(options=options):
                command(self.repo, "worktree", "lock", *options, str(child))
                with self.assertRaises(BbxError) as caught:
                    engine.merge_main(self.repo, "delivery", verified, cleanup=True)
                self.assertEqual(caught.exception.code, "CHILD_WORKTREE_LOCKED")
                self.assertEqual(_git.head(self.repo), self.base)
                self.assertEqual(_git.head(child), verified)
                self.assertEqual(list(records.iterdir()) if records.exists() else [], before)
                command(self.repo, "worktree", "unlock", str(child))

    def test_merge_recovery_and_cleanup_are_owned_by_the_branch_instance(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Deliver", gate="test -f base.txt", agy_session_dir=str(self.root))
        first = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        command(child, "commit", "--allow-empty", "-m", "Delivery")
        verified = _git.head(child)
        state = self.repo_state
        self.approve_delivery(engine)
        with engine.open_branch_review(self.repo, "delivery") as review:
            with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, "delivery", verified)
            records = state.subdir("merges")
            pending, = records.glob(".*.pending")
            old_record = json.loads(pending.read_bytes())
            del old_record["cleanup"]
            MergeReceipt(**{**old_record, "merge_record": str(pending), "run_ids": tuple(old_record["run_ids"])})
            write_json(pending, old_record)
            self.assertEqual(engine.branch_configure(self.repo, "delivery", contract).instance_id, first.instance_id)
            sealed = _snapshots.load_branch_snapshot(state, first.target_ref)
            self.assertEqual(sealed.merged_verified_sha, verified)
            self.assertEqual(list(state.subdir("merges").glob(".*.pending")), [])
            self.assertTrue(child.is_dir())
            self.assertEqual(engine.status(self.repo)["branches"], [])
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                            review_mode="trunk_final")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        first_receipt = engine.merge_main(self.repo, "delivery", verified)
        history = self.merge_history(first_receipt)
        self.assertEqual(history["instance_id"], first.instance_id)
        self.assertEqual([row["reviewed_sha"] for row in history["reviews"]], [verified])
        second = engine.branch_configure(self.repo, "delivery", contract, reset=True)
        self.assertNotEqual(second.instance_id, first.instance_id)
        self.assertEqual(_git.head(child), verified)
        self.approve_delivery(engine)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        third = engine.branch_configure(self.repo, "delivery", contract)
        self.assertNotIn(third.instance_id, (first.instance_id, second.instance_id))
        self.assertEqual(_git.head(child), verified)
        receipts = {row["instance_id"]: row for row in state.records("merges")}
        self.assertEqual(set(receipts), {first.instance_id, second.instance_id})
        self.assertEqual(receipts[first.instance_id]["main_before"], first_receipt.main_before)
        self.assertIsNone(third.merged_verified_sha)
        self.approve_delivery(engine)
        third_receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(third_receipt.instance_id, third.instance_id)
        self.assertFalse(child.exists())
        self.assertIsNone(_snapshots.load_branch_snapshot(state, third.target_ref))

    def test_registered_branches_sharing_a_verified_sha_have_independent_receipts(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        first = engine.branch_configure(self.repo, "delivery", BranchContract())
        first_path = engine.resolve_child_worktree(self.repo, first.target_ref).child_wt
        command(first_path, "commit", "--allow-empty", "-m", "Shared delivery")
        verified = _git.head(first_path)
        command(self.repo, "branch", "feat/parallel", verified)
        second = engine.branch_configure(self.repo, "parallel", BranchContract())
        second_path = engine.resolve_child_worktree(self.repo, second.target_ref).child_wt
        for child in (first, second):
            self.approve_delivery(engine, child.target_ref)
            with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, child.target_ref, verified, cleanup=True)
        state = self.repo_state
        records = state.subdir("merges")
        self.assertEqual(len(list(records.glob(".*.pending"))), 2)

        earlier = engine.merge_main(self.repo, first.target_ref, verified)
        self.assertFalse(first_path.exists())
        self.assertTrue(second_path.exists())
        later = engine.merge_main(self.repo, second.target_ref, verified)
        self.assertFalse(second_path.exists())
        self.assertEqual(list(records.glob(".*.pending")), [])
        self.assertNotEqual(earlier.merge_record, later.merge_record)
        for child, receipt in ((first, earlier), (second, later)):
            self.assertEqual(receipt.instance_id, child.instance_id)
            self.assertEqual(receipt.target_ref, child.target_ref)
            self.assertEqual(engine.merge_main(self.repo, child.target_ref, verified, cleanup=True), receipt)
        command(self.repo, "branch", "feat/unregistered", verified)
        with self.assertRaises(BbxError) as conflict:
            engine.merge_main(self.repo, "unregistered", verified)
        self.assertEqual(conflict.exception.code, "MERGE_RECORD_CONFLICT")

    def test_gc_removes_virtual_run_refs_without_graphs(self):
        engine = WorktreeOccEngine(self.edit_worker)
        state = self.repo_state
        for sid in ("first", "second"):
            run = self.init(engine, sid, run_id=sid)
            self.run_and_stage(engine, sid, run_id=sid)
            landed = engine.land_batch(self.repo, sid)
        self.approve_delivery(engine)
        engine.merge_main(self.repo, "delivery", landed["landed_oid"], cleanup=True)
        graph = state.workspace_root / ".branches" / run["instance_id"] / "branch_jj"
        journal = state.subdir("jj") / f"{run['instance_id']}.json"
        collected = engine.gc(self.repo, apply=True)
        self.assertEqual(collected["graphs"], [])
        self.assertFalse(graph.exists() or journal.exists())
        for sid in ("first", "second"):
            self.assertIn(_git.imported_ref(sid, sid), collected["removed_refs"])

    def test_merge_dispositions_and_gc_for_virtual_slices(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "landed", "resolved", "dirty", "moved")
        discarded = self.init(engine, "unused", run_id="discarded")
        open_run = engine.batch_init(
            self.repo, branch="other", run_id="still-open", goal="Open",
            slices=[{"slice_id": "open", "spec": {"intent": "Open", "verify_cmd": "test -f base.txt",
                     "scope": {"allowed": ["src/**"], "protected": []}, "context_refs": ["base.txt"]}}],
        )["run"]
        paths = {sid: Path(item["wt_real"]) for sid, item in run["slices"].items()}
        staged = self.run_and_stage(engine, "landed")
        remaining = ("resolved", "dirty", "moved")
        for sid in remaining:
            engine.update_spec(self.repo, "batch", sid, patch={
                "scope": {"allowed": [f"src/{sid}.txt"], "protected": ["src/protected.txt"]},
            })
        with ThreadPoolExecutor(max_workers=3) as workers:
            unresolved = workers.map(lambda sid: engine.run_slice(self.repo, "batch", sid), remaining)
            for result in unresolved:
                self.assertTrue(result["ok"])
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_clones"], [])
        keep = _landing.prepared_ref(run)
        _git.publish_ref(self.repo, keep, landed["landed_oid"])
        child = Path(run["child_wt"])
        (child / "src/resolved.txt").write_text("Coordinator resolution\n")
        commit_paths(child, "Resolve remaining slices", "src/resolved.txt")
        verified = _git.head(child)
        self.approve_delivery(engine)
        merged = engine.merge_main(self.repo, "feat/delivery", verified)
        self.assertEqual(merged.slice_dispositions, {"batch": {
            "landed": "engine_landed", "resolved": "coordinator_resolved",
            "dirty": "coordinator_resolved", "moved": "coordinator_resolved",
        }})
        self.assertEqual(engine.status(self.repo, "batch")["run"]["merged_verified_sha"], verified)
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "resolved")
        self.assertEqual(err.exception.code, "RUN_CLOSED")
        preview = engine.gc(self.repo)
        self.assertEqual(preview["removed_refs"], [])
        collected = engine.gc(self.repo, apply=True)
        self.assertEqual(collected["removed_graphs"], [])
        self.assertEqual(collected["removed_clones"], [])
        self.assertFalse(Path(discarded["slices"]["unused"]["wt_real"]).exists())
        self.assertIn(keep, collected["removed_refs"])
        self.assertIn(staged["staged_ref"], collected["removed_refs"])
        self.assertIn(_git.imported_ref("batch", "resolved"), collected["removed_refs"])
        for path in (paths["dirty"], paths["moved"], Path(open_run["slices"]["open"]["wt_real"])):
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
