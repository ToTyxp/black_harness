"""Worktree OCC contracts for dirty worktrees and retry."""

import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


def work_timeout(repo, engine, run_id, *, max_attempts=2):
    slices = [{"slice_id": "timeout", "intent": "Write a file",
               "scope": {"allowed": ["src/**"], "protected": ["src/protected.txt"]}}]
    return engine.work(repo, branch=run_id, slices=slices, run_id=run_id, head_start_sec=0,
                       default_verify_cmd="test -f base.txt", max_attempts=max_attempts)


class OccRecoveryExam(OccTestBase):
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

    def test_audit_folds_a_large_dirty_tree_without_hiding_tracked_changes(self):
        def worker(request):
            self.commit(request)
            src = Path(request.cwd) / "src"
            noisy = src / "noisy"
            noisy.mkdir()
            for index in range(500):
                (noisy / f"file-{index}").touch()
            (src / ".gitignore").write_text(".gitignore\n")
            (src / "protected.txt").write_text("dirty\n")
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "dirty")
        result = engine.run_slice(self.repo, "batch", "dirty", auto_stage=True)
        self.assertEqual(result["reason"], "CLONE_DIRTY")
        self.assertFalse(result["staged"])
        self.assertEqual(result["dirty_paths"], ["src/.gitignore", "src/noisy/", "src/protected.txt"])
        self.assertNotIn("dirty_paths_total", result)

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

    def test_timeout_salvages_committed_head_and_reports_dirty_paths_for_continuation(self):
        def worker(request):
            wt = Path(request.cwd)
            prompt = parsed_prompt(request)
            if prompt["round_id"] == "r1":
                self.commit(request, use_step_git=True)
                (wt / "src/scratch.txt").touch()
                (wt / "src/timeout.txt").write_text("dirty after commit\n")
                return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                                  can_retry_salvage=True)
            self.assertEqual(request.session_id, "timeout-session")
            self.assertEqual(prompt["expected_head_sha"], first["head_sha"])
            (wt / "src/scratch.txt").unlink()
            command(wt, "restore", "src/timeout.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "timeout")
        first = engine.run_slice(self.repo, "batch", "timeout", auto_stage=True)
        self.assertEqual(first["reason"], "turn_timeout")
        self.assertTrue(first["fence_ok"], first)
        self.assertFalse(first["staged"])
        self.assertEqual(first["dirty_paths"], ["src/scratch.txt", "src/timeout.txt"])
        self.assertNotEqual(first["head_sha"], self.base)
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "timeout")), first["head_sha"])
        result = engine.run_slice(self.repo, "batch", "timeout", continue_turn=True, expect_round=1, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["staged_oid"], first["head_sha"])
        self.assertTrue(result["fence_ok"])

    def test_work_retry_checks_interrupted_round_audit_before_resuming(self):
        requests = []

        def worker(request):
            requests.append(request)
            if len(requests) == 1:
                self.commit(request)
            return TurnResult(True, 0, worker_state="completed", session_id="interrupted-session")

        engine = WorktreeOccEngine(worker)
        with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                work_timeout(self.repo, engine, "allowed")
        first, = engine.status(self.repo, "allowed")["run"]["slices"]["timeout"]["rounds"]
        self.assertEqual(first["state"], "started")
        self.assertEqual(first["turn"]["session_id"], "interrupted-session")
        head = _git.head(requests[0].cwd)

        result = work_timeout(self.repo, engine, "allowed")
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "interrupted-session")
        prompt = parsed_prompt(requests[1])
        self.assertEqual(prompt["expected_head_sha"], head)
        self.assertEqual(json.loads(prompt["findings"]), {
            "round_id": "r1", "reason": "ROUND_INTERRUPTED", "head_sha": head,
        })

    def test_work_retry_blocks_on_recovery_error_until_recast(self):
        for run_id, session_id in (("bound", "interrupted-session"), ("unbound", None),
                                   ("legacy-bound", "old-session"), ("legacy-unbound", None)):
            with self.subTest(run_id=run_id):
                requests = []

                def worker(request):
                    requests.append(request)
                    if len(requests) == 1:
                        self.commit(request, destination="src/protected.txt")
                        return TurnResult(True, 0, worker_state="completed", session_id=session_id)
                    self.commit(request)
                    return complete()

                engine = WorktreeOccEngine(worker)
                with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        work_timeout(self.repo, engine, run_id)
                if session_id is None:
                    # A completed receipt can enter audit recovery through reverify without a session.
                    with self.assertRaises(BbxError) as caught:
                        engine.reverify_slice(self.repo, run_id, "timeout")
                    self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

                def assert_denied():
                    denied = work_timeout(self.repo, engine, run_id)
                    self.assertFalse(denied["ok"], denied)
                    row = denied["results"][0]
                    self.assertEqual((row["phase"], row["reason"]), ("audit", "GIT_FENCE_DENY"))
                    self.assertFalse(row["fence_ok"])
                    self.assertEqual(len(requests), 1)

                for _ in range(2):
                    assert_denied()
                first, = engine.status(self.repo, run_id)["run"]["slices"]["timeout"]["rounds"]
                self.assertEqual(first["state"], "finished")
                self.assertEqual(first["recovery_error"]["code"], "GIT_FENCE_DENY")

                engine.recast_slice(self.repo, run_id, "timeout")
                if run_id.startswith("legacy-"):
                    _, state = _git.repository(self.repo)
                    ledger = state.run(run_id)
                    del ledger["slices"]["timeout"]["recast_after_round_id"]
                    state.save_run(ledger)
                if run_id == "legacy-unbound":
                    wt = Path(requests[0].cwd)
                    scratch = wt / "src/scratch.txt"
                    scratch.touch()
                    assert_denied()
                    scratch.unlink()
                    _git.git(wt, "commit", "--allow-empty", "-qm", "Move HEAD past the recast base")
                    assert_denied()
                    _git.git(wt, "reset", "--soft", self.base)
                rebuilt = work_timeout(self.repo, engine, run_id)
                self.assertTrue(rebuilt["ok"], rebuilt)
                self.assertEqual(len(requests), 2)
                self.assertIsNone(requests[1].session_id)
                prompt = parsed_prompt(requests[1])
                self.assertEqual((prompt["round_id"], prompt["expected_head_sha"]), ("r2", self.base))
                self.assertEqual(prompt["findings"], "")
                old, new = engine.status(self.repo, run_id)["run"]["slices"]["timeout"]["rounds"]
                self.assertEqual(old, first)
                self.assertEqual(rebuilt["results"][0]["staged_oid"], new["head_sha"])


