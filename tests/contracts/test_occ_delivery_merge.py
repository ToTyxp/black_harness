"""Worktree OCC contracts for landing, merging, and delivery cleanup."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from boxes.worktree_occ._state import file_lock, write_json
from contracts.runner_contract import TurnRequest
from contracts.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccDeliveryMergeExam(OccTestBase):
    def add_shared_base(self):
        lines = [f"line {number}\n".encode() for number in range(40)]
        (self.repo / "src/shared.txt").write_bytes(b"".join(lines))
        command(self.repo, "add", ".")
        command(self.repo, "commit", "-m", "Shared base")
        return lines

    def test_merge_cleanup_rejects_dirty_child_before_advancing_main(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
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

        merged = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(merged["main_after"], verified)
        self.assertEqual(_git.head(self.repo), verified)
        self.assertFalse(child.exists())

    def test_merge_cleanup_rejects_locked_child_before_advancing_main(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        command(child, "commit", "--allow-empty", "-m", "Verified change")
        verified = _git.head(child)
        _, state = _git.repository(self.repo)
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

    def test_landing_and_merge_recover_after_reference_publication(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "recover")
        with self.verifier(side_effect=self.verify_output):
            result = engine.run_slice(self.repo, "batch", "recover", auto_stage=True)
        self.assertTrue(result["staged"], result)
        advance = _git.advance

        def interrupted(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_delivery.g, "advance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.land_batch(self.repo, "batch")
        pending = engine.status(self.repo, "batch")["run"]["pending_landing"]
        resumed = engine.land_batch(self.repo, "batch")
        self.assertEqual(resumed["landed_oid"], pending["landed_oid"])
        (self.repo / "untracked").touch()
        with self.assertRaises(BbxError) as err:
            engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(err.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(command(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        (self.repo / "untracked").unlink()
        with patch.object(_delivery.g, "advance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        merged = engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(merged["main_before"], self.base)
        self.assertEqual(merged["main_after"], resumed["landed_oid"])

    def test_overlapping_slices_do_not_advance_target(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "alpha", "beta")
        with self.verifier(side_effect=self.verify_output):
            for sid in ("alpha", "beta"):
                result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
                self.assertTrue(result["staged"], result)
        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(err.exception.code, "BATCH_CONFLICT")
        self.assertEqual(command(Path(run["child_wt"]), "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertIsNone(engine.status(self.repo, "batch")["run"]["pending_landing"])

    def test_merge_recovery_and_cleanup_are_owned_by_the_branch_instance(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        contract = BranchContract(goal="Deliver", agy_session_dir=str(self.root))
        first = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        command(child, "commit", "--allow-empty", "-m", "Delivery")
        verified = _git.head(child)
        _, state = _git.repository(self.repo)
        advance = _git.advance

        def fail_after_merge(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with engine.open_branch_review(self.repo, "delivery") as review:
            with patch.object(_git, "advance", side_effect=fail_after_merge), self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, "delivery", verified)
            records = state.subdir("merges")
            pending, = records.glob(".*.pending")
            old_record = json.loads(pending.read_bytes())
            del old_record["cleanup"]
            write_json(pending, old_record)
            self.assertEqual(engine.child_create(self.repo, "delivery").instance_id, first.instance_id)
            sealed = _delivery.load_branch_snapshot(state, first.target_ref)
            self.assertEqual(sealed.merged_verified_sha, verified)
            self.assertEqual(list(state.subdir("merges").glob(".*.pending")), [])
            self.assertTrue(child.is_dir())
            self.assertEqual(engine.status(self.repo)["branches"], [])
            with self.assertRaises(BbxError) as stale:
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True})
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        first_receipt = engine.merge_main(self.repo, "delivery", verified)
        second = engine.branch_configure(self.repo, "delivery", contract, reset=True)
        self.assertNotEqual(second.instance_id, first.instance_id)
        self.assertEqual(_git.head(child), verified)
        with patch.object(_git, "advance", side_effect=fail_after_merge), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        third = engine.branch_configure(self.repo, "delivery", contract)
        self.assertNotIn(third.instance_id, (first.instance_id, second.instance_id))
        self.assertEqual(_git.head(child), verified)
        receipts = {row["instance_id"]: row for row in state.records("merges")}
        self.assertEqual(set(receipts), {first.instance_id, second.instance_id})
        self.assertEqual(receipts[first.instance_id]["main_before"], first_receipt["main_before"])
        self.assertIsNone(third.merged_verified_sha)
        third_receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(third_receipt["instance_id"], third.instance_id)
        self.assertFalse(child.exists())
        self.assertIsNone(_delivery.load_branch_snapshot(state, third.target_ref))

    def test_automatic_merge_recovery_closes_partially_landed_run(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later")
        self.assertTrue(engine.run_slice(self.repo, "batch", "ready", auto_stage=True)["staged"])
        landing = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(landing["partial"])
        verified = landing["landed_oid"]
        advance = _git.advance

        def interrupt(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_git, "advance", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified)
        self.assertEqual(_git.head(self.repo), verified)
        _, state = _git.repository(self.repo)
        pending, = state.subdir("merges").glob(".*.pending")
        self.assertIsNone(state.run("batch").get("merged_verified_sha"))

        self.assertEqual(engine.child_create(self.repo, "delivery").instance_id, run["instance_id"])
        self.assertEqual(state.run("batch")["merged_verified_sha"], verified)
        self.assertFalse(pending.exists())
        receipt, = state.records("merges")
        self.assertEqual(receipt["slice_dispositions"]["batch"],
                         {"ready": "engine_landed", "later": "coordinator_resolved"})
        with self.assertRaises(BbxError) as closed:
            engine.run_slice(self.repo, "batch", "later")
        self.assertEqual(closed.exception.code, "RUN_CLOSED")

    def test_handoff_recovers_under_policy_lock_and_never_advances_zero_slices(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later")
        child = Path(run["child_wt"])
        _, state = _git.repository(self.repo)
        advance = _git.advance

        with patch.object(_git, "advance") as unexpected:
            empty = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertTrue(empty["partial"])
        self.assertFalse(empty["advanced"])
        self.assertIsNone(empty["landed_oid"])
        self.assertEqual(empty["pending_slices"], ["ready", "later"])
        self.assertIsNone(state.run("batch")["partial_landed"])
        self.assertTrue(engine.run_slice(self.repo, "batch", "ready", auto_stage=True)["staged"])

        def interrupted(*args, **kwargs):
            with self.assertRaises(BbxError) as err, file_lock(state.root / ".policy.lock", blocking=False):
                self.fail("Landing released its policy lock before publication")
            self.assertEqual(err.exception.code, "SLICE_LOCK_BUSY")
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_git, "advance", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        pending = state.run("batch")["pending_landing"]
        self.assertEqual(pending["mode"], "handoff")
        self.assertEqual(_git.head(child), pending["landed_oid"])
        with patch.object(_git, "advance") as unexpected:
            recovered = engine.land_batch(self.repo, "batch", handoff=True)
            zero = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertEqual(recovered["landed_oid"], pending["landed_oid"])
        self.assertIsNone(zero["landed_oid"])
        self.assertFalse(zero["advanced"])
        self.assertEqual(zero["pending_slices"], ["later"])
        self.assertIsNone(state.run("batch")["pending_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _delivery.prepared_ref(run)))
        self.assertTrue(engine.run_slice(self.repo, "batch", "later", auto_stage=True)["staged"])
        git = _git.git

        def after_checkout(repo, *args, **kwargs):
            result = git(repo, *args, **kwargs)
            if repo == child and args[:3] == ("read-tree", "-m", "-u"):
                raise KeyboardInterrupt
            return result

        with patch.object(_git, "git", side_effect=after_checkout), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(_git.head(child), recovered["landed_oid"])
        self.assertTrue((child / "src/later.txt").exists())
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertFalse(landed["partial"])
        self.assertEqual(set(landed["slice_heads"]), {"ready", "later"})
        self.assertIsNone(state.run("batch")["partial_landed"])

    def test_multi_commit_slice_is_atomic_when_later_commit_conflicts(self):
        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "conflict":
                self.commit(request, destination="src/temporary.txt")
            dest = "src/temporary.txt" if sid == "independent" else "src/shared.txt"
            self.commit(request, destination=dest)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "conflict", "independent")
        child = Path(run["child_wt"])
        for sid in run["planned_slices"]:
            self.assertTrue(engine.run_slice(self.repo, "batch", sid, auto_stage=True)["staged"])
        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(err.exception.code, "BATCH_CONFLICT")
        self.assertEqual(_git.head(child), self.base)
        receipt = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(receipt["conflicted_slices"], ["conflict"])
        self.assertEqual([entry["slice_id"] for entry in receipt["commit_map"]], ["first", "independent"])
        self.assertEqual((child / "src/temporary.txt").read_text(), "independent\n")
        with patch.object(_git, "advance") as unexpected:
            receipt = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertIsNone(receipt["landed_oid"])
        self.assertEqual(receipt["conflicted_slices"], ["conflict"])

    def test_merge_tree_merges_disjoint_hunks_and_rechecks_merged_blob(self):
        base_lines = self.add_shared_base()
        for name, size in (("disjoint", 8), ("oversized", 1024 * 1024 + 32)):
            with self.subTest(run=name):
                def worker(request):
                    first = parsed_prompt(request)["slice_id"] == "left"
                    lines = base_lines.copy()
                    lines[2 if first else 30] = b"A" * size + b"\n" if first else b"B" * size + b"\n"
                    self.commit_content(request, "src/shared.txt", b"".join(lines))
                    return complete()

                engine = WorktreeOccEngine(worker)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{name}", goal="Merge two hunks", run_id=name,
                    slices=[{"slice_id": sid, "intent": "Modify one hunk", "verify_cmd": "test -f src/shared.txt",
                             "scope": {"allowed": ["SRC/**"]}} for sid in ("left", "right")],
                )["run"]
                child = Path(run["child_wt"])
                for sid in ("left", "right"):
                    self.assertTrue(engine.run_slice(self.repo, name, sid, auto_stage=True)["staged"])
                if name == "oversized":
                    with self.assertRaises(BbxError) as err:
                        engine.land_batch(self.repo, name)
                    self.assertEqual(err.exception.code, "GIT_FENCE_DENY")
                    self.assertIn("exceeds 2 MiB", str(err.exception))
                    self.assertEqual(_git.head(child), run["base_sha"])
                else:
                    receipt = engine.land_batch(self.repo, name)
                    self.assertEqual(receipt["shared_paths_merged"], ["src/shared.txt"])
                    lines = (child / "src/shared.txt").read_bytes().splitlines()
                    self.assertEqual((lines[2], lines[30]), (b"A" * size, b"B" * size))

    def test_merge_dispositions_and_gc_preserve_dirty_moved_and_open_clones(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "landed", "resolved", "dirty", "moved")
        open_run = self.init(engine, "open", run_id="still-open")
        paths = {sid: Path(item["wt_real"]) for sid, item in run["slices"].items()}
        staged = engine.run_slice(self.repo, "batch", "landed", auto_stage=True)
        self.assertTrue(staged["staged"])
        for sid in ("resolved", "dirty", "moved"):
            self.assertTrue(engine.run_slice(self.repo, "batch", sid)["ok"])
        (paths["dirty"] / "untracked").touch()
        self.commit_content(
            TurnRequest(str(paths["moved"]), str(self.repo), '{"slice_id":"moved"}'),
            "src/new.txt", b"Later local commit\n",
        )
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_clones"], [])
        keep = _delivery.prepared_ref(run)
        _git.publish_ref(self.repo, keep, landed["landed_oid"])
        child = Path(run["child_wt"])
        (child / "src/resolved.txt").write_text("Coordinator resolution\n")
        command(child, "add", "src/resolved.txt")
        command(child, "commit", "-m", "Resolve remaining slices")
        verified = _git.head(child)
        merged = engine.merge_main(self.repo, "feat/delivery", verified)
        self.assertEqual(merged["slice_dispositions"], {"batch": {
            "landed": "engine_landed", "resolved": "coordinator_resolved",
            "dirty": "coordinator_resolved", "moved": "coordinator_resolved",
        }})
        self.assertEqual(engine.status(self.repo, "batch")["run"]["merged_verified_sha"], verified)
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "resolved")
        self.assertEqual(err.exception.code, "RUN_CLOSED")
        preview = engine.gc(self.repo)
        self.assertEqual(preview["removed_refs"], [])
        self.assertTrue(paths["resolved"].is_dir())
        collected = engine.gc(self.repo, apply=True)
        self.assertEqual(set(collected["removed_clones"]), {str(paths["landed"]), str(paths["resolved"])})
        self.assertIn(keep, collected["removed_refs"])
        self.assertIn(staged["staged_ref"], collected["removed_refs"])
        self.assertIn(_git.imported_ref("batch", "resolved"), collected["removed_refs"])
        for path in (paths["dirty"], paths["moved"], Path(open_run["slices"]["open"]["wt_real"])):
            self.assertTrue(path.is_dir())

    def test_work_returns_partial_landing_for_conflicted_slice(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        slices = [{"slice_id": sid, "intent": "Write shared file", "scope": {"allowed": ["src/**"]}}
                  for sid in ("first", "second")]
        result = engine.work(self.repo, branch="delivery", goal="Handoff", run_id="conflict", slices=slices,
                             default_verify_cmd="test -f src/shared.txt")
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["run_id"], "conflict")
        self.assertTrue(result["handoff"]["advanced"])
        self.assertTrue(result["handoff"]["partial"])
        self.assertEqual(result["handoff"]["conflicted_slices"], ["second"])
        self.assertEqual((Path(result["child_wt"]) / "src/shared.txt").read_text(encoding="utf-8"), "first\n")


if __name__ == "__main__":
    unittest.main()
