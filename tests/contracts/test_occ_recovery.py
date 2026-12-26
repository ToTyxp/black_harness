"""Worktree OCC contracts for dirty worktrees and retry."""

import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _jj_backend
from contracts.ports.runner_contract import StopConfirmation, TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccRecoveryExam(OccTestBase):
    def test_lost_round_ends_only_after_stop_confirmation(self):
        engine = WorktreeOccEngine(lambda request: TurnResult(False, 75, start_unknown=True))
        with (patch.object(_jj_backend, "require_version"),
              patch.object(_jj_backend, "_create_workspace", return_value={}),
              patch.object(_jj_backend, "inspect_worker_binding", return_value=(self.repo, self.root))):
            self.init(engine, "lost")
            engine.run_slice(self.repo, "batch", "lost")
        lease, = engine.open_leases(self.repo, "delivery")
        self.assertEqual(lease.state, "UNKNOWN")
        for confirmed in (False, True):
            attempt, = self.repo_state.run("batch")["slices"]["lost"]["rounds"]
            self.assertNotIn("owner_pid", attempt)
            self.assertNotIn("ended_at", attempt)
            result = engine.abort_lease(self.repo, branch="delivery", lease_id=lease.lease_id,
                                        confirm_stopped=lambda _: StopConfirmation(confirmed))
            self.assertEqual(result["state"], "ABORTED" if confirmed else "UNKNOWN")
        stopped, = self.repo_state.run("batch")["slices"]["lost"]["rounds"]
        self.assertGreaterEqual(stopped["ended_at"], attempt["started_at"])

    def test_committed_ignores_allow_build_products_through_audit_stage_and_cleanup(self):
        def worker(request):
            wt = Path(request.cwd)
            self.write_content(request, ".gitignore", b"node_modules/\npackages/*/dist/\n")
            for name in ("node_modules/pkg/.gitignore", "packages/demo/dist/out.js"):
                path = wt / name
                path.parent.mkdir(parents=True)
                path.write_text("*\n")
            return complete(request, ".gitignore")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "build")
        wt = Path(run["slices"]["build"]["wt_real"])
        engine.update_spec(self.repo, "batch", "build", patch={
            "scope": {"allowed": [".gitignore", "src/**"], "protected": ["src/protected.txt"]},
        })
        result = engine.run_slice(self.repo, "batch", "build", auto_stage=True)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["clean"])
        self.assertNotIn("dirty_paths", result)
        self.assertTrue(result["staged"], result)
        landed = engine.land_batch(self.repo, "batch")
        self.approve_delivery(engine)
        engine.merge_main(self.repo, "delivery", landed["landed_oid"])
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_clones"], [str(wt)])
        self.assertFalse(wt.exists())

    def test_export_ignores_untrusted_ignores_and_modified_rules(self):
        def worker(request):
            wt = Path(request.cwd)
            self.edit(request)
            nested = wt / "src/concealed"
            nested.mkdir()
            (nested / ".gitignore").write_text("*\n")
            (nested / "payload").touch()
            (wt / ".gitignore").write_text("*.tmp\nroot-cache/\n")
            (wt / "root-cache").mkdir()
            (wt / "root-cache/build.tmp").touch()
            (wt / "private.log").touch()
            return complete(request)

        (self.repo / ".gitignore").write_text("*.tmp\n")
        commit_paths(self.repo, "Ignore temporary files", ".gitignore")
        engine = WorktreeOccEngine(worker)
        self.init(engine, "dirty")
        result = engine.run_slice(self.repo, "batch", "dirty")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["touched_paths"], ["src/dirty.txt"])
        self.assertEqual(_git.line(self.repo, "show", result["pinned_oid"] + ":.gitignore"), "*.tmp")

    def test_gc_preserves_self_ignoring_untracked_rule(self):
        def worker(request):
            self.edit(request)
            nested = Path(request.cwd) / "src/concealed"
            nested.mkdir()
            (nested / ".gitignore").write_text("*\n")
            (nested / "payload").touch()
            return complete(request)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "hidden")
        result = self.run_and_stage(engine, "hidden")
        self.assertEqual(result["touched_paths"], ["src/hidden.txt"])
        landed = engine.land_batch(self.repo, "batch")
        self.approve_delivery(engine)
        engine.merge_main(self.repo, "delivery", landed["landed_oid"])
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_clones"], [])
        self.assertTrue((Path(run["slices"]["hidden"]["wt_real"]) / "src/concealed/payload").exists())

    def test_audit_folds_a_large_dirty_tree_without_hiding_tracked_changes(self):
        def worker(request):
            self.edit(request)
            src = Path(request.cwd) / "src"
            noisy = src / "noisy"
            noisy.mkdir()
            for index in range(500):
                (noisy / f"file-{index}").touch()
            (src / ".gitignore").write_text(".gitignore\n")
            (src / "protected.txt").write_text("dirty\n")
            return complete(request)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "dirty")
        result = engine.run_slice(self.repo, "batch", "dirty", auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["touched_paths"], ["src/dirty.txt"])
        self.assertEqual(_git.line(self.repo, "show", result["staged_oid"] + ":src/protected.txt"), "contract")

    def test_dirty_paths_fold_ignored_descendants_but_keep_tracked_changes(self):
        build = self.repo / "build"
        build.mkdir()
        (build / "tracked.txt").touch()
        commit_paths(self.repo, "Track a build file", "build/tracked.txt")
        command(self.repo, "rm", "--cached", "build/tracked.txt")
        (build / ".gitignore").write_text("*.tmp\ncache/\n")
        (build / "hidden.tmp").touch()
        (build / "cache").mkdir()
        (build / "cache/output").touch()
        (self.repo / "builder").touch()

        expected = ["build/", "build/tracked.txt", "builder"]
        self.assertEqual(_git.dirty_paths(self.repo, worker=True, limit=2), (expected[:2], len(expected)))
        self.assertEqual(_git.dirty_paths(self.repo, worker=True), (expected, len(expected)))

    def test_timeout_preserves_draft_and_reports_dirty_paths_for_continuation(self):
        def worker(request):
            wt = Path(request.cwd)
            prompt = parsed_prompt(request)
            if prompt["round_id"] == "r1":
                self.edit(request)
                (wt / "src/scratch.txt").touch()
                (wt / "src/timeout.txt").write_text("dirty after commit\n")
                return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                                  can_retry_salvage=True)
            self.assertEqual(request.session_id, "timeout-session")
            self.assertEqual(prompt["expected_head_sha"], first["head_sha"])
            (wt / "src/scratch.txt").unlink()
            self.edit(request)
            return complete(request)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "timeout")
        first = engine.run_slice(self.repo, "batch", "timeout", auto_stage=True)
        self.assertEqual(first["reason"], "turn_timeout")
        self.assertTrue(first["fence_ok"], first)
        self.assertFalse(first["staged"])
        self.assertEqual(first["dirty_paths"], ["src/scratch.txt", "src/timeout.txt"])
        self.assertEqual(first["head_sha"], self.base)
        self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref("batch", "timeout")))
        result = engine.run_slice(self.repo, "batch", "timeout", continue_turn=True, expect_round=1, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertNotEqual(result["staged_oid"], first["head_sha"])
        self.assertTrue(result["fence_ok"])

    def test_retry_checks_interrupted_round_audit_before_resuming(self):
        requests = []

        def worker(request):
            requests.append(request)
            if len(requests) == 1:
                self.edit(request)
            return complete(request, session_id="interrupted-session")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "timeout", run_id="allowed")
        with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.run_slice(self.repo, "allowed", "timeout")
        first, = engine.status(self.repo, "allowed")["run"]["slices"]["timeout"]["rounds"]
        self.assertEqual(first["state"], "started")
        self.assertEqual(first["turn"]["session_id"], "interrupted-session")
        head = first["pinned_oid"]
        self.assertNotEqual(head, _git.head(requests[0].cwd))

        result = engine.run_slice(self.repo, "allowed", "timeout", continue_turn=True, expect_round=1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "interrupted-session")
        prompt = parsed_prompt(requests[1])
        self.assertEqual(prompt["expected_head_sha"], head)
        self.assertEqual(json.loads(prompt["findings"]), {
            "worker_state": "completed", "summary": "",
            "round_id": "r1", "reason": "ROUND_INTERRUPTED", "head_sha": head,
        })

    def test_retry_blocks_on_recovery_error_until_recast(self):
        for run_id, session_id in (("bound", "interrupted-session"), ("unbound", None)):
            with self.subTest(run_id=run_id):
                requests = []

                def worker(request):
                    requests.append(request)
                    if len(requests) == 1:
                        self.edit(request)
                        return complete(request, session_id=session_id)
                    self.edit(request)
                    return complete(request)

                engine = WorktreeOccEngine(worker)
                self.init(engine, "timeout", run_id=run_id)
                with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        engine.run_slice(self.repo, run_id, "timeout")
                # Corrupt the round binding after export. Recovery must audit the immutable OID.
                state = self.repo_state
                ledger = state.run(run_id)
                ledger["slices"]["timeout"]["rounds"][0]["candidate_round_id"] = "r99"
                state.save_run(ledger)
                if session_id is None:
                    # A completed receipt can enter audit recovery through reverify without a session.
                    with self.assertRaises(BbxError) as caught:
                        engine.reverify_slice(self.repo, run_id, "timeout")
                    self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

                def assert_denied():
                    with self.assertRaises(BbxError) as denied:
                        engine.run_slice(self.repo, run_id, "timeout", continue_turn=True, expect_round=1)
                    self.assertEqual((denied.exception.phase, denied.exception.code), ("audit", "GIT_FENCE_DENY"))
                    self.assertFalse(denied.exception.to_payload()["fence_ok"])
                    self.assertEqual(len(requests), 1)

                for _ in range(2):
                    assert_denied()
                first, = engine.status(self.repo, run_id)["run"]["slices"]["timeout"]["rounds"]
                self.assertEqual(first["state"], "finished")
                self.assertEqual(first["recovery_error"]["code"], "GIT_FENCE_DENY")

                engine.recast_slice(self.repo, run_id, "timeout")
                rebuilt = engine.run_slice(self.repo, run_id, "timeout", expect_round=1, auto_stage=True)
                self.assertTrue(rebuilt["ok"], rebuilt)
                self.assertEqual(len(requests), 2)
                self.assertIsNone(requests[1].session_id)
                prompt = parsed_prompt(requests[1])
                self.assertEqual((prompt["round_id"], prompt["expected_head_sha"]), ("r2", self.base))
                self.assertEqual(prompt["findings"], "")
                old, new = engine.status(self.repo, run_id)["run"]["slices"]["timeout"]["rounds"]
                self.assertEqual(old, first)
                self.assertEqual(rebuilt["staged_oid"], new["head_sha"])


