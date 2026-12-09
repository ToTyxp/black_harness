"""Worktree OCC contracts for dirty worktrees, retry, and recovery."""

import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccRecoveryExam(OccTestBase):
    def interrupt_reverify_stage(self, engine, sid):
        staged_ref = _git.staged_ref("batch", sid)
        publish = _git.publish_ref

        def interrupt(repo, ref, oid):
            publish(repo, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.reverify_slice(self.repo, "batch", sid, auto_stage=True, expect_round=1)
        return staged_ref

    def test_interrupted_round_can_continue_committed_progress(self):
        head = None

        def worker(request):
            nonlocal head
            payload = parsed_prompt(request)
            if payload["round_id"] == "r1":
                head = self.commit(request)
                raise KeyboardInterrupt
            self.assertEqual(payload["expected_head_sha"], head)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "resume")
        with self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "resume")
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "resume")
        self.assertEqual(err.exception.code, "ROUND_INTERRUPTED")
        with self.verifier(side_effect=self.verify_output):
            result = engine.run_slice(self.repo, "batch", "resume", continue_turn=True, expect_round=1, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["staged_oid"], head)

    def test_reverify_and_recast_keep_committed_progress(self):
        turns = []

        def worker(request):
            turns.append(self.commit(request))
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "retry")
        with self.verifier(return_value=3):
            bad = engine.run_slice(self.repo, "batch", "retry")
        self.assertEqual(bad["reason"], "VERIFY_NONZERO_EXIT", bad)
        spec = engine.update_spec(self.repo, "batch", "retry", patch={"intent": "Retry the check"})
        self.assertEqual(spec["spec_version"], 2)
        cast = engine.recast_slice(self.repo, "batch", "retry", reason="Restart")
        self.assertEqual(cast["previous_head_source"], "worktree")
        self.assertEqual(cast["previous_head_sha"], turns[0])
        self.assertNotIn("damaged_reason", cast)
        self.assertEqual(command(Path(cast["archive"]), "rev-parse", "HEAD").stdout.strip(), turns[0])
        self.assertEqual(command(Path(run["slices"]["retry"]["wt_real"]), "rev-parse", "HEAD").stdout.strip(), self.base)
        with self.verifier(return_value=3):
            engine.run_slice(self.repo, "batch", "retry", expect_round=1)
        with self.verifier(side_effect=self.verify_output):
            verified = engine.reverify_slice(self.repo, "batch", "retry", expect_round=2, auto_stage=True)
        self.assertTrue(verified["staged"], verified)
        self.assertEqual(verified["staged_oid"], turns[1])
        self.assertEqual(len(turns), 2)

    def test_committed_ignores_allow_build_products_through_audit_stage_and_cleanup(self):
        def worker(request):
            wt = Path(request.cwd)
            self.commit_content(request, ".gitignore", b"node_modules/\npackages/*/dist/\n")
            for name in ("node_modules/pkg/.gitignore", "packages/demo/dist/out.js"):
                path = wt / name
                path.parent.mkdir(parents=True)
                path.write_text("*\n")
            self.assertTrue(_git.clean(wt, worker=True))
            self.assertEqual(command(wt, "status", "--porcelain").stdout, "")
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "build")
        wt = Path(run["slices"]["build"]["wt_real"])
        exclude = wt / ".task-tmp/step-repo.git/info/exclude"
        self.assertEqual(exclude.read_bytes(), b"/.task-tmp/\n")
        self.assertEqual(command(wt, "status", "--porcelain").stdout, "")
        shutil.rmtree(exclude.parent)
        engine.update_spec(self.repo, "batch", "build", patch={
            "scope": {"allowed": [".gitignore", "src/**"], "protected": ["src/protected.txt"]},
        })
        result = engine.run_slice(self.repo, "batch", "build")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["clean"])
        self.assertNotIn("dirty_paths", result)
        self.assertEqual(exclude.read_bytes(), b"/.task-tmp/\n")
        staged = engine.stage_slice(self.repo, "batch", "build", cleanup=True)
        self.assertNotIn("warnings", staged)
        self.assertFalse(wt.exists())

    def test_dirty_diagnostics_include_untrusted_ignores_and_modified_rules(self):
        def worker(request):
            wt = Path(request.cwd)
            self.commit(request)
            nested = wt / "src/concealed"
            nested.mkdir()
            (nested / ".gitignore").write_text("*\n")
            (nested / "payload").touch()
            (wt / ".gitignore").write_text("*.tmp\nroot-cache/\n")
            (wt / "root-cache").mkdir()
            (wt / "root-cache/build.tmp").touch()
            with (wt / ".task-tmp/step-repo.git/info/exclude").open("a") as exclude:
                exclude.write("private.log\n")
            (wt / "private.log").touch()
            return complete()

        (self.repo / ".gitignore").write_text("*.tmp\n")
        command(self.repo, "add", ".gitignore")
        command(self.repo, "commit", "-qm", "Ignore temporary files")
        engine = WorktreeOccEngine(worker)
        self.init(engine, "dirty")
        result = engine.run_slice(self.repo, "batch", "dirty")
        self.assertEqual(result["reason"], "CLONE_DIRTY")
        self.assertFalse(result["clean"])
        self.assertEqual(result["dirty_paths"],
                         [".gitignore", "private.log", "root-cache/", "src/concealed/.gitignore",
                          "src/concealed/payload"])
        self.assertNotIn("dirty_paths_total", result)

    def test_self_ignoring_untracked_rule_is_dirty_with_no_other_changes(self):
        def worker(request):
            self.commit(request)
            nested = Path(request.cwd) / "src/concealed"
            nested.mkdir()
            (nested / ".gitignore").write_text("*\n")
            (nested / "payload").touch()
            self.assertEqual(command(request.cwd, "status", "--porcelain").stdout, "")
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "hidden")
        result = engine.run_slice(self.repo, "batch", "hidden")
        self.assertEqual(result["reason"], "CLONE_DIRTY")
        self.assertEqual(result["dirty_paths"], ["src/concealed/.gitignore", "src/concealed/payload"])

    def test_dirty_paths_fold_large_directories_and_limit_auto_heal_findings(self):
        limit = _git.DIRTY_PATHS_LIMIT
        loose = [f"loose-{index:02}.tmp" for index in range(limit + 2)]
        expected = ["build/", *loose[:limit - 1]]

        def worker(request):
            payload = parsed_prompt(request)
            wt = Path(request.cwd)
            build = wt / "build"
            if payload["round_id"] == "r1":
                self.commit(request)
                build.mkdir()
                for index in range(500):
                    (build / str(index)).touch()
                for name in loose:
                    (wt / name).touch()
            else:
                findings = json.loads(payload["findings"])
                self.assertEqual(findings["dirty_paths"], expected)
                self.assertEqual(findings["dirty_paths_total"], len(loose) + 1)
                shutil.rmtree(build)
                for name in loose:
                    (wt / name).unlink()
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "heal-paths")
        result = engine.run_slice(self.repo, "batch", "heal-paths", max_attempts=2)
        self.assertTrue(result["auto_healed"], result)
        first = engine.status(self.repo, "batch")["run"]["slices"]["heal-paths"]["rounds"][0]
        self.assertEqual(first["dirty_paths"], expected)
        self.assertEqual(first["dirty_paths_total"], len(loose) + 1)

    def test_dirty_paths_fold_ignored_descendants_but_keep_tracked_changes(self):
        build = self.repo / "build"
        build.mkdir()
        (build / "tracked.txt").touch()
        command(self.repo, "add", "build/tracked.txt")
        command(self.repo, "commit", "-qm", "Track a build file")
        command(self.repo, "rm", "--cached", "build/tracked.txt")
        (build / ".gitignore").write_text("*.tmp\ncache/\n")
        (build / "hidden.tmp").touch()
        (build / "cache").mkdir()
        (build / "cache/output").touch()
        (self.repo / "builder").touch()

        expected = ["build/", "build/tracked.txt", "builder"]
        self.assertEqual(_git.dirty_paths(self.repo, worker=True, limit=2), (expected[:2], len(expected)))
        self.assertEqual(_git.dirty_paths(self.repo, worker=True), (expected, len(expected)))

    def test_blocked_reverify_uses_latest_worker_contract_across_rounds(self):
        calls = []

        def worker(request):
            payload = parsed_prompt(request)
            self.assertNotIn("gate", payload)
            calls.append(payload["round_id"])
            self.commit(request, destination=f"src/{calls[-1]}.txt")
            return TurnResult(True, 0, worker_state="blocked", summary="Verification is unavailable")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "blocked", command_line="exit 1")
        # Model a stored slice from when the branch gate was inherited.
        _, state = _git.repository(self.repo)
        run["slices"]["blocked"]["spec"]["gate"] = "test -f base.txt"
        state.save_run(run)

        def update(**patch):
            engine.update_spec(self.repo, "batch", "blocked", patch=patch)

        def denied(last, reason, *, round_number):
            with self.assertRaises(BbxError) as caught:
                engine.reverify_slice(self.repo, "batch", "blocked", expect_round=round_number)
            failure = caught.exception
            self.assertEqual(failure.code, "NO_COMPLETED_CANDIDATE")
            for detail in ("blocked", last["head_sha"], last["round_id"], "worker_state=blocked", reason, "bbx run"):
                self.assertIn(detail, failure.message)

        r1 = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(r1["fence_ok"], r1)
        self.assertEqual(r1["spec"]["gate"], "test -f base.txt")
        denied(r1, "verify_cmd is unchanged", round_number=1)
        update(verify_cmd="exit 2", intent="Different intent")
        denied(r1, "intent, acceptance criteria, or scope differs", round_number=1)
        update(intent="Write a file", acceptance=["Different acceptance"])
        denied(r1, "intent, acceptance criteria, or scope differs", round_number=1)
        update(acceptance=[])
        r2 = engine.run_slice(self.repo, "batch", "blocked", expect_round=1)
        denied(r2, "verify_cmd is unchanged", round_number=2)
        update(verify_cmd="exit 3")
        r3 = engine.run_slice(self.repo, "batch", "blocked", expect_round=2)
        update(verify_cmd="exit 8", scope={"allowed": ["**"], "protected": ["src/protected.txt"]})
        denied(r3, "intent, acceptance criteria, or scope differs", round_number=3)
        update(scope=r3["spec"]["scope"])
        synthetic = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=3)
        self.assertEqual(synthetic["reason"], "VERIFY_NONZERO_EXIT")
        self.assertEqual(synthetic["turn"]["worker_state"], "completed")
        update(verify_cmd="exit 3")
        denied(r3, "verify_cmd is unchanged", round_number=4)
        update(verify_cmd="test -f src/r3.txt")
        verified = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=4, auto_stage=True)
        self.assertEqual(verified["staged_oid"], r3["head_sha"])
        self.assertEqual(calls, ["r1", "r2", "r3"])
        self.assertTrue(engine.land_batch(self.repo, "batch")["advanced"])

    def test_blocked_reverify_rejects_latest_unsuccessful_turn_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
                return TurnResult(True, 0, worker_state="blocked")
            return TurnResult(False, 75, worker_state="blocked", can_retry_salvage=True)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "blocked")
        first = engine.run_slice(self.repo, "batch", "blocked")
        second = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(second["fence_ok"], second)
        self.assertEqual(second["pinned_oid"], first["pinned_oid"])
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "test -f src/blocked.txt"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertIn("r2", caught.exception.message)
        self.assertIn("no successful blocked receipt", caught.exception.message)

    def test_latest_blocked_round_overrides_completed_receipt_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
                return complete()
            return TurnResult(True, 0, worker_state="blocked")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "blocked")
        first = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(first["ok"], first)
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "exit 1"})
        blocked = engine.run_slice(self.repo, "batch", "blocked", expect_round=1)
        self.assertTrue(blocked["fence_ok"], blocked)
        self.assertEqual(blocked["pinned_oid"], first["pinned_oid"])

        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked", expect_round=2)
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertIn("latest worker round r2, worker_state=blocked", caught.exception.message)
        self.assertIn("verify_cmd is unchanged", caught.exception.message)

        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "test -f src/blocked.txt"})
        verified = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=2)
        self.assertTrue(verified["ok"], verified)
        self.assertEqual(verified["pinned_oid"], first["pinned_oid"])

    def test_recast_archives_broken_store_and_resumes_rebuilding_from_base(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker, git_fence=check_git_fence)
        run = self.init(engine, "damaged", "ledger")
        slice_dir = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        shutil.rmtree(slice_dir / ".task-tmp/step-repo.git")
        (slice_dir / "unsaved").write_text("keep this")
        rename = Path.rename

        def interrupt(source, target):
            if target == slice_dir:
                raise KeyboardInterrupt
            return rename(source, target)

        with patch.object(Path, "rename", interrupt), self.assertRaises(KeyboardInterrupt):
            engine.recast_slice(self.repo, "batch", "damaged")
        pending = engine.status(self.repo, "batch")["run"]["slices"]["damaged"]["pending_recast"]
        archive = Path(pending["archive"])
        self.assertEqual((archive / "unsaved").read_text(), "keep this")
        self.assertFalse((archive / ".task-tmp/step-repo.git").exists())
        self.assertFalse(slice_dir.exists())
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(recovered["archive"], str(archive))
        self.assertEqual(recovered["previous_head_source"], "imported_ref")
        self.assertEqual(recovered["previous_head_sha"], completed["head_sha"])
        self.assertEqual(recovered["damaged_reason"], "WORKER_GIT_DENY")
        self.assertEqual(_git.head(slice_dir), self.base)
        self.assertTrue(_git.clean(slice_dir, worker=True))
        self.assertTrue(engine.run_slice(self.repo, "batch", "damaged")["ok"])

        ledger_dir = Path(run["slices"]["ledger"]["wt_real"])
        shutil.rmtree(ledger_dir / ".task-tmp/step-repo.git")
        recovered = engine.recast_slice(self.repo, "batch", "ledger")
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(_git.head(ledger_dir), self.base)

    def test_damaged_recast_uses_ledger_head_after_rebuild(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "damaged")
        wt = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        imported = _git.imported_ref("batch", "damaged")
        self.assertEqual(_git.ref_oid(self.repo, imported), completed["head_sha"])

        rebuilt = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(rebuilt["head_sha"], self.base)
        shutil.rmtree(wt / ".task-tmp/step-repo.git")
        with patch.object(Path, "rename", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.recast_slice(self.repo, "batch", "damaged")
        _, state = _git.repository(self.repo)
        ledger = state.run("batch")
        pending = ledger["slices"]["damaged"]["pending_recast"]
        self.assertEqual(pending["previous_head_sha"], self.base)
        self.assertEqual(pending["previous_head_source"], "ledger")

        # Resume a pending record written by a recast that used the stale ref.
        pending.update(previous_head_sha=completed["head_sha"], previous_head_source="imported_ref")
        state.save_run(ledger)
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(recovered["damaged_reason"], "WORKER_GIT_DENY")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertEqual(_git.head(wt), self.base)

    def test_recast_rejects_a_worktree_path_mismatched_in_the_ledger(self):
        engine = WorktreeOccEngine(lambda _: complete())
        self.init(engine, "alpha", "beta")
        _, state = _git.repository(self.repo)
        run = state.run("batch")
        other = run["slices"]["beta"]["wt_real"]
        run["slices"]["alpha"]["wt_real"] = other
        state.save_run(run)
        with self.assertRaises(BbxError) as caught:
            engine.recast_slice(self.repo, "batch", "alpha")
        self.assertEqual(caught.exception.code, "WORKER_PATH_DENY")
        self.assertTrue(Path(other).is_dir())
        self.assertIsNone(state.run("batch")["slices"]["alpha"]["pending_recast"])

    def test_work_retry_reuses_staged_slices(self):
        calls = []
        retry = False

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            calls.append(sid)
            if sid == "later" and not retry:
                return TurnResult(False, 75, reason="TURN_INTERRUPTED")
            self.commit(request)
            return TurnResult(True, 0, worker_state="completed", assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        slices = [{"slice_id": sid, "intent": "Write a file", "scope": {"allowed": ["src/**"]}}
                  for sid in ("ready", "later")]
        options = dict(branch="delivery", goal="Retry", slices=slices, default_verify_cmd="test -f base.txt")
        first = engine.work(self.repo, **options)
        self.assertFalse(first["ok"], first)
        self.assertEqual(first["failed_slices"], ["later"])
        self.assertEqual(first["results"][1]["reason"], "TURN_INTERRUPTED")
        self.assertEqual(_git.head(Path(first["child_wt"])), self.base)
        first_oid = first["results"][0]["staged_oid"]
        retry = True
        result = engine.work(self.repo, run_id=first["run_id"], **options)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["child_wt"], first["child_wt"])
        self.assertEqual(sorted(calls), ["later", "later", "ready"])
        self.assertTrue(result["results"][0]["reused_staged"])
        self.assertEqual(result["results"][0]["staged_oid"], first_oid)
        self.assertEqual(result["assumptions"], ["ready", "later"])
        self.assertEqual(result["coordinator_wakeups"], 1)

    def test_work_reports_dirty_child_and_retries_landing_without_dispatch(self):
        calls = []

        def worker(request):
            calls.append(self.commit(request))
            return complete()

        engine = WorktreeOccEngine(worker)
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        dirty = child / "untracked.txt"
        dirty.write_text("local change\n", encoding="utf-8")
        options = dict(branch="delivery", goal="Land", run_id="dirty", default_verify_cmd="test -f base.txt",
                       slices=[{"slice_id": "ready", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}])
        failed = engine.work(self.repo, **options)
        self.assertFalse(failed["ok"], failed)
        self.assertEqual((failed["phase"], failed["code"], failed["reason"]),
                         ("land", "DIRTY_WORKTREE", "DIRTY_WORKTREE"))
        self.assertEqual((failed["run_id"], failed["child_wt"], failed["error"]), ("dirty", str(child), str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        self.assertEqual(_git.head(child), self.base)
        dirty.unlink()
        result = engine.work(self.repo, **options)
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, [result["landed_oid"]])
        self.assertEqual(result["coordinator_wakeups"], 0)

    def test_reverify_auto_stage_checks_expect_round_before_resuming_pending_stage(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "resume")
        worker_wt = Path(run["slices"]["resume"]["wt_real"])
        first = engine.run_slice(self.repo, "batch", "resume")
        self.assertTrue(first["ok"], first)
        oid = first["pinned_oid"]
        staged_ref = self.interrupt_reverify_stage(engine, "resume")
        pending = engine.status(self.repo, "batch", "resume")["run"]["slices"]["resume"]
        self.assertEqual(pending["pending_stage"], oid)
        self.assertIsNone(pending["staged_oid"])
        self.assertEqual(pending["rounds"][-1]["round_id"], "r2")
        self.assertEqual(_git.ref_oid(self.repo, staged_ref), oid)
        for expected in (99, 1):
            with self.subTest(expected=expected):
                with self.assertRaises(BbxError) as err:
                    engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=expected)
                self.assertEqual((err.exception.phase, err.exception.code), ("round", "ROUND_CONFLICT"))
                self.assertEqual(engine.status(self.repo, "batch", "resume")["run"]["slices"]["resume"], pending)
                self.assertEqual(_git.ref_oid(self.repo, staged_ref), oid)
                self.assertEqual(_git.head(worker_wt), oid)
        with self.verifier() as verify:
            result = engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=2)
            verify.assert_not_called()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["staged"])
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["staged_ref"], result["round_id"]), (oid, staged_ref, "r2"))
        recovered = engine.status(self.repo, "batch", "resume")["run"]["slices"]["resume"]
        self.assertIsNone(recovered["pending_stage"])
        self.assertEqual(recovered["staged_oid"], oid)
        self.assertEqual(len(recovered["rounds"]), 2)
        self.assertEqual(_git.head(worker_wt), oid)

    def test_reverify_auto_stage_preserves_clone_for_conflict_rebase(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "second")
        worker_wt = Path(run["slices"]["second"]["wt_real"])
        self.assertTrue(engine.run_slice(self.repo, "batch", "first", auto_stage=True)["staged"])
        self.assertTrue(engine.run_slice(self.repo, "batch", "second")["ok"])
        self.interrupt_reverify_stage(engine, "second")
        resumed = engine.reverify_slice(self.repo, "batch", "second", auto_stage=True)
        self.assertTrue(resumed["resumed_pending_stage"])
        self.assertEqual(_git.head(worker_wt), resumed["staged_oid"])

        handoff = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(handoff["advanced"], handoff)
        self.assertTrue(handoff["partial"], handoff)
        self.assertEqual(handoff["conflicted_slices"], ["second"])
        rebased = engine.run_slice(self.repo, "batch", "second", rebase_target=True, auto_stage=True)
        self.assertTrue(rebased["staged"], rebased)
        self.assertEqual(rebased["base_sha"], handoff["landed_oid"])
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertFalse(landed["partial"], landed)
        self.assertEqual((Path(run["child_wt"]) / "src/shared.txt").read_text(), "second\n")

    def test_rebase_target_recovers_with_loose_and_packed_objects_in_same_session(self):
        for mode, file_count in (("loose", 1), ("pack", 120)):
            with self.subTest(mode=mode):
                calls = []

                def worker(request):
                    calls.append(request)
                    payload = parsed_prompt(request)
                    path = "src/original.txt" if payload["round_id"] == "r1" else "src/final.txt"
                    self.commit(request, destination=path)
                    return TurnResult(True, 0, session_id="kept-session", worker_state="completed")

                engine = WorktreeOccEngine(worker, git_fence=check_git_fence)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{mode}", goal="Recover target rebase", run_id=mode,
                    slices=[{"slice_id": "one", "intent": "Change the slice", "verify_cmd": "test -f base.txt",
                             "scope": {"allowed": ["src/**"]}}],
                )["run"]
                first = engine.run_slice(self.repo, mode, "one", auto_stage=True)
                self.assertTrue(first["staged"], first)
                wt = Path(run["slices"]["one"]["wt_real"])
                store = wt / ".task-tmp/step-repo.git"
                patch_file = wt / ".task-tmp/prior-slice.patch"
                child = Path(run["child_wt"])
                for index in range(file_count):
                    (child / f"target-{index}").write_text(f"Target content {index}\n")
                command(child, "add", ".")
                command(child, "commit", "-m", "Advance the target")
                target = _git.head(child)
                before_packs = set((store / "objects/pack").glob("*.pack"))
                (wt / "untracked").touch()
                git = _git.git

                def interrupted(repo, *args, **kwargs):
                    if repo == wt and args[:3] == ("checkout", "-f", "-B"):
                        if mode == "loose":
                            git(repo, *args, **kwargs)
                        raise KeyboardInterrupt
                    return git(repo, *args, **kwargs)

                with patch.object(_git, "git", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                    engine.run_slice(self.repo, mode, "one", rebase_target=True)
                pending = engine.status(self.repo, mode)["run"]["slices"]["one"]["pending_rebase"]
                self.assertEqual(pending["session_id"], "kept-session")
                self.assertTrue(pending["patch_exported"])
                self.assertIn(b"src/original.txt", patch_file.read_bytes())
                patch_stat = patch_file.stat()
                self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
                self.assertFalse((wt / "untracked").exists())
                check_git_fence(store)
                if mode == "pack":
                    self.assertTrue(set((store / "objects/pack").glob("*.pack")) - before_packs)
                    self.assertEqual(_git.head(wt), first["staged_oid"])
                    expected_head = target
                else:
                    self.assertTrue((store / "objects" / target[:2] / target[2:]).is_file())
                    expected_head = self.commit_content(
                        calls[0], "src/post-rebase.txt", b"Preserve work created after the reset\n",
                    )
                recovered = engine.run_slice(self.repo, mode, "one", rebase_target=True, auto_stage=True)
                self.assertTrue(recovered["staged"], recovered)
                self.assertEqual(calls[0].cwd, calls[1].cwd)
                self.assertEqual(calls[1].session_id, "kept-session")
                self.assertEqual(parsed_prompt(calls[1])["base_sha"], target)
                self.assertEqual(parsed_prompt(calls[1])["expected_head_sha"], expected_head)
                self.assertIn(".task-tmp/prior-slice.patch", parsed_prompt(calls[1])["note"])
                self.assertEqual(patch_file.stat().st_mtime_ns, patch_stat.st_mtime_ns)
                item = engine.status(self.repo, mode)["run"]["slices"]["one"]
                self.assertIsNone(item["pending_rebase"])
                self.assertEqual([row["base_sha"] for row in item["rounds"]], [self.base, target])
                self.assertEqual(len(recovered["full_commits"]), 2 if mode == "loose" else 1)
                landed = engine.land_batch(self.repo, mode)
                self.assertEqual(_git.head(child), landed["landed_oid"])
                self.assertTrue((child / "src/final.txt").is_file())


if __name__ == "__main__":
    unittest.main()
