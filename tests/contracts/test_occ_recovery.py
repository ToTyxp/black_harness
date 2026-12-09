"""Worktree OCC contracts for dirty worktrees and retry."""

import json
from pathlib import Path
import shutil
import unittest

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt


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
        options = dict(branch="delivery", goal="Retry", slices=slices, head_start_sec=0,
                       default_verify_cmd="test -f base.txt")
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


if __name__ == "__main__":
    unittest.main()
