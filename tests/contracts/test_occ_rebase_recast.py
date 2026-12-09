"""Worktree OCC contracts for rebuilding slices, resuming stage, and rebasing onto delivery."""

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


class OccRebaseRecastExam(OccTestBase):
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

    def test_reverify_and_recast_keep_committed_progress(self):
        turns = []

        def worker(request):
            self.commit(request)
            turns.append(_git.head(request.cwd))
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
                    self.commit_content(
                        calls[0], "src/post-rebase.txt", b"Preserve work created after the reset\n",
                    )
                    expected_head = _git.head(wt)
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