class OccWorkRetryExam(OccTestBase):
    def test_work_retry_continues_latest_salvaged_session_and_lands(self):
        scratch = "src/scratch.txt"
        requests = []

        def worker(request):
            requests.append(request)
            wt = Path(request.cwd)
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
                (wt / scratch).touch()
                return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                                  can_retry_salvage=True)
            (wt / scratch).unlink()
            return complete()

        engine = WorktreeOccEngine(worker)
        initial = work_timeout(self.repo, engine, "retry-timeout", max_attempts=1)
        self.assertFalse(initial["ok"], initial)
        first = initial["results"][0]
        self.assertTrue(first["fence_ok"])
        self.assertEqual(first["dirty_paths"], [scratch])
        recovered = work_timeout(self.repo, engine, "retry-timeout", max_attempts=1)
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "timeout-session")
        resumed = parsed_prompt(requests[1])
        self.assertEqual(resumed["expected_head_sha"], first["head_sha"])
        result = recovered["results"][0]
        self.assertEqual(result["session_id"], "timeout-session")
        self.assertEqual(result["staged_oid"], first["head_sha"])
        self.assertEqual(json.loads(resumed["findings"]), {
            "round_id": "r1", "reason": "turn_timeout", "head_sha": first["head_sha"], "dirty_paths": [scratch],
        })
        self.assertEqual((Path(recovered["child_wt"]) / "src/timeout.txt").read_text(), "timeout\n")

    def test_work_timeout_does_not_auto_heal_on_prior_round_commits(self):
        requests = []

        def worker(request):
            requests.append(request)
            if len(requests) == 1:
                self.commit(request)
            return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                              can_retry_salvage=True)

        engine = WorktreeOccEngine(worker)
        initial = work_timeout(self.repo, engine, "idle-after-commit", max_attempts=1)
        first = initial["results"][0]
        self.assertTrue(first["delta_commits"])
        result = work_timeout(self.repo, engine, "idle-after-commit")
        self.assertFalse(result["ok"], result)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "timeout-session")
        row = result["results"][0]
        self.assertEqual(row["reason"], "turn_timeout")
        self.assertTrue(row["fence_ok"])
        self.assertTrue(row["clean"])
        self.assertEqual(row["head_sha"], first["head_sha"])
        self.assertEqual(row["delta_commits"], [])
        self.assertNotIn("auto_healed", row)

    def test_work_timeout_auto_heal_requires_audited_progress_and_bound_session(self):
        for mode, rounds in (("commit", 2), ("dirty", 2), ("repeated", 2),
                             ("idle", 1), ("fence", 1), ("unbound", 1)):
            with self.subTest(mode=mode):
                requests = []
                scratch = "src/scratch.txt"

                def worker(request):
                    requests.append(request)
                    wt = Path(request.cwd)
                    if len(requests) == 1:
                        if mode == "fence":
                            self.commit(request, destination="src/protected.txt")
                        elif mode == "dirty":
                            (wt / scratch).touch()
                        elif mode != "idle":
                            self.commit(request)
                    elif mode != "repeated":
                        if mode == "dirty":
                            (wt / scratch).unlink()
                            self.commit(request)
                        return complete()
                    return TurnResult(False, 124, reason="turn_timeout",
                                      session_id=None if mode == "unbound" else "timeout-session",
                                      can_retry_salvage=True)

                engine = WorktreeOccEngine(worker)
                result = work_timeout(self.repo, engine, mode)
                self.assertEqual(len(requests), rounds, result)
                row = result["results"][0]
                if rounds == 2:
                    first = engine.status(self.repo, mode)["run"]["slices"]["timeout"]["rounds"][0]
                    resumed = requests[1]
                    self.assertEqual(resumed.session_id, "timeout-session")
                    prompt = parsed_prompt(resumed)
                    self.assertEqual(prompt["expected_head_sha"], first["head_sha"])
                    findings = json.loads(prompt["findings"])
                    self.assertEqual((findings["reason"], findings["head_sha"]), ("turn_timeout", first["head_sha"]))
                    self.assertEqual(findings.get("dirty_paths"), [scratch] if mode == "dirty" else None)
                    healed = mode != "repeated"
                    self.assertIs(row["auto_healed"], healed)
                    self.assertIs(result["ok"], healed)
                    self.assertEqual(result["auto_healed_slices"], int(healed))
                else:
                    self.assertFalse(result["ok"], result)
                    self.assertEqual(row["turn"]["exit_code"], 124)
                    self.assertIs(row["fence_ok"], mode != "fence")
                    self.assertEqual(row["reason"], "GIT_FENCE_DENY" if mode == "fence" else "turn_timeout")
                    self.assertNotIn("auto_healed", row)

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

    def check_work_retry_reuses_staged_slices(self, interruption):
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
            self.commit(request)
            return TurnResult(True, 0, worker_state="completed", assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        slices = [{"slice_id": sid, "intent": "Write a file", "scope": {"allowed": ["src/**"]}}
                  for sid in ("ready", "later")]
        options = dict(branch="delivery", goal="Retry", slices=slices, head_start_sec=0, run_id="retry",
                       default_verify_cmd="test -f base.txt")
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        if interruption == "dirty":
            (child / "base.txt").write_text("local edit\n")
            (child / "src/ready.txt").write_text("untracked work\n")
            first = engine.work(self.repo, **options)
            self.assertEqual(first["code"], "DIRTY_WORKTREE")
            self.assertEqual(first["failed_slices"], ["later"])
            self.assertEqual(_git.head(child), self.base)
            self.assertEqual((child / "base.txt").read_text(), "local edit\n")
            self.assertEqual((child / "src/ready.txt").read_text(), "untracked work\n")
            command(child, "restore", "base.txt")
            (child / "src/ready.txt").unlink()
        elif interruption == "crash":
            read_git = _git.git

            def interrupt_after_checkout(repo, *args, **kwargs):
                result = read_git(repo, *args, **kwargs)
                if repo == child and args[:3] == ("read-tree", "-m", "-u"):
                    raise KeyboardInterrupt
                return result

            with patch.object(_git, "git", side_effect=interrupt_after_checkout):
                with self.assertRaises(KeyboardInterrupt):
                    engine.work(self.repo, **options)
            pending = engine.status(self.repo, "retry")["run"]["pending_landing"]
            self.assertTrue(pending["partial"])
            self.assertEqual(_git.head(child), self.base)
            self.assertEqual((child / "src/ready.txt").read_text(), "ready\n")
        else:
            first = engine.work(self.repo, **options)
            self.assertFalse(first["ok"], first)
            self.assertEqual(first["failed_slices"], ["later"])
            self.assertEqual(first["results"][1]["reason"], "TURN_INTERRUPTED")
            self.assertTrue(first["handoff"]["partial"])
            self.assertEqual(first["handoff"]["pending_slices"], ["later"])
            self.assertEqual(_git.head(child), first["handoff"]["landed_oid"])

        first_oid = engine.status(self.repo, "retry")["run"]["slices"]["ready"]["staged_oid"]
        self.assertIsNotNone(first_oid)
        self.assertEqual(_git.ref_oid(self.repo, _git.staged_ref("retry", "ready")), first_oid)
        retry = True
        result = engine.work(self.repo, **options)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["child_wt"], str(child))
        self.assertEqual(sorted(calls), ["later", "later", "ready"])
        self.assertTrue(result["results"][0]["reused_staged"])
        self.assertEqual(result["results"][0]["staged_oid"], first_oid)
        self.assertEqual(result["assumptions"], ["ready", "later"])
        self.assertEqual(result["coordinator_wakeups"], 1)

    def test_work_retry_reuses_staged_slices(self):
        self.check_work_retry_reuses_staged_slices(None)

    def test_work_preserves_dirty_child_and_retries_staged_landing(self):
        self.check_work_retry_reuses_staged_slices("dirty")

    def test_work_recovers_pending_partial_landing_before_dispatching_remaining_slice(self):
        self.check_work_retry_reuses_staged_slices("crash")


if __name__ == "__main__":
    unittest.main()
