"""Tier-1 worktree OCC exams using real Git repositories."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _clones, _delivery, _git, _verify
from boxes.worktree_occ._rounds import WORKER_HARNESS_INSTRUCTIONS
from boxes.worktree_occ._state import State, file_lock, write_json
from boxes.worktree_occ.hooks.rules import check_path
from contracts.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from contracts.worktree_contract import (
    STATUS_GOAL_PREVIEW_CHARS, STATUS_RUNS_LIMIT, STATUS_SLICE_PREVIEW_LIMIT, WORK_VERIFY_PASS_TAIL_CHARS,
    BranchContract,
)
from vocab import BbxError


def command(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], env=_git.git_env(),
                          capture_output=True, text=True, check=check)


def parsed_prompt(request):
    return json.loads(request.prompt)


def message(sid):
    return f"feat({sid}): Add sample\n\nIntent: Exercise Git\nApproach: Write a file\nVerify: Use contract exams"


def complete():
    return TurnResult(True, 0, worker_state="completed", summary="Committed")


class WorktreeOccExam(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="bbx-occ-exam-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / "main"
        self.repo.mkdir()
        command(self.repo, "init", "-q", "--initial-branch=main", "--template=")
        command(self.repo, "config", "user.name", "OCC Exam")
        command(self.repo, "config", "user.email", "exam@localhost")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "protected.txt").write_text("contract\n", encoding="utf-8")
        command(self.repo, "add", ".")
        command(self.repo, "commit", "-m", "Base")
        self.base = command(self.repo, "rev-parse", "HEAD").stdout.strip()

    def init(self, engine, *sids, run_id="batch", command_line="test -f base.txt"):
        return engine.batch_init(
            self.repo, branch="feat/delivery", goal="Exam", run_id=run_id,
            slices=[{"slice_id": sid, "spec": {"intent": "Write a file", "verify_cmd": command_line,
                     "scope": {"allowed": ["src/**"], "protected": ["src/protected.txt"]},
                     "context_refs": ["base.txt"]}} for sid in sids],
        )["run"]

    def commit(self, request, *, destination=None):
        payload = parsed_prompt(request)
        sid = payload["slice_id"]
        wt = Path(request.cwd)
        path = destination or f"src/{sid}.txt"
        (wt / path).write_text(f"{sid}\n", encoding="utf-8")
        step = wt / ".task-tmp" / "bbx-step-git"
        subprocess.run([step, "add", "--", path], env=_git.git_env(), check=True, capture_output=True)
        subprocess.run([step, "commit", "-m", message(sid)], env=_git.git_env(), check=True, capture_output=True)
        return command(wt, "rev-parse", "HEAD").stdout.strip()

    def commit_content(self, request, path, content):
        wt = Path(request.cwd)
        (wt / path).write_bytes(content)
        command(wt, "add", "--", path)
        command(wt, "commit", "-m", message(parsed_prompt(request)["slice_id"]))
        return _git.head(wt)

    def add_shared_base(self):
        lines = [f"line {number}\n".encode() for number in range(40)]
        (self.repo / "src/shared.txt").write_bytes(b"".join(lines))
        command(self.repo, "add", ".")
        command(self.repo, "commit", "-m", "Shared base")
        return lines

    def verify_output(self, checkout, writable, frozen, log):
        self.assertTrue((checkout / "base.txt").is_file())
        self.assertFalse((checkout / ".git").exists())
        self.assertTrue(writable.is_dir())
        self.assertEqual(frozen, "test -f base.txt")
        log.write(b"verified candidate\n")
        return 0

    @contextmanager
    def verifier(self, **kwargs):
        with patch.object(_verify, "_execute", **kwargs) as execute:
            yield execute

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

    def test_parallel_rounds_publish_and_fast_forward(self):
        barrier = Barrier(2, timeout=8)
        fenced = []

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            self.assertEqual(request.sandbox, "worktree")
            self.assertEqual(request.instructions, WORKER_HARNESS_INSTRUCTIONS)
            if sid == "one":
                self.assertEqual((request.model, request.effort), ("custom-worker-model", "high"))
            else:
                self.assertEqual((request.model, request.effort), (None, None))
            self.assertEqual(payload["context_refs"], ["base.txt"])
            barrier.wait()
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker, git_fence=fenced.append)
        run = self.init(engine, "one", "two")
        child = Path(run["child_wt"])
        _, state = _git.repository(child)
        self.assertEqual(state.common, self.repo / ".git")
        with state.run_lock("batch"), state.run_lock("batch"):
            self.assertEqual(engine.status(child, "batch")["run"]["base_sha"], self.base)
        with self.verifier(side_effect=self.verify_output), ThreadPoolExecutor(2) as threads:
            first = threads.submit(
                engine.run_slice, self.repo, "batch", "one", model="custom-worker-model", effort="high", auto_stage=True
            )
            second = threads.submit(engine.run_slice, child, "batch", "two", auto_stage=True)
            results = [future.result(timeout=20) for future in (first, second)]
        for result in results:
            self.assertTrue(result["staged"], result)
            self.assertEqual(command(self.repo, "rev-parse", result["staged_ref"]).stdout.strip(),
                             result["staged_oid"])
            self.assertTrue(any(path.name == "step-repo.git" for path in fenced))
        state_root = self.repo / ".git" / "bbx"
        for lock in (".policy.lock", "runs/batch.lock", "slices/batch__one.lock", "slices/batch__two.lock"):
            self.assertTrue((state_root / lock).is_file())

        landed = engine.land_batch(child, "batch")
        self.assertEqual(landed, engine.land_batch(self.repo, "batch"))
        self.assertEqual(len(landed["commit_map"]), 2)
        self.assertEqual(command(child, "status", "--porcelain").stdout, "")
        self.assertTrue((child / "src/two.txt").is_file())
        self.assertFalse((self.repo / "src/two.txt").exists())
        merged = engine.merge_main(child, "feat/delivery", landed["landed_oid"], cleanup=True)
        self.assertEqual(merged["main_before"], self.base)
        self.assertEqual(merged["main_after"], landed["landed_oid"])
        self.assertEqual(merged["run_ids"], ["batch"])
        self.assertEqual(json.loads(Path(merged["merge_record"]).read_bytes())["main_after"], landed["landed_oid"])
        self.assertTrue((self.repo / "src/one.txt").is_file())
        self.assertEqual(command(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse(child.exists())
        self.assertEqual(merged, engine.merge_main(self.repo, "feat/delivery", landed["landed_oid"]))
        self.assertEqual(len(engine.gc(self.repo, apply=True)["removed_clones"]), 2)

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

    def test_hooks_and_host_audit_reject_out_of_scope(self):
        def worker(request):
            wt = Path(request.cwd)
            sid = parsed_prompt(request)["slice_id"]
            target = wt / "src/protected.txt"
            target.write_text("changed\n", encoding="utf-8")
            command(wt, "add", "--", "src/protected.txt")
            rejected = command(wt, "commit", "-m", message(sid), check=False)
            self.assertIn("Protected path", rejected.stderr)
            command(wt, "restore", "--staged", "--worktree", "src/protected.txt")
            big = wt / "src/big.bin"
            big.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
            command(wt, "add", "--", "src/big.bin")
            rejected = command(wt, "commit", "-m", message(sid), check=False)
            self.assertIn("exceeds 2 MiB", rejected.stderr)
            command(wt, "rm", "-f", "--", "src/big.bin")
            (wt / "src/valid.txt").write_text("sample", encoding="utf-8")
            command(wt, "add", "--", "src/valid.txt")
            rejected = command(wt, "commit", "-m", f"feat({sid}): Missing body", check=False)
            self.assertIn("requires Intent", rejected.stderr)
            rejected = command(wt, "commit", "-m", message(sid) + "\n\nBBX-Run: wrong", check=False)
            self.assertIn("trailers must match", rejected.stderr)
            accepted = command(wt, "commit", "-m", message(sid))
            self.assertEqual(accepted.returncode, 0)
            self.assertIn("BBX-Run: batch\nBBX-Slice: guarded\nBBX-Round: r1",
                          command(wt, "log", "-1", "--format=%B").stdout)
            (wt / "base.txt").write_text("outside scope", encoding="utf-8")
            command(wt, "add", "--", "base.txt")
            rejected = command(wt, "commit", "-m", message(sid), check=False)
            self.assertIn("outside allowed", rejected.stderr)
            command(wt, "commit", "--no-verify", "-m",
                    message(sid) + "\n\nBBX-Run: batch\nBBX-Slice: guarded\nBBX-Round: r1")
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "guarded")
        with self.verifier(side_effect=self.verify_output) as execute:
            result = engine.run_slice(self.repo, "batch", "guarded", auto_stage=True)
        self.assertEqual(result["reason"], "GIT_FENCE_DENY", result)
        self.assertIn("outside allowed", result["failure"]["error"])
        execute.assert_not_called()
        with self.assertRaisesRegex(BbxError, "guarded"):
            engine.stage_slice(self.repo, "batch", "guarded")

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

    def test_verify_runs_committed_tree_in_writable_ephemeral_checkout(self):
        frozen = (
            'test ! -e .git && test -f base.txt '
            '&& printf cache > local-cache.tmp '
            '&& printf scratch > "$TMPDIR/check" '
            '&& test "$HOME" = "$TMPDIR"'
        )
        verify = _verify.verify(self.repo, self.base, frozen)
        self.assertTrue(verify["ok"], verify)
        self.assertFalse((self.repo / "local-cache.tmp").exists())

    def test_verifier_signals_stop_the_process_group(self):
        script = dedent("""\
            from pathlib import Path
            import signal
            import sys
            from boxes.worktree_occ import _verify

            previous = signal.getsignal(signal.SIGTERM)
            try:
                _verify._execute(Path(sys.argv[1]), Path(sys.argv[1]), sys.argv[2], sys.stdout)
            finally:
                assert signal.getsignal(signal.SIGTERM) == previous
                print("Handler restored", flush=True)
        """)
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                ready = self.root / f"verify-{sig.name}"
                # The shell and its descendant hold the output pipe and ignore SIGTERM.
                frozen = f"trap '' TERM; sleep 30 & child=$!; echo $$ > {shlex.quote(str(ready))}; wait \"$child\""
                with subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root), frozen],
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as parent:
                    try:
                        deadline = monotonic() + 5
                        while not (ready.exists() and ready.stat().st_size) and monotonic() < deadline:
                            sleep(0.01)
                        self.assertTrue(ready.is_file() and ready.stat().st_size, "Verifier did not start")
                        parent.send_signal(sig)
                        output, _ = parent.communicate(timeout=5)
                    except BaseException:
                        if ready.is_file() and (group := ready.read_text().strip()):
                            with suppress(ProcessLookupError):
                                os.killpg(int(group), signal.SIGKILL)
                        parent.kill()
                        parent.communicate()
                        raise
                self.assertNotEqual(parent.returncode, 0)
                self.assertIn(b"Handler restored", output)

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

    def test_verify_toolchain_cache_and_vacuous_output(self):
        command_line = (
            'test "$PORT" = 0 && test "$HOME" = "$TMPDIR" '
            '&& test -d "$CARGO_TARGET_DIR" && test -d "$UV_CACHE_DIR" '
            '&& test -d "$PIP_CACHE_DIR" && test -d "$GOCACHE" '
            '&& test "${PATH%%:*}" = /caller/bin && test "$RUSTUP_HOME" = /caller/rustup '
            '&& test "$CARGO_HOME" = /caller/cargo'
        )
        with patch.dict("os.environ", {"PATH": f"/caller/bin:{os.environ['PATH']}", "RUSTUP_HOME": "/caller/rustup",
                                       "CARGO_HOME": "/caller/cargo"}):
            result = _verify.verify(self.repo, self.base, command_line)
        self.assertTrue(result["ok"], result)
        for output in ("Ran 0 tests in 0.000s", "collected 0 items", "=== no tests ran ===",
                       "No test files found, exiting with code 0", "running 0 tests"):
            with self.subTest(output=output):
                result = _verify.verify(self.repo, self.base, f"printf '%s\\n' '{output}'")
                self.assertEqual(result["reason"], "VERIFY_VACUOUS")
        for output in ("running 1 test", "test result: ok. 2 passed"):
            result = _verify.verify(self.repo, self.base, f"printf '%s\\n' 'running 0 tests' '{output}'")
            self.assertTrue(result["ok"], result)
        result = _verify.verify(self.repo, self.base, "printf 'no tests ran\\n'; exit 5")
        self.assertEqual(result["reason"], "VERIFY_NONZERO_EXIT")

    def test_verify_js_cache_paths_and_pnpm_configuration(self):
        cache = self.root / ".cache/bbx-verify"
        frozen = (
            'test "$npm_config_cache" = "$1/npm" '
            '&& test "$pnpm_config_store_dir" = "$1/pnpm-store" '
            '&& test "$npm_config_store_dir" = "$pnpm_config_store_dir" '
            '&& test "$YARN_CACHE_FOLDER" = "$1/yarn" '
            '&& test "$YARN_GLOBAL_FOLDER" = "$1/yarn-global"'
        )
        if pnpm := shutil.which("pnpm"):
            frozen += f' && test "$({shlex.quote(pnpm)} config get store-dir)" = "$pnpm_config_store_dir"'
        with patch.object(Path, "home", return_value=self.root):
            result = _verify.verify(self.repo, self.base, f"set -- {shlex.quote(str(cache))}; {frozen}")
        self.assertTrue(result["ok"], result)
        for name in ("npm", "pnpm-store", "yarn", "yarn-global"):
            self.assertTrue((cache / name).is_dir())
            self.assertEqual(list((cache / name).glob(".write-check-*")), [])

    def test_verify_falls_back_when_an_existing_cache_is_read_only(self):
        read_only = self.root / ".cache/bbx-verify/yarn"
        read_only.mkdir(parents=True)
        read_only.chmod(0o500)
        self.addCleanup(read_only.chmod, 0o700)
        frozen = (
            'test "$CARGO_TARGET_DIR" = "$TMPDIR/cache/cargo-target" '
            '&& test "$npm_config_cache" = "$TMPDIR/cache/npm" '
            '&& test "$pnpm_config_store_dir" = "$TMPDIR/cache/pnpm-store" '
            '&& test "$YARN_CACHE_FOLDER" = "$TMPDIR/cache/yarn" '
            '&& printf writable > "$YARN_CACHE_FOLDER/test"'
        )
        probe = tempfile.NamedTemporaryFile

        def deny_read_only(**kwargs):
            if kwargs["dir"] == read_only:
                raise PermissionError(str(read_only))
            return probe(**kwargs)

        with patch.object(Path, "home", return_value=self.root):
            if os.access(read_only, os.W_OK):
                with patch.object(tempfile, "NamedTemporaryFile", side_effect=deny_read_only):
                    result = _verify.verify(self.repo, self.base, frozen)
            else:
                result = _verify.verify(self.repo, self.base, frozen)
        self.assertTrue(result["ok"], result)

    def test_scope_allows_root_files_with_double_star_and_preserves_protection(self):
        check_path("src/cafe\u0301.py", {"allowed": ["SRC/CAFÉ.PY"], "protected": []})
        check_path("readme.md", {"allowed": ["README.md"], "protected": []})
        scope = {"allowed": ["**"], "protected": ["README.md", "SRC/CAFÉ.PY"]}
        for path in ("Makefile", "src/module.py"):
            check_path(path, scope)
        for path in ("readme.md", "src/cafe\u0301.py"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Protected path"):
                check_path(path, scope)
        for path in (".GIT/config", "src/.git/config", ".task-tmp/receipt"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Managed metadata"):
                check_path(path, scope)
        with self.assertRaisesRegex(ValueError, "outside allowed"):
            check_path("readme.md", {"allowed": ["*.md"], "protected": []})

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

    def test_work_lands_single_slice_and_reports_diff_and_assumptions(self):
        session = self.root / "coordinator session"
        session.mkdir()
        (session / "implementation_plan.md").write_text("# Write README\n", encoding="utf-8")

        def worker(request):
            payload = parsed_prompt(request)
            self.assertEqual(payload["agy_session_dir"], str(session))
            self.assertIsInstance(request, TurnRequest)
            self.assertNotIn("agy_session_dir_instructions", payload)
            self.assertEqual(request.instructions.count("strictly read-only references"), 1)
            self.assertNotIn("goal", payload)
            self.assertEqual(request.output_schema, WORKER_RECEIPT_SCHEMA)
            self.assertTrue(all(field["description"] for field in request.output_schema["properties"].values()))
            self.assertEqual((request.model, request.effort), ("exam-model", "high"))
            self.commit(request, destination="README.md")
            return TurnResult(True, 0, worker_state="completed", assumptions=("README is new",))

        engine = WorktreeOccEngine(worker)
        result = engine.work(
            self.repo, branch="delivery", goal="Write README", model="exam-model", effort="high",
            agy_session_dir=str(session), slices=[{"slice_id": "readme", "intent": "Write README",
                                                  "verify_cmd": "test -f README.md", "scope": {"allowed": ["**"]}}],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(result["branch"], "feat/delivery")
        self.assertEqual(result["target_ref"], "refs/heads/feat/delivery")
        self.assertEqual(result["base_sha"], self.base)
        child = Path(result["child_wt"])
        self.assertEqual(result["head_sha"], _git.head(child))
        self.assertEqual(result["landed_oid"], result["head_sha"])
        self.assertEqual(result["changed_files"], ["README.md"])
        self.assertIn("README.md", result["diff_stat"])
        self.assertEqual(result["assumptions"], ["README is new"])
        self.assertTrue(result["results"][0]["staged"])
        self.assertEqual(result["land"]["mode"], "handoff")
        self.assertEqual(_git.head(self.repo), self.base)
        self.assertEqual(_delivery.diff_summary(self.repo, self.base, self.base),
                         {"changed_files": [], "diff_stat": ""})

    def test_work_compacts_successful_auto_heal_and_preserves_failed_stage_diagnostics(self):
        tail = "日志" * WORK_VERIFY_PASS_TAIL_CHARS + "last line\n"

        def worker(request):
            wt = Path(request.cwd)
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
                (wt / "scratch").touch()
            else:
                (wt / "scratch").unlink()
            return complete()

        engine = WorktreeOccEngine(worker)
        publish = _git.publish_ref

        def fail_stage(repo, ref, oid):
            if ref == _git.staged_ref("stage-failure", "heal"):
                raise BbxError("stage", "STAGE_FAILED", "Could not publish staged ref")
            return publish(repo, ref, oid)

        for run_id, ok in (("stage-failure", False), ("recovered", True)):
            with self.subTest(run_id=run_id), patch.object(_git, "publish_ref", side_effect=fail_stage):
                result = engine.work(self.repo, branch="delivery", goal="Heal", run_id=run_id, slices=[{
                    "slice_id": "heal", "intent": "Write a file", "scope": {"allowed": ["src/**"]},
                    "verify_cmd": f"printf '%s' {shlex.quote(tail)}",
                }])
                [row] = result["results"]
                self.assertIs(result["ok"], ok, result)
                self.assertIs(row["ok"], ok)
                self.assertTrue(row["verify"]["ok"], row)
                self.assertNotIn("spec", row)
                self.assertEqual((row["spec_version"], row["auto_heal_from"]), (1, "r1"))
                output = row["verify"]["output_tail"]
                item = engine.status(self.repo, run_id, "heal")["run"]["slices"]["heal"]
                attempt = item["rounds"][-1]
                self.assertEqual(attempt["spec"], item["spec"])
                self.assertEqual(attempt["verify"]["output_tail"], tail)
                self.assertEqual(json.loads(attempt["findings"])["reason"], "CLONE_DIRTY")
                if ok:
                    prefix = "...(truncated)\n"
                    self.assertNotIn("findings", row)
                    self.assertEqual(output, prefix + tail[-(WORK_VERIFY_PASS_TAIL_CHARS - len(prefix)):])
                else:
                    self.assertEqual(row["reason"], "STAGE_FAILED")
                    self.assertEqual(row["findings"], attempt["findings"])
                    self.assertEqual(output, tail)

    def test_work_dispatches_flat_and_nested_specs_with_defaults_and_verify_override(self):
        barrier = Barrier(3, timeout=8)
        default = "test -f base.txt"
        explicit = "test -f src/override.txt"
        session = str(self.root / "session")
        common = {"intent": "Write a file", "acceptance": ["File exists"], "disambiguation": ["Use the slice ID"],
                  "scope": {"allowed": ["src/**"]}}

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            expected = (explicit if sid == "override" else default, session)
            self.assertEqual((payload["verify_cmd"], payload["agy_session_dir"]), expected)
            for key in ("intent", "acceptance", "disambiguation"):
                self.assertEqual(payload[key], common[key])
            barrier.wait()
            self.commit(request)
            return TurnResult(True, 0, worker_state="completed", assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        slices = [
            {"slice_id": "flat", **common},
            {"slice_id": "nested", "spec": {**common, "verify_cmd": "  ", "agy_session_dir": ""}},
            {"slice_id": "override", "spec": {**common, "verify_cmd": explicit, "agy_session_dir": session}},
        ]
        result = engine.work(self.repo, branch="delivery", goal="Parallel work", slices=slices, head_start_sec=0,
                             default_verify_cmd=default, agy_session_dir=session)
        self.assertTrue(result["ok"], result)
        self.assertEqual([row["slice_id"] for row in result["results"]], ["flat", "nested", "override"])
        self.assertEqual(result["changed_files"], ["src/flat.txt", "src/nested.txt", "src/override.txt"])
        self.assertEqual(result["assumptions"], ["flat", "nested", "override"])
        self.assertEqual(result["coordinator_wakeups"], 3)
        self.assertGreaterEqual(result["batch_wall_ms"], result["critical_path_ms"])
        self.assertGreater(result["parallel_speedup_ratio"], 0)
        self.assertEqual(slices[1]["spec"]["verify_cmd"], "  ")

    def test_work_rejects_slice_overrides_of_the_batch_session(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        spec = {"intent": "Write a file", "agy_session_dir": str(self.root / "override")}
        for item in ({"slice_id": "flat", **spec}, {"slice_id": "nested", "spec": spec}):
            with self.subTest(slice_id=item["slice_id"]), self.assertRaises(BbxError) as caught:
                engine.work(self.repo, branch="delivery", goal="Work", slices=[item],
                            agy_session_dir=str(self.root / "coordinator"))
            self.assertEqual((caught.exception.phase, caught.exception.code), ("spec", "BAD_SLICE_SPEC"))
        self.assertFalse(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(engine.status(self.repo)["runs"], [])

    def test_work_rejects_multislice_race_before_initializing(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        with self.assertRaises(BbxError) as err:
            engine.work(self.repo, branch="delivery", goal="Race", slices=[{"slice_id": "a"}, {"slice_id": "b"}],
                        race=2)
        self.assertEqual((err.exception.phase, err.exception.code, err.exception.exit_code),
                         ("work", "INVALID_RACE_MODE", 2))
        self.assertIsNone(_git.ref_oid(self.repo, "refs/heads/feat/delivery"))

    def test_work_lands_single_slice_race_winner(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        result = engine.work(
            self.repo, branch="delivery", goal="Race", race=2, default_verify_cmd="test -f base.txt",
            slices=[{"slice_id": "race", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}],
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["results"][0]["race_candidates"]), 2)
        self.assertEqual(result["changed_files"], ["src/race.txt"])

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

    def test_auto_heal_escalates_effective_effort_and_keeps_session_and_commits(self):
        calls = []

        def worker(request):
            calls.append(request)
            wt = Path(request.cwd)
            if len(calls) == 1:
                self.commit(request)
                (wt / "scratch").touch()
            elif len(calls) == 2:
                (wt / "scratch").unlink()
            return TurnResult(True, 0, session_id=f"session-{len(calls)}" if request.session_id is None
                              else request.session_id, worker_state="completed", metrics={"effort": "high"})

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "heal")
        self.assertNotIn("effort", run["manifest"]["heal"])
        self.assertNotIn("effort", engine.update_spec(self.repo, "batch", "heal", patch={"effort": ""})["spec"])
        with self.assertRaises(BbxError):
            engine.update_spec(self.repo, "batch", "heal", patch={"effort": "invalid"})
        engine.update_spec(self.repo, "batch", "heal", patch={"effort": "medium"})
        result = engine.run_slice(self.repo, "batch", "heal", max_attempts=2)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["auto_healed"])
        self.assertEqual([call.effort for call in calls], ["medium", "xhigh"])
        self.assertEqual(calls[1].session_id, "session-1")
        findings = json.loads(parsed_prompt(calls[1])["findings"])
        self.assertEqual((findings["reason"], findings["round_id"]), ("CLONE_DIRTY", "r1"))
        self.assertEqual(result["delta_commits"], [])
        self.assertEqual(len(result["full_commits"]), 1)
        self.assertTrue(engine.run_slice(self.repo, "batch", "heal", findings="Recheck the commit")["ok"])
        self.assertEqual(calls[2].session_id, "session-1")
        self.assertTrue(engine.run_slice(self.repo, "batch", "heal", findings="Fresh review",
                                         fresh_session=True)["ok"])
        self.assertIsNone(calls[3].session_id)

    def test_race_protects_verifier_cancels_losers_and_recovers_adoption(self):
        barrier = Barrier(3, timeout=12)
        callbacks = []
        original_head = None

        def worker(request):
            if request.cancel_check is None:
                self.commit(request, destination="src/original.txt")
                return TurnResult(True, 0, session_id="original-session", worker_state="completed")
            wt = Path(request.cwd)
            index = int(wt.name.split("-")[1])
            callbacks.append(index)
            self.assertIsNone(request.session_id)
            self.assertEqual(parsed_prompt(request)["expected_head_sha"], original_head)
            barrier.wait()
            if index == 1:
                self.commit(request)
                return TurnResult(True, 0, session_id="temporary-session", worker_state="completed")
            deadline = monotonic() + 12
            while not request.cancel_check() and monotonic() < deadline:
                sleep(0.01)
            self.assertTrue(request.cancel_check())
            self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "racer")), original_head)
            return TurnResult(False, 75, reason="CANCELLED")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "racer", command_line="python3 tests/check.py")
        wt = Path(run["slices"]["racer"]["wt_real"])
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "racer", race=3)
        self.assertEqual(err.exception.code, "UNPROTECTED_VERIFY_TARGET")
        self.assertEqual(callbacks, [])
        self.assertEqual(engine.status(self.repo, "batch")["run"]["slices"]["racer"]["rounds"], [])
        engine.update_spec(self.repo, "batch", "racer", patch={
            "verify_cmd": "test -f base.txt && test ! -e tests/check.py",
            "scope": {"allowed": ["src/**"], "protected": ["tests/**"]},
        })
        original = engine.run_slice(self.repo, "batch", "racer")
        self.assertTrue(original["ok"], original)
        original_head = original["head_sha"]
        rename = Path.rename

        def interrupted(source, target):
            if target == wt and source.name.startswith(".race-"):
                raise KeyboardInterrupt
            return rename(source, target)

        with patch.object(Path, "rename", interrupted), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "racer", race=3, auto_stage=True)
        pending = engine.status(self.repo, "batch")["run"]["slices"]["racer"]["pending_race"]
        self.assertTrue(Path(pending["backup_dir"]).is_dir())
        self.assertFalse(wt.exists())
        recovered = engine.run_slice(self.repo, "batch", "racer", race=3)
        self.assertTrue(recovered["staged"], recovered)
        self.assertEqual(recovered["race_winner"], 1)
        self.assertEqual([row["reason"] for row in recovered["race_candidates"]], ["", "CANCELLED", "CANCELLED"])
        self.assertEqual(sorted(callbacks), [1, 2, 3])
        self.assertTrue(wt.is_dir())
        self.assertTrue((wt / "src/original.txt").is_file())
        self.assertEqual(recovered["full_commits"][0], original_head)
        self.assertEqual(list(wt.parent.glob(".race-*")), [])
        item = engine.status(self.repo, "batch")["run"]["slices"]["racer"]
        self.assertIsNone(item["pending_race"])
        self.assertIsNone(item["session_id"])

    def test_race_all_blocked_reports_no_reverify_candidate(self):
        def worker(request):
            self.commit(request)
            return TurnResult(True, 0, worker_state="blocked")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "racer")
        wt = Path(run["slices"]["racer"]["wt_real"])
        result = engine.run_slice(self.repo, "batch", "racer", race=2)
        self.assertEqual(result["reason"], "RACE_NO_WINNER")
        self.assertIn("No race candidate is available for reverify", result["hint"])
        self.assertEqual([row["reason"] for row in result["race_candidates"]], ["WORKER_NOT_COMPLETED"] * 2)
        self.assertEqual(list(wt.parent.glob(".race-*")), [])
        self.assertEqual(_git.head(wt), self.base)
        self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref("batch", "racer")))
        engine.update_spec(self.repo, "batch", "racer", patch={"verify_cmd": "test -f src/racer.txt"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "racer")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

    def test_run_batch_head_start_is_bounded_and_scorecard_preserves_slice_errors(self):
        first = Event()
        siblings = Barrier(2, timeout=12)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "head":
                if first.is_set():
                    return complete()
                self.commit(request)
                first.set()
                return TurnResult(True, 0, session_id="head-session", worker_state="completed")
            self.assertTrue(first.is_set())
            siblings.wait()
            if sid == "breaker":
                return TurnResult(False, 75, reason="TURN_LOOP_BREAKER")
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "head", "broken", "breaker", "sibling")
        engine.update_spec(self.repo, "batch", "broken", patch={"verify_cmd": ""})
        with self.verifier(side_effect=[5, 0, 0]):
            result = engine.run_batch(self.repo, "batch", head_start_sec=30, auto_stage=True)
        self.assertFalse(result["ok"])
        self.assertEqual([row["slice_id"] for row in result["results"]], ["head", "broken", "breaker", "sibling"])
        self.assertEqual([row["reason"] for row in result["results"]],
                         ["", "SPEC_INCOMPLETE", "TURN_LOOP_BREAKER", ""])
        self.assertEqual(result["loop_breakers_tripped"], 1)
        self.assertEqual(result["auto_healed_slices"], 1)
        self.assertEqual(result["coordinator_wakeups"], 5)
        self.assertGreaterEqual(result["batch_wall_ms"], result["critical_path_ms"])
        self.assertLess(result["batch_wall_ms"], 30000)
        self.assertGreater(result["parallel_speedup_ratio"], 0)


if __name__ == "__main__":
    unittest.main()
