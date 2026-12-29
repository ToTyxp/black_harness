"""Resume an interrupted stage and preserve the candidate for rebase."""

from contextlib import contextmanager
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _landing, _stage, _state
from contracts.ports.worktree_contract import BranchContract, STATUS_RUNS_LIMIT
from tests.contracts._occ_test_base import OccTestBase, complete, interrupt_at_staged_ref, interrupt_reverify_stage
from vocab import BbxError, RUN_LOCKS_SUBDIR


class OccStageRecoveryExam(OccTestBase):
    def test_interrupted_import_retires_under_its_frozen_scope_after_spec_change(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        args = self.repo, "batch", "one"
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(*args)
        before = self.repo_state.run("batch")["slices"]["one"]
        engine.update_spec(*args, patch={"scope": {"allowed": ["src/other"]}})
        reset = engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_imported_oid"], before["rounds"][0]["pinned_oid"])
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertEqual(after["spec"]["scope"]["allowed"], ["src/other"])
        self.assertEqual(after["rounds"][0]["spec"], before["spec"])

    def test_interruption_before_import_does_not_claim_a_previous_recast_ref(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        args = self.repo, "batch", "one"
        first = engine.run_slice(*args)
        engine.recast_slice(*args)
        with patch.object(_git, "publish_ref", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(*args)
        reset = engine.recast_slice(*args)
        self.assertNotIn("abandoned_imported_oid", reset)
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), first["pinned_oid"])

    def test_reverified_stage_requires_an_intact_export_for_withdrawal(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={
            "edits": [dict(op="create", path="src/one", new="first")]})
        engine.run_slice(self.repo, "batch", "one")
        staged = engine.reverify_slice(self.repo, "batch", "one", auto_stage=True)
        state = self.repo_state
        run = state.run("batch")
        worker, verified = run["slices"]["one"]["rounds"]
        for row, changes, code in (
                (verified, dict(candidate_round_id="missing"), "GIT_FENCE_DENY"),
                (worker, dict(candidate_delta={}), "GIT_FENCE_DENY"),
                (worker, dict(base_sha=staged["staged_oid"]), "GIT_FENCE_DENY"),
                (worker, dict(pinned_oid=self.base), "GIT_FENCE_DENY")):
            with self.subTest(changes=changes), patch.dict(row, changes):
                state.save_run(run)
                with self.assertRaises(BbxError) as denied:
                    engine.recast_slice(self.repo, "batch", "one")
                self.assertEqual(denied.exception.code, code)
                self.assertEqual(state.run("batch"), run)
                self.assertEqual(_git.ref_oid(self.repo, staged["staged_ref"]), staged["staged_oid"])
        with patch.dict(verified):
            del verified["dynamic_read_pins"], verified["runner_authority"]
            state.save_run(run)
            with self.assertRaises(BbxError) as mismatch:
                engine.recast_slice(self.repo, "batch", "one")
            self.assertEqual(mismatch.exception.code, "STAGED_CHAIN_MISMATCH")
        state.save_run(run)
        reset = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, staged["staged_ref"]))

    def test_published_batch_survives_new_protection_without_replay(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "one")
        staged = self.run_and_stage(engine, "one")
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch")
        engine.branch_configure(self.repo, "delivery", BranchContract(protect=("src/one.txt",)))
        with patch.object(_git, "advance", side_effect=AssertionError("second publication")):
            receipt = engine.land_batch(self.repo, "batch")
        self.assertEqual(receipt["landed_oid"], staged["staged_oid"])
        self.assertEqual(_git.head(run["child_wt"]), staged["staged_oid"])
        self.assertFalse(engine.open_leases(self.repo, "delivery"))
        engine.settle_context_leases(self.unexpected_worker)

    def test_new_protection_after_interrupted_checkout_releases_only_unpublished_landing(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "one")
        child = Path(run["child_wt"])
        staged = self.run_and_stage(engine, "one")
        with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch")
        engine.branch_configure(self.repo, "delivery", BranchContract(protect=("src/one.txt",)))
        path = child / "src/one.txt"
        path.write_text("local edit")
        with self.assertRaises(BbxError) as dirty:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(dirty.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(path.read_text(), "local edit")
        self.assertTrue(self.repo_state.run("batch")["publication_leases"])
        path.write_text("one\n")
        with self.assertRaises(BbxError) as rejected:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(rejected.exception.code, "GIT_FENCE_DENY")
        self.assertFalse(path.exists())
        self.assertEqual(_git.head(child), self.base)
        self.assertIsNone(self.repo_state.run("batch")["pending_f3_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))
        self.assertFalse(engine.open_leases(self.repo, "delivery"))
        self.assertEqual(_git.ref_oid(self.repo, staged["staged_ref"]), staged["staged_oid"])
        engine.settle_context_leases(self.unexpected_worker)
        engine.recast_slice(self.repo, "batch", "one")
        engine.settle_context_leases(self.unexpected_worker)

    def test_recast_rejects_foreign_stage_and_resumes_after_ref_removal(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "old")
        first = self.run_and_stage(engine, "old")
        ref = first["staged_ref"]
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["old"]
        _git.publish_ref(self.repo, ref, self.base)
        with self.assertRaises(BbxError) as mismatch:
            engine.recast_slice(self.repo, "batch", "old")
        self.assertEqual(mismatch.exception.code, "STAGE_SHA_MISMATCH")
        self.assertEqual(_git.ref_oid(self.repo, ref), self.base)
        self.assertEqual(state.run("batch"), run)
        _git.publish_ref(self.repo, ref, first["staged_oid"])
        retire = _stage.retire

        def interrupt(*args):
            retire(*args)
            raise KeyboardInterrupt

        with patch.object(_stage, "retire", interrupt), self.assertRaises(KeyboardInterrupt):
            engine.recast_slice(self.repo, "batch", "old", reason="rebuild")
        self.assertIsNone(_git.ref_oid(self.repo, ref))
        with self.assertRaises(BbxError):
            engine.land_batch(self.repo, "batch")
        result = engine.recast_slice(self.repo, "batch", "old")
        self.assertEqual(result["reason"], "rebuild")
        self.assertEqual(result["old_staged_oid"], first["staged_oid"])
        self.assertEqual(state.run("batch")["slices"]["old"]["rounds"], item["rounds"])
        self.run_and_stage(engine, "old")
        engine.land_batch(self.repo, "batch")

    def test_recast_requires_settling_an_interrupted_legacy_landing(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "old")
        child = Path(run["child_wt"])
        self.run_and_stage(engine, "old")
        with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch")
        state = self.repo_state
        pending = state.run("batch")
        pending["pending_landing"] = pending.pop("pending_f3_landing")
        attempt, = pending["slices"]["old"]["rounds"]
        del attempt["dynamic_read_pins"], attempt["candidate_delta"]
        state.save_run(pending)
        with self.assertRaises(BbxError) as closed:
            engine.recast_slice(self.repo, "batch", "old")
        self.assertEqual(closed.exception.code, "RUN_CLOSED")
        self.assertEqual(state.run("batch"), pending)
        with self.assertRaises(BbxError) as error:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(error.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        self.assertIsNone(state.run("batch")["pending_landing"])
        self.assertFalse((child / "src/old.txt").exists())
        # Stripping frozen evidence cannot make a marked export a legacy commit.
        with self.assertRaises(BbxError) as damaged:
            engine.recast_slice(self.repo, "batch", "old")
        self.assertEqual(damaged.exception.code, "GIT_FENCE_DENY")

    def test_ambiguous_landing_journals_cannot_release_or_publish_a_reservation(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "one")
        child = Path(run["child_wt"])
        staged = self.run_and_stage(engine, "one")
        with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch")
        state = self.repo_state
        pending = state.run("batch")
        state.save_run(dict(pending, pending_landing=pending["pending_f3_landing"]))
        for operation in (engine.land_batch, engine.status):
            with self.assertRaises(BbxError) as denied:
                operation(self.repo, "batch")
            self.assertEqual(denied.exception.code, "BAD_STATE_RECORD")
        self.assertEqual(_git.head(child), self.base)
        self.assertEqual(_git.ref_oid(self.repo, _landing.prepared_ref(run)), staged["staged_oid"])
        state.save_run(pending)
        self.assertTrue(engine.open_leases(self.repo, "delivery"))
        self.assertEqual(engine.land_batch(self.repo, "batch")["landed_oid"], staged["staged_oid"])

    def test_reverify_finishes_pending_stage_without_dispatch_or_verification(self):
        dispatch = Mock(side_effect=self.edit_worker)
        engine = WorktreeOccEngine(dispatch)
        run = self.init(engine, "resume")
        staged_ref = _git.staged_ref("batch", "resume")
        with interrupt_at_staged_ref(staged_ref), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "resume", auto_stage=True)
        pending = engine.status(self.repo, "batch")["run"]["slices"]["resume"]
        oid = pending["pending_stage"]
        self.assertIsNotNone(oid)
        self.assertIsNone(pending["staged_oid"])
        engine.settle_context_leases(self.unexpected_worker)

        dispatch.assert_called_once()
        dispatch.reset_mock()
        with self.verifier() as verify:
            result = engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=1)
            verify.assert_not_called()
        dispatch.assert_not_called()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual(result["staged_oid"], oid)
        engine.land_batch(self.repo, "batch")
        recovered = engine.status(self.repo, "batch")["run"]["slices"]["resume"]
        self.assertIsNone(recovered["pending_stage"])
        self.assertEqual(recovered["rounds"], pending["rounds"])
        self.assertEqual((Path(run["child_wt"]) / "src/resume.txt").read_text(), "resume\n")

    def test_reverify_auto_stage_checks_expect_round_before_resuming_pending_stage(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "resume")
        state = self.repo_state
        worker_wt = Path(run["slices"]["resume"]["wt_real"])
        first = engine.run_slice(self.repo, "batch", "resume")
        self.assertTrue(first["ok"], first)
        oid = first["pinned_oid"]
        staged_ref = interrupt_reverify_stage(self, engine, "resume")
        pending = state.run("batch")["slices"]["resume"]
        self.assertEqual(pending["pending_stage"], oid)
        self.assertIsNone(pending["staged_oid"])
        self.assertEqual(pending["rounds"][-1]["round_id"], "r2")
        self.assertEqual(_git.ref_oid(self.repo, staged_ref), oid)
        for expected in (99, 1):
            with self.subTest(expected=expected):
                with self.assertRaises(BbxError) as err:
                    engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=expected)
                self.assertEqual((err.exception.phase, err.exception.code), ("round", "ROUND_CONFLICT"))
                self.assertEqual(state.run("batch")["slices"]["resume"], pending)
                self.assertEqual(_git.ref_oid(self.repo, staged_ref), oid)
                self.assertFalse(worker_wt.exists())
        with self.verifier() as verify:
            result = engine.reverify_slice(self.repo, "batch", "resume", auto_stage=True, expect_round=2)
            verify.assert_not_called()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["staged"])
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["staged_ref"], result["round_id"]), (oid, staged_ref, "r2"))
        recovered = state.run("batch")["slices"]["resume"]
        self.assertIsNone(recovered["pending_stage"])
        self.assertEqual(recovered["staged_oid"], oid)
        self.assertEqual(len(recovered["rounds"]), 2)
        self.assertFalse(worker_wt.exists())

    def test_reverify_auto_stage_preserves_candidate_for_conflict_rebase(self):
        def worker(request):
            return complete(request, "src/shared.txt")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "second")
        worker_wt = Path(run["slices"]["second"]["wt_real"])
        self.run_and_stage(engine, "first")
        self.assertTrue(engine.run_slice(self.repo, "batch", "second")["ok"])
        interrupt_reverify_stage(self, engine, "second")
        resumed = engine.reverify_slice(self.repo, "batch", "second", auto_stage=True)
        self.assertTrue(resumed["resumed_pending_stage"])
        self.assertFalse(worker_wt.exists())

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


class OccArchiveReadExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(self.engine, "one", "two")
        self.state = self.repo_state
        self.record = self.state.run("batch")
        self.hot = self.state.record_path(RUN_LOCKS_SUBDIR, "batch")
        self.cold = self.state.archive(RUN_LOCKS_SUBDIR, create=True) / self.hot.name

    @contextmanager
    def _archive_on_open(self):
        read = _state.read_json_with_mtime
        opened = []

        def move_then_read(path):
            if path == self.hot:
                path.replace(self.cold)
            if path in (self.hot, self.cold):
                opened.append(path)
            return read(path)

        with patch.object(_state, "read_json_with_mtime", move_then_read):
            yield
        self.assertEqual(opened, [self.hot, self.cold])
        self.assertFalse(self.hot.exists())
        self.assertTrue(self.cold.is_file())

    def test_run_status_follows_archive_without_reheating(self):
        with self._archive_on_open():
            self.assertEqual(self.engine.status(self.repo, "batch")["run"], self.record)

    def test_slice_status_follows_archive_without_changing_stored_slices(self):
        with self._archive_on_open():
            run = self.engine.status(self.repo, "batch", "one")["run"]
        self.assertEqual(run["slices"], {"one": self.record["slices"]["one"]})
        self.assertEqual(self.state.run("batch"), self.record)
        self.assertFalse(self.hot.exists())

    def test_run_iteration_preserves_mtime_across_archive(self):
        mtime = self.hot.stat().st_mtime_ns
        with self._archive_on_open():
            self.assertEqual(list(self.state.iter_runs_with_mtime()), [(mtime, self.record)])

    def test_repository_status_counts_archived_run_at_preview_boundary(self):
        oldest = dict(self.record, merged_verified_sha=self.base)
        self.state.save_run(oldest)
        os.utime(self.hot, (1, 1))
        newer = [f"new{index:02d}" for index in range(STATUS_RUNS_LIMIT)]
        for run_id in newer[:-1]:
            self.state.save_run(dict(oldest, run_id=run_id))
        before = self.engine.status(self.repo)
        self.assertEqual(before["total_runs"], STATUS_RUNS_LIMIT)
        self.assertCountEqual([row["run_id"] for row in before["runs"]], ["batch", *newer[:-1]])

        self.state.save_run(dict(oldest, run_id=newer[-1]))
        with self._archive_on_open():
            after = self.engine.status(self.repo)
        self.assertEqual(after["total_runs"], STATUS_RUNS_LIMIT + 1)
        self.assertCountEqual([row["run_id"] for row in after["runs"]], newer)
        self.assertEqual(self.engine.status(self.repo, "batch")["run"], oldest)
        self.assertFalse(self.hot.exists())

    def test_hot_run_wins_even_when_archive_is_newer(self):
        _state.write_json(self.cold, dict(self.record, goal="obsolete"))
        os.utime(self.hot, (1, 1))
        self.assertEqual(self.engine.status(self.repo, "batch")["run"], self.record)
        summary = self.engine.status(self.repo)
        self.assertEqual(summary["total_runs"], 1)
        self.assertEqual([row["goal"] for row in summary["runs"]], [self.record["goal"]])

    def test_bad_hot_json_and_open_errors_cannot_expose_an_old_archive(self):
        self.hot.replace(self.cold)
        self.hot.write_bytes(b"{")
        with self.assertRaises(BbxError) as corrupt:
            self.state.run("batch", required=False)
        self.assertEqual(corrupt.exception.code, "BAD_STATE_RECORD")
        self.hot.unlink()
        self.hot.symlink_to(self.cold)
        with self.assertRaises(BbxError) as denied:
            self.engine.status(self.repo, "batch")
        self.assertEqual(denied.exception.code, "BAD_STATE_RECORD")

    def test_archive_lookup_validates_identity_and_landing_journals(self):
        for changes, code in ((dict(run_id="other"), "RUN_ID_CASE_CONFLICT"),
                              (dict(pending_landing={}, pending_f3_landing={}), "BAD_STATE_RECORD")):
            with self.subTest(code=code):
                _state.write_json(self.hot, dict(self.record, **changes))
                with self._archive_on_open(), self.assertRaises(BbxError) as error:
                    self.state.run("batch", required=False)
                self.assertEqual(error.exception.code, code)

    def test_missing_run_stays_missing_without_an_archive(self):
        self.hot.unlink()
        self.assertIsNone(self.state.run("batch", required=False))
        with self.assertRaises(BbxError) as missing:
            self.engine.status(self.repo, "batch")
        self.assertEqual(missing.exception.code, "RUN_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
