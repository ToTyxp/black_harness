"""OCC garbage collection against real Git refs, locks and host caches."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from time import time
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _gc, _git, _records
from contracts.ports.runner_contract import StopConfirmation
from contracts.ports.worktree_contract import BranchContract, CONSULT_ARCHIVE_DIR, STATUS_RUNS_LIMIT
from contracts.primitives.atomic_io import file_lock, try_lock_existing
from contracts.primitives.runtime_env import resolve_canonical_path
from tests._support.lease import spec
from tests.contracts._occ_gc_base import OccGcBase
from tests.contracts._occ_test_base import command, commit_paths
from vocab import BbxError, COLD_ARCHIVE_RETENTION_SEC, POLICY_LOCK_FILE


class OccGcExam(OccGcBase):
    def test_consults_only_collect_cold_published_files(self):
        root = self.cache / CONSULT_ARCHIVE_DIR
        self.assertEqual(self.engine.gc(self.repo)["consults"], [])
        self.assertFalse(root.exists())
        root.mkdir(parents=True)
        cold = time() - COLD_ARCHIVE_RETENTION_SEC - 1
        final = root / "consult_20240101_abcd.md"
        partial = root / "consult_20240101_0123.md.partial"
        pending = root / ".bbx-out-inflight"
        hot = root / "consult_20240101_ab12.md"
        link = root / "consult_20240101_1234.md"
        link.symlink_to(final)
        hot.touch()
        for path in (final, partial, pending):
            path.touch()
            os.utime(path, (cold, cold))
        preview = self.engine.gc(self.repo)
        self.assertEqual(len(preview["consults"]), 3)
        self.assertTrue(final.is_file())
        result = self.engine.gc(self.repo, apply=True)
        self.assertCountEqual(result["removed_consults"], [str(final), str(partial)])
        self.assertCountEqual(root.iterdir(), [hot, pending, link])

    def test_preview_never_creates_or_holds_repository_locks_during_git(self):
        state = self.repo_state
        self.engine.gc(self.repo)
        self.assertFalse(state.root.exists())
        run = self.init(self.engine, "one")
        policy = state.root / POLICY_LOCK_FILE
        run_lock = state.lock_path("batch")
        sid = state.lock_path("batch", "one")
        sid.unlink(missing_ok=True)
        before = set(state.root.rglob("*"))
        git = _git.git

        def check(*args, **kwargs):
            for path in (policy, run_lock):
                with try_lock_existing(path) as status:
                    self.assertNotEqual(status, "busy")
            return git(*args, **kwargs)

        with patch.object(_git, "git", check):
            preview = self.engine.gc(self.repo)
        self.assertEqual(preview["clones"], [])
        self.assertEqual(before, set(state.root.rglob("*")))
        self.assertFalse(Path(run["slices"]["one"]["wt_real"]).exists())

    def test_lock_probes_release_previous_descriptor(self):
        self.init(self.engine, "one")
        root = self.repo_state.root
        (root / "slices").mkdir()
        for index in range(128):
            (root / f"runs/past{index}.lock").touch()
            (root / f"slices/past{index}__one.lock").touch()
        previous = None

        def probe(path):
            nonlocal previous
            if path.parent.name in ("runs", "slices"):
                if previous is not None:
                    with try_lock_existing(previous) as status:
                        self.assertNotEqual(status, "busy")
                previous = path
            return try_lock_existing(path)

        with patch("boxes.worktree_occ._gc.try_lock_existing", probe):
            self.assertEqual(len(self.engine.gc(self.repo)["locks"]), 256)
            self.assertEqual(len(self.engine.gc(self.repo, apply=True)["removed_locks"]), 256)

    def test_ref_buckets_and_targeted_cleanup(self):
        run = self.init(self.engine, "one")
        staged = self.run_and_stage(self.engine, "one")
        landed = self.engine.land_batch(self.repo, "batch")
        self.approve_delivery(self.engine)
        receipt = self.engine.merge_main(self.repo, "delivery", landed["landed_oid"], cleanup=True)
        other = self.init(self.engine, "other", run_id="other")
        live = _git.imported_ref("other", "other")
        _git.publish_ref(self.repo, live, other["base_sha"])
        tree = _git.line(self.repo, "rev-parse", "HEAD^{tree}")
        lost = _git.line(self.repo, "commit-tree", tree, "-m", "orphan")
        for name, oid in (("reachable", self.base), ("lost", lost)):
            _git.publish_ref(self.repo, "refs/bbx/" + name, oid)
        preview = self.engine.gc(self.repo)
        buckets = {r["ref"]: r["bucket"] for r in preview["refs"]}
        self.assertEqual(preview["sealed_instances"], [receipt.instance_id])
        self.assertEqual(buckets[live], "active")
        self.assertEqual(buckets[staged["staged_ref"]], "disposed")
        self.assertEqual(buckets["refs/bbx/reachable"], "orphan_reachable")
        self.assertEqual(buckets["refs/bbx/lost"], "orphan_unreachable")
        self.assertTrue(all(preview["orphan_ref_buckets"].values()))
        state = self.repo_state
        archive = state.workspace_root / "batch/.recast-old"
        archive.mkdir(parents=True)
        # GC probes a slice held by another thread, with its own policy-first lock order.
        with ThreadPoolExecutor(max_workers=1) as pool, state.slice_lock("batch", "one"):
            busy = pool.submit(self.engine.gc, self.repo, apply=True, instance_ids=[run["instance_id"]]).result()
            self.assertFalse(busy["warnings"])
            self.assertFalse(busy["removed_clones"])
            self.assertFalse(busy["removed_refs"])
            self.assertFalse(busy["removed_graphs"])
            self.assertFalse(busy["removed_locks"])
            self.assertTrue(archive.exists())
        result = self.engine.gc(self.repo, apply=True, instance_ids=[run["instance_id"]])
        self.assertFalse(archive.parent.exists())
        self.assertTrue((state.root / "runs/batch.json").is_file())
        self.assertIn(staged["staged_ref"], result["removed_refs"])
        self.assertEqual(result["removed_graphs"], [])
        self.assertTrue(Path(receipt.merge_record).exists())
        self.assertEqual(set(self.engine.gc(self.repo, apply=True)["removed_refs"]),
                         {"refs/bbx/lost", "refs/bbx/reachable"})
        self.assertEqual(_git.ref_oid(self.repo, live), other["base_sha"])

    def test_recast_after_interrupted_rebase_reclaims_audited_import_and_archives_run(self):
        run = self.init(self.engine, "old", run_id="unused")
        first = self.run_and_stage(self.engine, "old", run_id="unused")
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, "unused", "old", rebase_target=True)
        ref = _git.imported_ref("unused", "old")
        imported = _git.ref_oid(self.repo, ref)
        self.assertNotEqual(imported, first["staged_oid"])
        reset = self.engine.recast_slice(self.repo, "unused", "old")
        self.assertEqual(reset["abandoned_imported_oid"], imported)
        self.assertEqual(reset["previous_head_sha"], first["staged_oid"])
        self.check_import_archived(self.seal_delivery("unused"), ref)

    def test_recast_after_interrupted_inline_verification_archives_audited_import(self):
        self.init(self.engine, "old", run_id="unused")
        args = self.repo, "unused", "old"
        self.engine.update_spec(*args, patch={"edits": [dict(op="create", path="src/old", new="old")]})
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(*args)
        ref = _git.imported_ref("unused", "old")
        imported = _git.ref_oid(self.repo, ref)
        state = self.repo_state
        run = state.run("unused")
        item = run["slices"]["old"]
        attempt, = item["rounds"]
        self.assertEqual(imported, attempt["pinned_oid"])
        self.assertNotEqual(imported, item["head_sha"])
        for change in (dict(candidate_delta={}), dict(candidate_round_id="r2"), dict(generation=2),
                       dict(expected_head_sha=imported), dict(fence_ok=True)):
            with self.subTest(change=change), patch.dict(attempt, change):
                state.save_run(run)
                with self.assertRaises(BbxError):
                    self.engine.recast_slice(*args)
                self.assertEqual(state.run("unused"), run)
                self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        state.save_run(run)
        reset = self.engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_imported_oid"], imported)
        self.assertNotIn("abandoned_rebase", reset)
        self.assertEqual(reset["previous_head_source"], "ledger")
        self.assertEqual(reset["previous_head_sha"], item["head_sha"])
        self.assertEqual(state.run("unused")["slices"]["old"]["attempts_used"], 0)
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        hot = self.seal_delivery("unused")
        _git.publish_ref(self.repo, ref, _git.head(self.repo))
        self.assertNotIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
        self.assertTrue(hot.exists())
        _git.publish_ref(self.repo, ref, imported)
        self.check_import_archived(hot, ref)

    def test_failed_recovery_at_base_retains_audited_import_for_collection(self):
        self.init(self.engine, "old", run_id="unused")
        args = self.repo, "unused", "old"
        self.engine.update_spec(*args, patch={"edits": [dict(op="create", path="src/old", new="old")]})
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(*args)
        ref = _git.imported_ref("unused", "old")
        imported = _git.ref_oid(self.repo, ref)
        self.engine.update_spec(*args, patch={"edits": [dict(op="edit", path="src/old", old="old", new="new")]})
        result = self.engine.run_slice(*args, continue_turn=True, fresh_session=True)
        self.assertEqual(result["reason"], "INVALID_EDITS")
        item = self.repo_state.run("unused")["slices"]["old"]
        self.assertEqual(item["head_sha"], self.base)
        self.assertEqual(item["retired_imports"], [imported])
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        self.check_import_archived(self.seal_delivery("unused"), ref)

    def test_aborted_job_import_requires_its_own_export_before_collection(self):
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        ticket, = self.engine.submit(self.repo, branch="delivery", request_id="abort", slices=[spec("old")]).tickets
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        aborted = self.engine.abort_lease(self.repo, branch="delivery", lease_id=ticket.lease_id,
                                         confirm_stopped=lambda _: StopConfirmation(True, "stopped"))
        self.assertEqual(aborted["state"], "ABORTED")
        state = self.repo_state
        item = state.run(ticket.run_id)["slices"]["old"]
        attempt, = item["rounds"]
        ref = _git.imported_ref(ticket.run_id, "old")
        imported = _git.ref_oid(self.repo, ref)
        self.assertEqual(imported, attempt["pinned_oid"])
        self.assertNotEqual(imported, item["head_sha"])
        self.assertNotIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
        hot = self.seal_delivery(ticket.run_id)
        foreign = _git.head(self.repo)
        _git.publish_ref(self.repo, ref, foreign)
        self.assertNotIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
        self.assertEqual(_git.ref_oid(self.repo, ref), foreign)
        _git.publish_ref(self.repo, ref, imported)
        run = state.run(ticket.run_id)
        attempt, = run["slices"]["old"]["rounds"]
        for change in (dict(candidate_delta={}), dict(lease_id="foreign"), dict(candidate_round_id="r2")):
            with self.subTest(change=change), patch.dict(attempt, change):
                state.save_run(run)
                os.utime(hot, ns=(1, 1))
                self.assertNotIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
                self.assertTrue(hot.exists())
        state.save_run(run)
        self.check_import_archived(hot, ref)

    def seal_delivery(self, rid):
        self.init(self.engine, "one")
        self.run_and_stage(self.engine, "one")
        landed = self.engine.land_batch(self.repo, "batch")
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", landed["landed_oid"], cleanup=True)
        state = self.repo_state
        for number in range(STATUS_RUNS_LIMIT):
            state.save_run(dict(state.run("batch"), run_id=f"recent{number}", slices={}, planned_slices=[]))
        return state.subdir("runs") / f"{rid}.json"

    def check_import_archived(self, hot, ref):
        os.utime(hot, ns=(1, 1))
        self.assertIn(ref, [row["ref"] for row in self.engine.gc(self.repo)["refs"] if row["reclaimable"]])
        result = self.engine.gc(self.repo, apply=True)
        self.assertIn(ref, result["removed_refs"])
        self.assertIsNone(_git.ref_oid(self.repo, ref))
        self.assertFalse(hot.exists())
        self.assertTrue((self.repo_state.archive("runs") / hot.name).is_file())

    def test_discarded_recasts_keep_archives_and_require_imported_evidence(self):
        self.init(self.engine, "one")
        self.init(self.engine, "old", "unknown", run_id="unused")
        for sid in ("old", "unknown"):
            self.assertTrue(self.engine.run_slice(self.repo, "unused", sid)["ok"])
            row = self.engine.recast_slice(self.repo, "unused", sid, reason="reset")
            self.assertEqual(row["previous_head_source"], "imported_ref")
        old = _git.imported_ref("unused", "old")
        unknown = _git.imported_ref("unused", "unknown")
        self.run_and_stage(self.engine, "one")
        landed = self.engine.land_batch(self.repo, "batch")
        self.approve_delivery(self.engine)
        receipt = self.engine.merge_main(self.repo, "delivery", landed["landed_oid"], cleanup=True)
        _git.publish_ref(self.repo, unknown, landed["landed_oid"])
        result = self.engine.gc(self.repo, apply=True, instance_ids=[receipt.instance_id])
        self.assertIn(old, result["removed_refs"])
        self.engine.gc(self.repo, apply=True)
        self.assertEqual(_git.ref_oid(self.repo, unknown), landed["landed_oid"])
        self.assertIsNone(row["archive"])

    def _escalated_draft(self):
        gate = "test -f base.txt"
        self.engine.branch_configure(self.repo, "plan", BranchContract(goal="Plan", gate=gate))
        child = self.engine.open_delegation(self.repo, branch="plan", deputy_id="one", allow=["src/**"],
                                            goal="Deliver", gate=gate)
        path = Path(child["child_wt"])
        (path / "src/a").write_text("draft")
        commit_paths(path, "Draft", "src/a")
        self.engine.escalate_delegation(self.repo, branch=child["child_branch"])
        ref = "refs/bbx/drafts/" + child["delegation_id"]
        self.assertNotIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
        return ref, child["child_branch"], _git.head(path)

    def _rename_missing_deputy(self, branch):
        target = _records.child_ref(branch)
        checkout = next(w.path for w in _git.worktrees(self.repo) if w.branch == target)
        command(self.repo, "worktree", "remove", str(checkout))
        command(self.repo, "branch", "-m", branch, "feat/renamed-deputy")
        self.assertIsNone(_git.ref_oid(self.repo, target))
        return target

    def test_branch_discovery_shares_ownership_and_rechecks_each_deletion_under_lock(self):
        _, first, _ = self._escalated_draft()
        second = self.engine.open_delegation(self.repo, branch="plan", deputy_id="two", allow=["src/**"],
                                             goal="Deliver", gate="test -f base.txt")
        self.engine.escalate_delegation(self.repo, branch=second["child_branch"])
        targets = {self._rename_missing_deputy(first)}
        command(self.repo, "branch", "-m", "feat/renamed-deputy", "feat/saved-first")
        targets.add(self._rename_missing_deputy(second["child_branch"]))
        state = self.repo_state
        ownership = _gc._ownership
        scans = []

        def observe(*args):
            result = ownership(*args)
            with try_lock_existing(state.root / POLICY_LOCK_FILE) as status:
                locked = status == "busy"
            scans.append(locked)
            # Simulate a parent becoming active between discovery and deletion.
            if not locked:
                result[1].clear()
            return result

        inventory = {"branches": [], "removed_branches": [], "warnings": []}
        with patch.object(_gc, "_ownership", observe):
            _gc._branches(self.repo, state, inventory, True)
        self.assertEqual(scans, [False, True, True])
        self.assertEqual({row["target_ref"] for row in inventory["branches"] if row["reclaimable"]}, targets)
        self.assertEqual(inventory["removed_branches"], [])
        for target in targets:
            self.assertIsNotNone(_records.lookup(state, target))

    def test_full_gc_preserves_takeover_by_original_branch_after_rename(self):
        ref, branch, tip = self._escalated_draft()
        target = self._rename_missing_deputy(branch)
        state = self.repo_state
        original = _records.lookup(state, target)
        for apply in (False, True):
            with self.subTest(apply=apply):
                result = self.engine.gc(self.repo, apply=apply)
                binding = next(row for row in result["branches"] if row["target_ref"] == target)
                draft = next(row for row in result["refs"] if row["ref"] == ref)
                self.assertEqual(binding["instance_id"], original.child_instance_id)
                self.assertFalse(binding["reclaimable"])
                self.assertEqual(draft["bucket"], "active")
                self.assertNotIn(target, result["removed_branches"])
                self.assertNotIn(ref, result["removed_refs"])
                self.assertEqual(_records.lookup(state, target), original)
                self.assertEqual(_git.ref_oid(self.repo, ref), tip)
        taken = self.engine.takeover_delegation(self.repo, branch=branch, draft_sha=tip)
        self.assertTrue(taken["takeover_oid"])
        result = self.engine.gc(self.repo, apply=True)
        self.assertIn(target, result["removed_branches"])
        self.assertIn(ref, result["removed_refs"])
        self.assertEqual(_git.ref_oid(self.repo, "refs/heads/feat/renamed-deputy"), tip)

    def test_sealed_parent_releases_missing_deputy_and_draft(self):
        ref, branch, _ = self._escalated_draft()
        target = self._rename_missing_deputy(branch)
        self.approve_delivery(self.engine, "plan")
        receipt = self.engine.merge_main(self.repo, "plan", self.base)
        preview = self.engine.gc(self.repo)
        self.assertIn(receipt.instance_id, preview["sealed_instances"])
        self.assertTrue(next(row["reclaimable"] for row in preview["branches"] if row["target_ref"] == target))
        self.assertTrue(next(row["reclaimable"] for row in preview["refs"] if row["ref"] == ref))
        result = self.engine.gc(self.repo, apply=True)
        self.assertIn(target, result["removed_branches"])
        self.assertIn(ref, result["removed_refs"])

    def test_taken_over_draft_is_disposed_while_parent_is_active(self):
        ref, branch, tip = self._escalated_draft()
        state = self.repo_state
        hot = state.subdir("delegations") / f"{ref.split('/')[-1]}.json"
        cold = state.archive("delegations") / hot.name
        cold.parent.mkdir(parents=True)
        hot.rename(cold)
        self.assertNotIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
        self.engine.takeover_delegation(self.repo, branch=branch, draft_sha=tip)
        result = self.engine.gc(self.repo, apply=True)
        self.assertIn(ref, result["removed_refs"])
        self.assertEqual(next(r["bucket"] for r in result["refs"] if r["ref"] == ref), "disposed")
        self.assertTrue(hot.exists())
        self.assertTrue(cold.exists())

    def test_escalated_draft_lives_until_parent_retires(self):
        ref, _, _ = self._escalated_draft()
        parent = self.engine.resolve_child_worktree(self.repo, "plan").child_wt
        command(self.repo, "worktree", "remove", str(parent))
        command(self.repo, "branch", "-D", "feat/plan")
        self.assertIn(ref, self.engine.gc(self.repo, apply=True)["removed_refs"])
        self.assertTrue(self.repo_state.records("delegations"))

    def test_only_idle_empty_locks_and_stale_indexes_are_removed(self):
        state = self.repo_state
        runs = state.subdir("runs", create=True)
        slices = state.subdir("slices", create=True)
        stale = state.subdir("leases", create=True) / "gone+one.json"
        stale.write_text("{}")
        (runs / "nonempty.lock").write_bytes(b"x")
        (runs / "gone.lock").touch()
        (slices / "gone__one.lock").touch()
        with file_lock(runs / "busy.lock"):
            self.engine.gc(self.repo, apply=True)
            self.assertTrue((runs / "busy.lock").exists())
        self.assertTrue((runs / "nonempty.lock").exists())
        self.assertFalse((runs / "gone.lock").exists())
        self.assertFalse((slices / "gone__one.lock").exists())
        self.assertFalse(stale.exists())
        self.assertTrue((state.root / POLICY_LOCK_FILE).exists())

    def test_gc_retains_unlocked_live_cow_under_cache_case_alias(self):
        self.cache.mkdir(exist_ok=True)
        alias = self.home / ".Cache"
        if not alias.exists() or resolve_canonical_path(alias) != self.cache:
            self.skipTest("requires case-insensitive storage with canonical spelling")
        engine = WorktreeOccEngine(self.edit_worker, active_cow_paths=lambda: active)
        with engine.create_cow_sandbox(self.repo) as handle:
            checkout = handle.checkout
        with patch.dict(os.environ, BBX_CACHE_DIR=str(alias)):
            for active in ((str(checkout),), (str(checkout.parent),)):
                engine.gc(self.repo, apply=True)
                self.assertTrue(checkout.is_dir())
            active = ()
            engine.gc(self.repo, apply=True)
            self.assertFalse(checkout.parent.exists())
        handle.mark_stopped()
