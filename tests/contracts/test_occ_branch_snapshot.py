"""Worktree OCC contracts for branch snapshots, protection, and review archives."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _clones, _delivery, _git
from boxes.worktree_occ._state import State, file_lock, write_json
from contracts.worktree_contract import (
    STATUS_GOAL_PREVIEW_CHARS,
    STATUS_RUNS_LIMIT,
    STATUS_SLICE_PREVIEW_LIMIT,
    BranchContract,
)
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccBranchSnapshotExam(OccTestBase):
    def test_cow_checkout_has_independent_files_and_objects(self):
        engine = WorktreeOccEngine(lambda _: complete())
        (self.repo / "base.txt").write_text("local edit\n", encoding="utf-8")
        with engine.create_cow_sandbox(self.repo) as checkout:
            self.assertEqual(command(checkout, "rev-parse", "HEAD").stdout.strip(), self.base)
            self.assertEqual((checkout / "base.txt").read_text(encoding="utf-8"), "base\n")
            (checkout / "base.txt").write_text("private\n", encoding="utf-8")
            obj = next(path for path in (checkout / ".git/objects").rglob("*") if path.is_file())
            self.assertEqual(obj.stat().st_nlink, 1)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "local edit\n")
        self.assertFalse(checkout.exists())

    def test_cow_from_delivery_worktree_carries_main_for_review_diff(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        (child / "base.txt").write_text("delivery change\n", encoding="utf-8")
        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged:
                    command(child, "add", "base.txt")
                with self.assertRaises(BbxError) as dirty, engine.create_cow_sandbox(child):
                    self.fail("Opened a CoW diagnostic on uncommitted delivery changes")
                self.assertEqual(dirty.exception.code, "DIRTY_CHILD_WORKTREE")
        command(child, "commit", "-am", "Delivery change")
        (self.repo / "src/protected.txt").write_text("main change\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        expected = command(child, "diff", "refs/heads/main...HEAD").stdout
        self.assertIn("+delivery change\n", expected)

        with engine.create_cow_sandbox(child) as checkout:
            self.assertEqual(_git.head(checkout), _git.head(child))
            self.assertEqual(_git.ref_oid(checkout, _git.MAIN_REF), _git.head(self.repo))
            self.assertEqual(command(checkout, "diff", "refs/heads/main...HEAD").stdout, expected)

    def test_branch_snapshot_lock_order_and_policy_reentrancy(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        _, state = _git.repository(self.repo)
        with state.policy_lock():
            with patch("boxes.worktree_occ._state.file_lock", side_effect=AssertionError("second flock")):
                with state.policy_lock():
                    pass
            with self.assertRaises(BbxError) as busy, file_lock(state.root / ".policy.lock", blocking=False):
                self.fail("The policy lock was released by its nested context")
            self.assertEqual(busy.exception.code, "SLICE_LOCK_BUSY")

        stack = []
        acquisitions = set()
        ranks = {"slice_lock": 0, "run_lock": 1, "policy_lock": 2}

        def trace(name):
            original = getattr(State, name)

            @contextmanager
            def traced(*args, **kwargs):
                if stack:
                    self.assertLessEqual(ranks[stack[-1]], ranks[name], (stack, name))
                stack.append(name)
                acquisitions.add(tuple(stack))
                try:
                    with original(*args, **kwargs):
                        yield
                finally:
                    stack.pop()
            return traced

        create_worker = _clones.create_worker

        def clone_without_policy(*args, **kwargs):
            self.assertEqual(stack, ["slice_lock"])
            return create_worker(*args, **kwargs)

        with (patch.object(State, "policy_lock", trace("policy_lock")),
              patch.object(State, "run_lock", trace("run_lock")),
              patch.object(State, "slice_lock", trace("slice_lock")),
              patch.object(_clones, "create_worker", side_effect=clone_without_policy)):
            self.init(engine, "one")
            self.assertIn(("run_lock", "policy_lock"), acquisitions)
            self.assertTrue(engine.run_slice(self.repo, "batch", "one", auto_stage=True)["staged"])
            acquisitions.clear()
            with state.slice_lock("batch", "one"):
                self.assertTrue(engine.land_batch(self.repo, "batch")["advanced"])
            self.assertIn(("slice_lock", "run_lock", "policy_lock"), acquisitions)

            with engine.open_branch_review(self.repo, "delivery") as review:
                acquisitions.clear()
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                            agy_session_dir=str(self.root))
            self.assertEqual(acquisitions, {("policy_lock",)})

    def test_contract_upsert_rechecks_old_staged_slice_at_publication(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        contract = BranchContract(goal="Ship", gate="test -f base.txt", agy_session_dir=str(self.root))
        original = engine.branch_configure(self.repo, "delivery", contract)
        self.assertEqual(original.contract_version, 1)
        self.assertEqual(engine.branch_configure(self.repo, "delivery", contract), original)
        with engine.open_branch_review(self.repo, "delivery") as review:
            engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True})
        run = self.init(engine, "late")
        self.assertEqual(run["slices"]["late"]["spec"]["contract_version"], original.contract_version)
        self.assertTrue(engine.run_slice(self.repo, "batch", "late", auto_stage=True)["staged"])
        updated = replace(contract, protect=("src/late.txt",))
        prepare = _delivery._prepare

        def upsert_during_prepare(*args, **kwargs):
            snapshot = engine.branch_configure(self.repo, "delivery", updated)
            self.assertEqual(snapshot.instance_id, original.instance_id)
            self.assertEqual(snapshot.contract_version, 2)
            return prepare(*args, **kwargs)

        with (patch.object(_delivery, "_prepare", side_effect=upsert_during_prepare),
              self.assertRaises(BbxError) as rejected):
            engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(rejected.exception.code, "GIT_FENCE_DENY")
        self.assertIn("src/late.txt", str(rejected.exception))
        self.assertEqual(_git.head(run["child_wt"]), self.base)
        [status] = engine.status(self.repo)["branches"]
        self.assertEqual(status["review_status"], "CONTRACT_CHANGED")
        self.assertIsNone(status["plan"])
        self.assertEqual(status["goal"], updated.goal)
        self.assertEqual(status["gate"], updated.gate)
        self.assertEqual(status["protect"], list(updated.protect))
        self.assertEqual(engine.resolve_child_worktree(self.repo, "delivery").protect, updated.protect)
        self.assertEqual(self.init(engine, "late")["slices"]["late"]["spec"], run["slices"]["late"]["spec"])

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

    def test_legacy_branch_snapshot_and_gc_recheck_under_lock(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = engine.child_create(self.repo, "delivery")
        target = child.target_ref
        _, state = _git.repository(self.repo)
        path = _delivery._instance_path(state, target)
        write_json(path, {"target_ref": target, "instance_id": child.instance_id})
        legacy = _delivery.load_branch_snapshot(state, target)
        self.assertFalse(legacy.contract.configured)
        self.assertEqual(legacy.contract_version, 1)
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertEqual(review.instance_id, legacy.instance_id)
            self.assertFalse(review.contract.configured)
        command(self.repo, "worktree", "remove", child.child_wt)
        command(self.repo, "branch", "-D", child.branch)
        self.assertTrue(engine.gc(self.repo)["branches"][0]["reclaimable"])

        original_lock = State.policy_lock

        @contextmanager
        def restore_ref_before_lock(locked_state):
            _git.publish_ref(self.repo, target, self.base)
            with original_lock(locked_state):
                yield

        with patch.object(State, "policy_lock", restore_ref_before_lock):
            self.assertEqual(engine.gc(self.repo, apply=True)["removed_branches"], [])
        self.assertEqual(_delivery.load_branch_snapshot(state, target), legacy)
        command(self.repo, "branch", "-D", child.branch)

        @contextmanager
        def replace_snapshot_before_lock(locked_state):
            with original_lock(locked_state):
                _delivery.save_branch_snapshot(state, replace(legacy, instance_id="inst_replacement"))
                yield

        with patch.object(State, "policy_lock", replace_snapshot_before_lock):
            self.assertEqual(engine.gc(self.repo, apply=True)["removed_branches"], [])
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_branches"], [target])
        self.assertFalse(path.exists())

    def test_child_ref_prefixes_slugs_and_rejects_non_feature_refs(self):
        for branch in ("delivery", "feat/delivery", "refs/heads/feat/delivery"):
            with self.subTest(branch=branch):
                self.assertEqual(_delivery.child_ref(branch), "refs/heads/feat/delivery")
        for branch, code in (("main", "MAIN_BRANCH_DENY"), ("MAIN", "MAIN_BRANCH_DENY"),
                             ("refs/heads/main", "MAIN_BRANCH_DENY"), ("HEAD", "BAD_BRANCH"),
                             ("bugfix/x", "BAD_CHILD_BRANCH"), ("refs/heads/delivery", "BAD_CHILD_BRANCH")):
            with self.subTest(branch=branch), self.assertRaises(BbxError) as err:
                _delivery.child_ref(branch)
            self.assertEqual(err.exception.code, code)

    def test_resolve_child_worktree_requires_the_managed_registration(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        status = engine.resolve_child_worktree(self.repo, "delivery")
        self.assertFalse(status.registered)
        self.assertFalse(status.child_wt.exists())
        self.assertIsNone(engine.resolve_child_worktree(self.repo, "main"))
        self.assertIsNone(engine.resolve_child_worktree(self.root, "delivery"))

        child = engine.child_create(self.repo, "delivery")
        self.assertEqual(Path(child.child_wt), status.child_wt)
        registered = engine.resolve_child_worktree(self.repo, child.target_ref)
        self.assertEqual(registered.child_wt, status.child_wt)
        self.assertTrue(registered.registered)
        self.assertEqual(engine.resolve_child_worktree(status.child_wt, child.branch), registered)

        duplicate = self.root / "duplicate"
        command(self.repo, "worktree", "add", "--force", str(duplicate), child.branch)
        self.assertEqual(engine.resolve_child_worktree(self.repo, child.branch), status)
        command(self.repo, "worktree", "remove", str(duplicate))
        self.assertEqual(engine.resolve_child_worktree(self.repo, child.branch), registered)

        moved = status.child_wt.rename(self.root / "moved")
        status.child_wt.symlink_to(moved, target_is_directory=True)
        self.assertEqual(engine.resolve_child_worktree(self.repo, child.branch), status)

    def test_run_matches_only_its_current_branch_instance(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        run = self.init(engine, "one")
        engine.child_create(self.repo, "other")
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery"))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "other"))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "main"))
        self.assertFalse(engine.run_matches_branch(self.repo, "missing", "delivery"))
        self.assertFalse(engine.run_matches_branch(self.repo, "../batch", "delivery"))
        self.assertFalse(engine.run_matches_branch(self.root, "batch", "delivery"))

        command(self.repo, "worktree", "remove", run["child_wt"])
        command(self.repo, "branch", "-D", "feat/delivery")
        recreated = engine.child_create(self.repo, "delivery")
        self.assertNotEqual(recreated.instance_id, run["instance_id"])
        self.assertEqual(recreated.child_wt, run["child_wt"])
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery"))

    def test_run_binding_requires_protection_in_every_current_and_staged_spec(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "legacy", "current")
        required = (" SRC/PROTECTED.TXT ", "docs/")
        protected_scope = {"allowed": ["src/**"], "protected": ["src/protected.txt", "DOCS/**"]}
        engine.update_spec(self.repo, "batch", "current", patch={"scope": protected_scope})
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery", (required[0],)))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", required))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", ("../docs",)))

        self.assertTrue(engine.run_slice(self.repo, "batch", "legacy", auto_stage=True)["staged"])
        # Model a stored run whose current protection was strengthened after staging.
        _, state = _git.repository(self.repo)
        run = state.run("batch")
        run["slices"]["legacy"]["spec"]["scope"] = protected_scope
        state.save_run(run)
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery", (required[0],)))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", required))

    def test_repository_status_ranks_live_runs_before_newer_stale_runs(self):
        engine = WorktreeOccEngine(lambda request: self.fail("Unexpected worker dispatch"))
        stale = self.init(engine, "old", run_id="old")
        engine.merge_main(self.repo, "delivery", self.base, cleanup=True)
        live = self.init(engine, "new", run_id="new")
        self.assertNotEqual(stale["instance_id"], live["instance_id"])
        _, state = _git.repository(self.repo)
        runs_dir, merges_dir = state.subdir("runs"), state.subdir("merges")
        slice_ids = [f"slice-{index}" for index in range(STATUS_SLICE_PREVIEW_LIMIT + 1)]
        goal = "g" * (STATUS_GOAL_PREVIEW_CHARS + 1)
        planned = {sid: {"spec": {"intent": "Long intent"}, "rounds": [{"round_id": "r1"}],
                         "staged_oid": self.base if index < 2 else None}
                   for index, sid in enumerate(slice_ids)}
        live.update(goal=goal, planned_slices=slice_ids, slices=planned, manifest={"new": live["manifest"]["new"]})
        state.save_run(live)
        os.utime(runs_dir / "new.json", ns=(1, 1))
        merge_run_ids = [f"batch-{index}" for index in range(STATUS_SLICE_PREVIEW_LIMIT + 1)]
        for index in range(STATUS_RUNS_LIMIT + 2):
            run_id = f"old-{index:02}"
            state.save_run({**stale, "run_id": run_id})
            os.utime(runs_dir / f"{run_id}.json", ns=(2, 2))
            verified = f"{index + 1:040x}"
            merge_path = merges_dir / f"{verified}.json"
            write_json(merge_path, {
                "verified_sha": verified, "target_ref": live["target_ref"], "main_after": verified,
                "merged_at": f"2026-01-{index + 1:02}", "run_ids": merge_run_ids,
                "slice_dispositions": {run_id: {sid: "engine_landed" for sid in slice_ids}
                                       for run_id in merge_run_ids},
            })
            os.utime(merge_path, ns=(1, 1))
        os.utime(runs_dir / "old.json", ns=(2, 2))

        status = engine.status(self.repo)
        self.assertEqual(status["total_runs"], STATUS_RUNS_LIMIT + 4)
        self.assertEqual(status["total_merges"], STATUS_RUNS_LIMIT + 3)
        self.assertEqual(len(status["runs"]), STATUS_RUNS_LIMIT)
        self.assertEqual(len(status["merges"]), STATUS_RUNS_LIMIT)
        first, *history = status["runs"]
        self.assertEqual((first["run_id"], first["state"]), ("new", "active"))
        self.assertEqual([row["run_id"] for row in history],
                         [f"old-{index:02}" for index in range(STATUS_RUNS_LIMIT + 1, 2, -1)])
        self.assertTrue(all(row["state"] == "stale" for row in history))
        self.assertEqual(first["goal"], goal[:STATUS_GOAL_PREVIEW_CHARS])
        self.assertEqual(first["planned_slices"], slice_ids[:STATUS_SLICE_PREVIEW_LIMIT])
        self.assertEqual((first["total_slices"], first["staged_slices"]), (len(slice_ids), 2))
        self.assertNotIn("manifest", first)
        self.assertNotIn("slices", first)
        self.assertEqual(engine.status(self.repo, "new"), {"run": live})
        self.assertEqual([row["verified_sha"] for row in status["merges"]],
                         [f"{index:040x}" for index in range(STATUS_RUNS_LIMIT + 2, 2, -1)])
        self.assertEqual(status["merges"][0]["runs"], merge_run_ids[:STATUS_SLICE_PREVIEW_LIMIT])
        self.assertTrue(all("slice_dispositions" not in row for row in status["merges"]))


if __name__ == "__main__":
    unittest.main()