class OccWorkRetryExam(OccTestBase):
    def test_retry_continues_latest_salvaged_session_and_lands(self):
        scratch = "src/scratch.txt"
        requests = []

        def worker(request):
            requests.append(request)
            wt = Path(request.cwd)
            if parsed_prompt(request)["round_id"] == "r1":
                self.edit(request)
                (wt / scratch).touch()
                return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                                  can_retry_salvage=True, summary="Draft saved")
            (wt / scratch).unlink()
            return complete(request)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "timeout", run_id="retry-timeout")
        first = engine.run_slice(self.repo, "retry-timeout", "timeout")
        self.assertFalse(first["ok"], first)
        self.assertTrue(first["fence_ok"])
        self.assertEqual(first["dirty_paths"], [scratch, "src/timeout.txt"])
        result = engine.run_slice(self.repo, "retry-timeout", "timeout", continue_turn=True,
                                  expect_round=1, auto_stage=True)
        self.assertTrue(result["ok"], result)
        engine.land_batch(self.repo, "retry-timeout")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "timeout-session")
        resumed = parsed_prompt(requests[1])
        self.assertEqual(resumed["expected_head_sha"], first["head_sha"])
        self.assertEqual(result["session_id"], "timeout-session")
        self.assertNotEqual(result["staged_oid"], first["head_sha"])
        self.assertEqual(json.loads(resumed["findings"]), {
            "worker_state": None, "summary": "Draft saved",
            "round_id": "r1", "reason": "turn_timeout", "head_sha": first["head_sha"],
            "dirty_paths": [scratch, "src/timeout.txt"],
        })
        self.assertEqual((Path(run["child_wt"]) / "src/timeout.txt").read_text(), "timeout\n")

    def test_idle_continuation_returns_timeout(self):
        requests = []

        def worker(request):
            requests.append(request)
            if len(requests) == 1:
                self.edit(request)
            return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                              can_retry_salvage=True)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "timeout")
        first = engine.run_slice(self.repo, "batch", "timeout")
        self.assertEqual(first["delta_commits"], [])
        row = engine.run_slice(self.repo, "batch", "timeout", continue_turn=True, expect_round=1, max_attempts=2)
        self.assertFalse(row["ok"], row)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "timeout-session")
        self.assertEqual(row["reason"], "turn_timeout")
        self.assertTrue(row["fence_ok"])
        self.assertFalse(row["clean"])
        self.assertEqual(row["dirty_paths"], ["src/timeout.txt"])
        self.assertEqual((Path(requests[1].cwd) / "src/timeout.txt").read_text(), "timeout\n")
        self.assertEqual(row["head_sha"], first["head_sha"])
        self.assertEqual(row["delta_commits"], [])
        self.assertNotIn("auto_healed", row)

    def test_timeout_reports_remaining_draft_after_edit_or_discard(self):
        for action in ("edit", "discard"):
            with self.subTest(action=action):
                requests = []

                def worker(request):
                    requests.append(request)
                    wt = Path(request.cwd)
                    if len(requests) == 1:
                        self.edit(request)
                        (wt / "src/other.txt").touch()
                    elif len(requests) == 2:
                        if action == "edit":
                            (wt / "src/timeout.txt").write_text("updated\n")
                        else:
                            (wt / "src/timeout.txt").unlink()
                    else:
                        return complete(request)
                    return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                                      can_retry_salvage=True)

                engine = WorktreeOccEngine(worker)
                run = engine.batch_init(
                    self.repo, branch=action, run_id=action,
                    slices=[{"slice_id": "timeout", "intent": "Write a file", "verify_cmd": "test -f base.txt",
                             "scope": {"allowed": ["src/**"]}}],
                )["run"]
                engine.run_slice(self.repo, action, "timeout")
                result = engine.run_slice(self.repo, action, "timeout", continue_turn=True, expect_round=1,
                                          max_attempts=2, auto_stage=True)
                self.assertEqual(len(requests), 2)
                self.assertEqual(result["reason"], "turn_timeout")
                if action == "edit":
                    result = engine.run_slice(self.repo, action, "timeout", continue_turn=True, expect_round=2,
                                              auto_stage=True)
                    self.assertEqual(len(requests), 3)
                    self.assertTrue(result["ok"], result)
                    engine.land_batch(self.repo, action)
                    self.assertEqual((Path(run["child_wt"]) / "src/timeout.txt").read_text(), "updated\n")
                else:
                    self.assertEqual(len(requests), 2)
                    self.assertEqual(result["dirty_paths"], ["src/other.txt"])
                    self.assertNotIn("auto_healed", result)

    def test_timeout_returns_evidence_before_explicit_continuation(self):
        for mode in ("draft", "dirty", "repeated", "idle", "fence", "unbound"):
            with self.subTest(mode=mode):
                requests = []
                scratch = "src/scratch.txt"

                def worker(request):
                    requests.append(request)
                    wt = Path(request.cwd)
                    if len(requests) == 1:
                        if mode == "fence":
                            (wt / ".git").unlink()
                        elif mode == "dirty":
                            (wt / scratch).touch()
                        elif mode != "idle":
                            self.edit(request)
                    elif mode != "repeated":
                        if mode == "dirty":
                            (wt / scratch).unlink()
                            self.edit(request)
                        return complete(request)
                    return TurnResult(False, 124, reason="turn_timeout",
                                      session_id=None if mode == "unbound" else "timeout-session",
                                      can_retry_salvage=True)

                engine = WorktreeOccEngine(worker)
                self.init(engine, "timeout", run_id=mode)
                row = engine.run_slice(self.repo, mode, "timeout", max_attempts=2)
                self.assertEqual(len(requests), 1, row)
                self.assertFalse(row["ok"], row)
                self.assertEqual(row["turn"]["exit_code"], 124)
                self.assertIs(row["fence_ok"], mode != "fence")
                self.assertEqual(row["reason"], "WORKER_GIT_DENY" if mode == "fence" else "turn_timeout")
                self.assertNotIn("auto_healed", row)
                if mode in ("draft", "dirty", "repeated"):
                    row = engine.run_slice(self.repo, mode, "timeout", continue_turn=True, expect_round=1)
                    self.assertEqual(len(requests), 2)
                    first = engine.status(self.repo, mode)["run"]["slices"]["timeout"]["rounds"][0]
                    resumed = requests[1]
                    self.assertEqual(resumed.session_id, "timeout-session")
                    prompt = parsed_prompt(resumed)
                    self.assertEqual(prompt["expected_head_sha"], first["head_sha"])
                    findings = json.loads(prompt["findings"])
                    self.assertEqual((findings["reason"], findings["head_sha"]), ("turn_timeout", first["head_sha"]))
                    self.assertEqual(findings["dirty_paths"], [scratch] if mode == "dirty" else ["src/timeout.txt"])
                    self.assertIs(row["ok"], mode != "repeated")

    def test_dirty_paths_fold_large_directories_and_limit_continuation_findings(self):
        limit = _git.DIRTY_PATHS_LIMIT
        loose = [f"loose-{index:02}.tmp" for index in range(limit + 2)]
        expected = ["build/", *loose[:limit - 1]]

        def worker(request):
            payload = parsed_prompt(request)
            wt = Path(request.cwd)
            build = wt / "build"
            if payload["round_id"] == "r1":
                build.mkdir()
                for index in range(500):
                    (build / str(index)).touch()
                for name in loose:
                    (wt / name).touch()
                return TurnResult(False, 124, reason="turn_timeout", session_id="paths", can_retry_salvage=True)
            else:
                findings = json.loads(payload["findings"])
                self.assertEqual(findings["dirty_paths"], expected)
                self.assertEqual(findings["dirty_paths_total"], len(loose) + 1)
                self.edit(request)
                shutil.rmtree(build)
                for name in loose:
                    (wt / name).unlink()
            return complete(request)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "heal-paths")
        result = engine.run_slice(self.repo, "batch", "heal-paths", max_attempts=2)
        self.assertEqual(result["reason"], "turn_timeout")
        result = engine.run_slice(self.repo, "batch", "heal-paths", continue_turn=True, expect_round=1)
        self.assertTrue(result["ok"], result)
        first = engine.status(self.repo, "batch")["run"]["slices"]["heal-paths"]["rounds"][0]
        self.assertEqual(first["dirty_paths"], expected)
        self.assertEqual(first["dirty_paths_total"], len(loose) + 1)

    def check_retry_reuses_staged_slices(self, interruption):
        calls = []
        retry = False

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            calls.append(sid)
            if sid == "later":
                if not retry:
                    return TurnResult(False, 75, reason="TURN_INTERRUPTED")
                state = engine.status(self.repo, "retry")["run"]
                self.assertIsNone(state["pending_landing"])
                if interruption != "dirty":
                    self.assertEqual(state["partial_landed"]["slice_heads"]["ready"], first_oid)
            self.edit(request)
            return complete(request, assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later", run_id="retry")
        child = Path(run["child_wt"])
        ready = self.run_and_stage(engine, "ready", run_id="retry")
        failed = engine.run_slice(self.repo, "retry", "later", auto_stage=True)
        self.assertEqual(failed["reason"], "TURN_INTERRUPTED")
        if interruption == "dirty":
            (child / "base.txt").write_text("local edit\n")
            (child / "src/ready.txt").write_text("untracked work\n")
            with self.assertRaises(BbxError) as caught:
                engine.land_batch(self.repo, "retry", handoff=True)
            self.assertEqual(caught.exception.code, "DIRTY_WORKTREE")
            self.assertEqual(_git.head(child), self.base)
            self.assertEqual((child / "base.txt").read_text(), "local edit\n")
            self.assertEqual((child / "src/ready.txt").read_text(), "untracked work\n")
            command(child, "restore", "base.txt")
            (child / "src/ready.txt").unlink()
        elif interruption == "crash":
            with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
                engine.land_batch(self.repo, "retry", handoff=True)
            pending = engine.status(self.repo, "retry")["run"]["pending_landing"]
            self.assertTrue(pending["partial"])
            self.assertEqual(_git.head(child), self.base)
            self.assertEqual((child / "src/ready.txt").read_text(), "ready\n")
        if interruption != "dirty":
            partial = engine.land_batch(self.repo, "retry", handoff=True)
            self.assertTrue(partial["partial"])
            self.assertEqual(partial["pending_slices"], ["later"])
            self.assertEqual(_git.head(child), partial["landed_oid"])

        first_oid = engine.status(self.repo, "retry")["run"]["slices"]["ready"]["staged_oid"]
        self.assertIsNotNone(first_oid)
        self.assertEqual(_git.ref_oid(self.repo, _git.staged_ref("retry", "ready")), first_oid)
        retry = True
        later = engine.run_slice(self.repo, "retry", "later", expect_round=1, auto_stage=True)
        self.assertTrue(later["staged"], later)
        result = engine.land_batch(self.repo, "retry", handoff=True)
        self.assertEqual(_git.head(child), result["landed_oid"])
        self.assertEqual(calls, ["ready", "later", "later"])
        self.assertEqual([entry["source_oid"] for entry in result["commit_map"]], [first_oid, later["staged_oid"]])
        self.assertEqual(result["slice_heads"]["later"], result["landed_oid"])
        self.assertEqual([*ready["turn"]["assumptions"], *later["turn"]["assumptions"]], ["ready", "later"])

    def test_retry_reuses_staged_slices(self):
        self.check_retry_reuses_staged_slices(None)

    def test_handoff_preserves_dirty_child_and_retries_staged_landing(self):
        self.check_retry_reuses_staged_slices("dirty")

    def test_handoff_recovers_pending_partial_landing_before_dispatching_remaining_slice(self):
        self.check_retry_reuses_staged_slices("crash")


if __name__ == "__main__":
    unittest.main()
