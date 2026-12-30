"""OCC garbage collection against real Git refs, locks and host caches."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
from time import time
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _gc, _git, _legacy_jj_gc, _records
from boxes.worktree_occ._state import write_json
from contracts.ports.runner_contract import StopConfirmation
from contracts.ports.worktree_contract import BranchContract, CONSULT_ARCHIVE_DIR, STATUS_RUNS_LIMIT
from contracts.primitives.atomic_io import file_lock, try_lock_existing
from contracts.primitives.runtime_env import resolve_canonical_path
from tests._support.lease import spec
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError, COLD_ARCHIVE_RETENTION_SEC, POLICY_LOCK_FILE, WORKTREE_ROOT_PREFIX


class OccGcExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.edit_worker)
        self.cache = self.home / ".cache"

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

    def test_cow_lock_precedes_visibility_and_pool_snapshot(self):
        active = None
        engine = WorktreeOccEngine(self.edit_worker, active_cow_paths=lambda: active)
        with engine.create_cow_sandbox(self.repo) as handle:
            path = handle.checkout.parent
            module = handle.checkout / "go-mod"
            module.mkdir()
            (module / "source.go").touch()
            module.chmod(0o555)
            with try_lock_existing(path / ".cow.lock") as status:
                self.assertEqual(status, "busy")
            active = ()
            engine.gc(self.repo, apply=True)
            self.assertTrue(path.exists())
        for active in (None, (str(handle.checkout),)):
            engine.gc(self.repo, apply=True)
            self.assertTrue(path.exists())
        other = WorktreeOccEngine(self.edit_worker, config_dir=self.home / "other", active_cow_paths=lambda: ())
        other.gc(self.repo, apply=True)
        self.assertTrue(path.exists())
        prefix = path.name.replace("bbx-cow-", ".staging-cow-")
        staging = path.parent / (prefix + "-old")
        staging.mkdir()
        os.utime(staging, (1, 1))
        fresh = path.parent / (prefix + "-new")
        fresh.mkdir()

        def snapshot():
            with try_lock_existing(path / ".cow.lock") as status:
                self.assertEqual(status, "busy")
            return ()

        engine = WorktreeOccEngine(self.edit_worker, active_cow_paths=snapshot)
        engine.gc(self.repo, apply=True)
        self.assertFalse(path.exists())
        handle.mark_stopped()
        self.assertFalse(staging.exists())
        self.assertTrue(fresh.exists())

    def test_stopped_attempt_and_cancelled_unbuilt_workspace_are_stable(self):
        item = {"ready": False, "rounds": [], "lease": {"state": "ABORTED"}}
        self.assertTrue(_gc._stable(item))
        attempt = {"state": "started", "owner_pid": 123, "ended_at": "stopped"}
        item.update(ready=True, rounds=[attempt])
        self.assertFalse(_gc._stable(item))
        del attempt["owner_pid"]
        self.assertTrue(_gc._stable(item))
        item["lease"]["state"] = "UNKNOWN"
        self.assertFalse(_gc._stable(item))

    def test_sharded_and_graph_locks_and_cold_probes(self):
        root = self.repo_state.root
        paths = [root / name for name in ("locks/runs/aa/gone.lock", "locks/slices/bb/gone__x.lock",
                                          "jj-locks/inst_gone.lock")]
        for path in paths:
            path.parent.mkdir(parents=True)
            path.touch()
        probes = self.cache / "bbx-guard"
        cold = probes / "bbx-merge-probe-stale"
        cold.mkdir(parents=True)
        os.utime(cold, (1, 1))
        fresh = probes / "bbx-merge-probe-fresh"
        fresh.mkdir()
        before = set(root.rglob("*"))
        self.engine.gc(self.repo)
        self.assertEqual(before, set(root.rglob("*")))
        self.assertTrue(cold.exists())
        result = self.engine.gc(self.repo, apply=True)
        self.assertEqual(set(result["removed_locks"]), set(map(str, paths)))
        self.assertEqual(result["removed_probes"], [str(cold)])
        self.assertTrue(fresh.exists())

    def test_legacy_draft_reclamation_preserves_untrusted_ignores_and_dirty_files(self):
        item = {"base_sha": self.base, "head_sha": self.base}
        worker = self.root / "draft"
        command(self.repo, "clone", "--quiet", "--no-local", str(self.repo), str(worker))
        self.assertTrue(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        hidden = worker / "src/build"
        hidden.mkdir()
        (hidden / ".gitignore").write_text("*\n")
        (hidden / "payload").touch()
        self.assertFalse(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        shutil.rmtree(hidden)
        (worker / "base.txt").write_text("draft\n")
        self.assertFalse(_legacy_jj_gc.reclaimable(self.repo, worker, item))

    def test_recast_keeps_the_original_draft_identity_and_content_for_gc(self):
        self.init(self.engine, "one")
        result = self.engine.run_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["one"]
        item.update(workspace_generation=1, generation=2, workspace_timing={})
        state.save_run(run)
        name = _legacy_jj_gc.workspace_name(run, item)
        worker = Path(item["wt_real"])
        command(self.repo, "clone", "--quiet", "--no-local", str(self.repo), str(worker))
        draft = worker / "src/one.txt"
        draft.write_bytes(_git.output(self.repo, "show", result["head_sha"] + ":src/one.txt"))
        for _ in range(2):
            self.engine.recast_slice(self.repo, "batch", "one")
            item = state.run("batch")["slices"]["one"]
            self.assertIsNone(item["workspace_generation"])
            self.assertEqual(_legacy_jj_gc.workspace_name(run, item), name)
            self.assertTrue(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        draft.unlink()
        self.assertFalse(_legacy_jj_gc.reclaimable(self.repo, worker, item))
        item["retired_workspace"]["generation"] = item["generation"] + 1
        with self.assertRaises(BbxError) as invalid:
            _legacy_jj_gc.workspace_name(run, item)
        self.assertEqual(invalid.exception.code, "WORKER_GIT_DENY")

    def test_legacy_graph_removal_counts_only_deleted_directories(self):
        state = self.repo_state
        for has_graph, has_journal in ((False, True), (True, True), (False, False)):
            with self.subTest(graph=has_graph, journal=has_journal):
                owner = {"instance_id": "inst_" + "a" * 32}
                graph = _legacy_jj_gc._graph(state, owner)
                journal = _legacy_jj_gc._journal(state, owner, create=True)
                graph.parent.mkdir(parents=True)
                if has_graph:
                    command(graph.parent, "init", "--quiet", "--template=", str(graph))
                if has_journal:
                    write_json(journal, {"expected_op_id": "owned"})
                with (patch.object(_legacy_jj_gc, "_check_store"),
                      patch.object(_legacy_jj_gc, "_operation", return_value="owned"),
                      patch.object(_legacy_jj_gc, "_workspace_names", return_value={"default"})):
                    preview = self.engine.gc(self.repo)
                    self.assertFalse(preview["warnings"])
                    self.assertEqual(preview["removed_graphs"], [])
                    self.assertEqual(graph.is_dir(), has_graph)
                    self.assertEqual(journal.is_file(), has_journal)
                    self.assertTrue(graph.parent.is_dir())
                    if has_graph:
                        with patch.object(_legacy_jj_gc, "rmtree_owned", side_effect=OSError("delete failed")):
                            failed = self.engine.gc(self.repo, apply=True)
                        self.assertTrue(failed["warnings"])
                        self.assertEqual(failed["removed_graphs"], [])
                        self.assertTrue(graph.is_dir())
                        self.assertTrue(journal.is_file())
                    result = self.engine.gc(self.repo, apply=True)
                self.assertFalse(result["warnings"])
                self.assertEqual(result["removed_graphs"], [str(graph)] if has_graph else [])
                self.assertIn(str(graph.parent), result["removed_directories"])
                self.assertFalse(graph.parent.exists())
                self.assertFalse(journal.exists())
                replay = self.engine.gc(self.repo, apply=True)
                self.assertFalse(replay["warnings"])
                self.assertEqual(replay["removed_graphs"], [])
                self.assertNotIn(str(graph.parent), replay["removed_directories"])
                self.assertFalse(graph.parent.exists())
                self.assertFalse(journal.exists())

    def test_legacy_gc_checks_binding_operation_and_entire_batch_before_removal(self):
        legacy = self.repo_state.workspace_root
        state_root = self.repo_state.root
        state_root.mkdir()
        (state_root / "workspace_id").write_text("Moved_repo-123456")
        run = self.init(self.engine, "first", "second")
        state = self.repo_state
        graph = legacy / ".branches" / run["instance_id"] / "branch_jj"
        graph.mkdir(parents=True)
        journal = state.subdir("jj", create=True) / f"{run['instance_id']}.json"
        write_json(journal, {"expected_op_id": "owned"})
        workers = {}
        for sid, item in run["slices"].items():
            worker = legacy / "batch" / f"wt-{sid}"
            worker.mkdir(parents=True)
            workers[sid] = worker
            item["wt_real"] = str(worker)
        state.save_run(run)
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        binding = legacy / ".bbx-workspace.json"
        write_json(binding, {"common_git": str(self.home)})
        self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
        binding.unlink()

        def remove(repo, local, batch, item, fence, primary_graph):
            self.assertEqual(local.workspace_root, legacy)
            workers[item["slice_id"]].rmdir()

        with (patch.object(_legacy_jj_gc, "inspect_worker", side_effect=lambda *args: Path(args[2]["wt_real"])),
              patch.object(_legacy_jj_gc, "_operation", return_value="unexpected") as operation,
              patch.object(_legacy_jj_gc, "reclaimable", side_effect=[True, False, True, True]),
              patch.object(_legacy_jj_gc, "remove_worker", side_effect=remove),
              patch.object(_legacy_jj_gc, "_check_store"),
              patch.object(_legacy_jj_gc, "_workspace_names", return_value={"default"})):
            self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
            operation.return_value = "owned"
            self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
            self.assertTrue(journal.exists())
            graph.rmdir()
            command(graph.parent, "init", "--quiet", "--template=", str(graph))
            result = self.engine.gc(self.repo, apply=True)
        self.assertCountEqual(result["removed_clones"], [str(path) for path in workers.values()])
        self.assertEqual(result["removed_graphs"], [str(graph)])
        self.assertFalse(journal.exists())
        self.assertFalse(legacy.exists())

    def _legacy_graphs(self, *, alias=False, dirty=False):
        raw = self.root.with_name(self.root.name.swapcase()) if alias else self.root
        if alias and (not raw.exists() or resolve_canonical_path(raw) != self.root):
            self.skipTest("requires case-insensitive storage with canonical spelling")
        runs = [self.init(self.engine, "one")]
        if dirty:
            runs.append(self.init(self.engine, "two", run_id="draft"))
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base, cleanup=True)
        state = self.repo_state
        self.assertFalse(Path(runs[0]["child_wt"]).exists())
        (state.workspace_root / ".bbx-workspace.json").unlink()
        key = _git._path_workspace_id(raw / state.common.relative_to(self.root))
        legacy = self.root / f"{WORKTREE_ROOT_PREFIX}{key}"
        (legacy / "children/delegations").mkdir(parents=True)
        names = {"default"}
        for batch in runs:
            run = state.run(batch["run_id"])
            item, = run["slices"].values()
            path = legacy / run["run_id"] / Path(item["wt_real"]).name
            path.mkdir(parents=True)
            item["wt_real"] = str(raw / path.relative_to(self.root))
            state.save_run(run)
            names.add(_legacy_jj_gc.workspace_name(run, item))
        if not alias:
            (state.root / "workspace_id").write_text("Moved_repo-123456")
        current = self.repo_state
        _git.ensure_workspace_identity(self.repo, current)
        primary = _legacy_jj_gc._graph(current, run)
        old = legacy / primary.relative_to(current.workspace_root)
        for graph in (old,) if alias else (old, primary):
            graph.mkdir(parents=True)
            command(graph, "init", "--quiet", "--template=")
        journal = _legacy_jj_gc._journal(state, run, create=True)
        write_json(journal, {"expected_op_id": "old" if alias else "primary"})

        for name, effect in (
            ("inspect_worker", lambda local, batch, item, fence: resolve_canonical_path(item["wt_real"])),
            ("_operation", lambda graph: "old" if graph == old else "primary"),
            ("_workspace_names", lambda graph: names if graph == old else {"default"}),
            ("_jj", AssertionError("No workspace mutation during GC")),
        ):
            self.enterContext(patch.object(_legacy_jj_gc, name, side_effect=effect))
        self.enterContext(patch.object(_legacy_jj_gc, "_check_store"))
        self.enterContext(patch.object(_legacy_jj_gc, "reclaimable",
                                       side_effect=lambda repo, worker, item: worker.parent.name != "draft"))
        return legacy, old, primary, journal

    def test_unbound_case_alias_without_child_rejects_copy(self):
        legacy, old, _, journal = self._legacy_graphs(alias=True)
        copy = shutil.copytree(self.repo, self.root / "copy")
        (copy / ".git/bbx/workspace_id").unlink()
        state = self.repo_state
        with patch.object(Path, "samefile", return_value=False), self.assertRaises(BbxError) as conflict:
            _gc._batch_state(state, state.run("batch"), {})
        self.assertEqual(conflict.exception.code, "WORKSPACE_ROOT_CONFLICT")
        denied = self.engine.gc(copy, apply=True)
        self.assertTrue(denied["warnings"])
        self.assertFalse(denied["removed_clones"])
        self.assertTrue(old.exists() and journal.exists())
        result = self.engine.gc(self.repo, apply=True)
        self.assertFalse(result["warnings"])
        self.assertEqual(result["removed_graphs"], [str(old)])
        self.assertFalse(legacy.exists())

    def test_split_graphs_remove_journal_after_primary(self):
        legacy, old, primary, journal = self._legacy_graphs()
        write_json(journal, {"expected_op_id": "unknown"})
        denied = self.engine.gc(self.repo, apply=True)
        self.assertTrue(denied["warnings"])
        self.assertFalse(denied["removed_clones"])
        write_json(journal, {"expected_op_id": "primary"})
        result = self.engine.gc(self.repo, apply=True)
        self.assertFalse(result["warnings"])
        self.assertEqual(result["removed_graphs"], [str(old), str(primary)])
        self.assertFalse(journal.exists() or legacy.exists() or primary.exists())

    def test_split_graphs_keep_primary_for_dirty_legacy_batch(self):
        legacy, old, primary, journal = self._legacy_graphs(dirty=True)
        original = journal.read_bytes()
        for expected in ([str(legacy / "batch/wt-one")], []):
            result = self.engine.gc(self.repo, apply=True)
            self.assertFalse(result["warnings"])
            self.assertEqual(result["removed_clones"], expected)
            self.assertFalse(result["removed_graphs"])
            self.assertTrue(old.exists() and primary.exists() and (legacy / "draft/wt-two").exists())
            self.assertEqual(journal.read_bytes(), original)

    def test_cleaned_unbound_run_archives_after_repository_rename(self):
        run = self.init(self.engine, "one")
        self.run_and_stage(self.engine, "one")
        landed = self.engine.land_batch(self.repo, "batch")
        self.approve_delivery(self.engine)
        receipt = self.engine.merge_main(self.repo, "delivery", landed["landed_oid"], cleanup=True)
        cleaned = self.engine.gc(self.repo, apply=True, instance_ids=[receipt.instance_id])
        self.assertEqual(cleaned["removed_clones"], [])
        self.assertEqual(cleaned["removed_graphs"], [])
        state = self.repo_state
        self.assertFalse(Path(run["child_wt"]).exists())
        (state.root / "workspace_id").unlink()
        (state.workspace_root / ".bbx-workspace.json").unlink()
        hot = state.subdir("runs") / "batch.json"
        original = hot.read_bytes()
        os.utime(hot, ns=(1, 1))
        for number in range(STATUS_RUNS_LIMIT):
            state.save_run(dict(state.run("batch"), run_id=f"recent{number}", slices={}, planned_slices=[]))
        copy = shutil.copytree(self.repo, self.root / "copy")
        residue = state.workspace_root / "batch/.recast-old"
        residue.mkdir(parents=True)
        denied = self.engine.gc(copy, apply=True)
        self.assertTrue(denied["warnings"])
        self.assertTrue(residue.exists())
        self.assertTrue((copy / ".git/bbx/runs/batch.json").exists())
        residue.rmdir()
        self.repo = self.repo.rename(self.root / "renamed")
        cold = self.repo_state.archive("runs") / hot.name
        for apply in (False, True):
            result = self.engine.gc(self.repo, apply=apply)
            self.assertFalse(result["warnings"])
            self.assertEqual(cold.exists(), apply)
            self.assertFalse(any(state.workspace_root in Path(path).parents or Path(path) == state.workspace_root
                                 for path in result["removed_directories"]))
        self.assertEqual(cold.read_bytes(), original)

    def test_unbound_legacy_gc_distinguishes_copy_from_rename(self):
        run = self.init(self.engine, "one")
        state = self.repo_state
        worker = Path(run["slices"]["one"]["wt_real"])
        worker.mkdir(parents=True)
        graph = state.workspace_root / ".branches" / run["instance_id"] / "branch_jj"
        graph.mkdir(parents=True)
        command(graph, "init", "--quiet", "--template=")
        journal = state.subdir("jj", create=True) / f"{run['instance_id']}.json"
        write_json(journal, {"expected_op_id": "owned"})
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base)
        (state.root / "workspace_id").unlink()
        (state.workspace_root / ".bbx-workspace.json").unlink()
        copy = shutil.copytree(self.repo, self.root / "copy")
        with (patch.object(_legacy_jj_gc, "inspect_worker", return_value=worker),
              patch.object(_legacy_jj_gc, "_operation", return_value="owned"),
              patch.object(_legacy_jj_gc, "reclaimable", return_value=True),
              patch.object(_legacy_jj_gc, "remove_worker", side_effect=lambda *_: worker.rmdir()),
              patch.object(_legacy_jj_gc, "_check_store"),
              patch.object(_legacy_jj_gc, "_workspace_names", return_value={"default"})):
            for apply in (False, True):
                denied = self.engine.gc(copy, apply=apply)
                self.assertTrue(denied["warnings"])
                self.assertTrue(worker.exists() and graph.exists() and journal.exists())
                self.assertTrue((copy / ".git/bbx/jj" / journal.name).exists())
            self.repo = self.repo.rename(self.root / "renamed")
            backlink, = (self.repo / ".git/worktrees").glob("*/gitdir")
            original = backlink.read_bytes()
            backlink.write_text(str(self.home / ".git"))
            self.assertFalse(self.engine.gc(self.repo, apply=True)["removed_clones"])
            self.assertTrue(worker.exists() and graph.exists())
            backlink.write_bytes(original)
            result = self.engine.gc(self.repo, apply=True)
        self.assertEqual(result["removed_clones"], [str(worker)])
        self.assertEqual(result["removed_graphs"], [str(graph)])
        self.assertFalse((self.repo / ".git/bbx/jj" / journal.name).exists())

    def test_worker_path_error_vetoes_whole_batch(self):
        run = self.init(self.engine, "first", "second")
        state = self.repo_state
        archive = state.workspace_root / "batch/.recast-first"
        archive.mkdir(parents=True)
        item = run["slices"]["first"]
        item["staged_oid"] = self.base
        Path(item["wt_real"]).mkdir()
        run["slices"]["second"]["wt_real"] = str(self.root)
        state.save_run(run)
        owners = {}
        out = dict(clones=[], warnings=[], archives=[], removed_archives=[], removed_clones=[])
        merge = {"run_ids": ["batch"], "slice_dispositions": {"batch": {
            "first": "engine_landed", "second": "engine_landed"}}}
        with (patch.object(_legacy_jj_gc, "inspect_worker"), patch.object(_legacy_jj_gc, "reclaimable",
                                                                      return_value=True),
              patch.object(_legacy_jj_gc, "remove_worker") as remove):
            self.assertFalse(_gc._batch(self.repo, state, run, None, out, True, merge, True, owners))
            remove.assert_not_called()
        self.assertIn("WORKER_PATH_DENY", out["warnings"][0]["detail"])
        self.assertTrue(archive.exists())
        self.assertTrue(all(not disposed for _, _, disposed in owners.values()))

    def test_review_age_and_active_instance(self):
        branch = self.engine.branch_configure(self.repo, "plan", BranchContract())
        root = self.cache / "bbx-reviews"
        old = time() - COLD_ARCHIVE_RETENTION_SEC - 10
        sealed = self.engine.branch_configure(self.repo, "sealed", BranchContract())
        self.approve_delivery(self.engine, "sealed")
        self.engine.merge_main(self.repo, "sealed", self.base)
        for name in (branch.instance_id, sealed.instance_id, "inst_cold", "inst_recent"):
            path = root / name
            path.mkdir(parents=True)
            (path / "review").touch()
            if name != "inst_recent":
                os.utime(path / "review", (old, old))
            os.utime(path, (old, old))
        self.engine.gc(self.repo, apply=True, instance_ids=[branch.instance_id])
        self.assertTrue((root / "inst_cold").exists())
        self.engine.gc(self.repo, apply=True)
        self.assertEqual({p.name for p in root.iterdir()}, {branch.instance_id, "inst_recent", "inst_cold"})

    def test_clean_and_missing_child_worktrees(self):
        children = self.repo_state.workspace_root / "children"
        for name in ("clean", "dirty", "missing", "locked"):
            command(self.repo, "worktree", "add", "--detach", str(children / name), self.base)
        (children / "dirty/untracked").touch()
        command(self.repo, "worktree", "lock", str(children / "locked"))
        shutil.rmtree(children / "missing")
        self.engine.gc(self.repo, apply=True)
        self.assertEqual({w.path for w in _git.worktrees(self.repo)},
                         {self.repo, children / "dirty", children / "locked"})
