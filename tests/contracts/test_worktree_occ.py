"""Core worker dispatch, commit hooks, scope, and continuation contracts."""

import json
from pathlib import Path
import shlex
from threading import Barrier
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _clones, _delivery, _git
from boxes.worktree_occ.hooks.rules import check_path
from contracts.runner_contract import (
    AUTO_ESCALATE_MAX_EFFORT, DEFAULT_WORKER_EFFORT, WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult,
)
from contracts.worktree_contract import WORK_VERIFY_PASS_TAIL_CHARS
from tests.contracts._occ_test_base import OccTestBase, command, complete, message, parsed_prompt
from vocab import BbxError


class WorktreeOccExam(OccTestBase):
    def test_batch_init_creates_worker_clones_concurrently(self):
        create = _clones.create_worker
        started = Barrier(2, timeout=5)

        def create_together(*args):
            started.wait()
            return create(*args)

        engine = WorktreeOccEngine(lambda request: complete())
        with patch.object(_clones, "create_worker", side_effect=create_together) as clone:
            run = self.init(engine, "first", "second")
            self.assertEqual(clone.call_count, 2)
        for item in run["slices"].values():
            self.assertTrue(item["ready"])
            self.assertEqual(_git.head(item["wt_real"]), run["base_sha"])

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
        self.assertFalse(result["staged"])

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
        common = {"intent": "Write a file", "scope": {"allowed": ["src/**"]}}

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            expected = (explicit if sid == "override" else default, session)
            self.assertEqual((payload["verify_cmd"], payload["agy_session_dir"]), expected)
            self.assertEqual(payload["intent"], common["intent"])
            barrier.wait()
            self.commit(request)
            return TurnResult(True, 0, worker_state="completed", assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        slices = [
            {"slice_id": "flat", **common},
            {"slice_id": "nested", "spec": {**common, "verify_cmd": "  ", "agy_session_dir": ""}},
            {"slice_id": "override", "spec": {**common, "verify_cmd": explicit, "agy_session_dir": session}},
        ]
        result = engine.work(self.repo, branch="delivery", goal="Parallel work", slices=slices,
                             default_verify_cmd=default, agy_session_dir=session)
        self.assertTrue(result["ok"], result)
        self.assertEqual([row["slice_id"] for row in result["results"]], ["flat", "nested", "override"])
        self.assertEqual(result["changed_files"], ["src/flat.txt", "src/nested.txt", "src/override.txt"])
        self.assertEqual(result["assumptions"], ["flat", "nested", "override"])
        self.assertEqual(result["coordinator_wakeups"], 4)
        self.assertGreaterEqual(result["batch_wall_ms"], result["critical_path_ms"])
        self.assertGreater(result["parallel_speedup_ratio"], 0)
        self.assertEqual(slices[1]["spec"]["verify_cmd"], "  ")

    def test_work_rejects_slice_overrides_of_the_batch_session(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        spec = {"intent": "Write a file", "agy_session_dir": str(self.root / "override")}
        for item in ({"slice_id": "flat", **spec}, {"slice_id": "nested", "spec": spec}):
            with self.subTest(slice_id=item["slice_id"]), self.assertRaises(BbxError) as caught:
                engine.work(self.repo, branch="delivery", goal="Work", slices=[item],
                            agy_session_dir=str(self.root / "coordinator"))
            self.assertEqual((caught.exception.phase, caught.exception.code), ("spec", "BAD_SLICE_SPEC"))
        self.assertFalse(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(engine.status(self.repo)["runs"], [])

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
                              else request.session_id, worker_state="completed", metrics={"effort": "medium"})

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "heal")
        self.assertNotIn("effort", run["manifest"]["heal"])
        self.assertNotIn("effort", engine.update_spec(self.repo, "batch", "heal", patch={"effort": ""})["spec"])
        for bad in ("invalid", "xhigh", "max"):
            with self.subTest(bad=bad), self.assertRaises(BbxError):
                engine.update_spec(self.repo, "batch", "heal", patch={"effort": bad})
        engine.update_spec(self.repo, "batch", "heal", patch={"effort": "low"})
        result = engine.run_slice(self.repo, "batch", "heal", max_attempts=2)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["auto_healed"])
        self.assertEqual([call.effort for call in calls], ["low", AUTO_ESCALATE_MAX_EFFORT])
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

    def test_worker_effort_defaults_to_contract_and_caps_auto_escalation(self):
        calls = []

        def worker(request):
            calls.append(request)
            wt = Path(request.cwd)
            if len(calls) == 1:
                self.commit(request)
                (wt / "scratch").touch()
                return TurnResult(True, 0, session_id="s-cap", worker_state="completed", metrics={"effort": "xhigh"})
            (wt / "scratch").unlink()
            return TurnResult(True, 0, session_id=request.session_id, worker_state="completed",
                              metrics={"effort": request.effort})

        engine = WorktreeOccEngine(worker)
        self.init(engine, "cap")
        result = engine.run_slice(self.repo, "batch", "cap", max_attempts=2)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["auto_healed"])
        self.assertEqual([call.effort for call in calls], [DEFAULT_WORKER_EFFORT, AUTO_ESCALATE_MAX_EFFORT])
        for bad in ("xhigh", "max"):
            with self.subTest(bad=bad), self.assertRaises(BbxError) as caught:
                engine.run_slice(self.repo, "batch", "cap", effort=bad)
            self.assertEqual((caught.exception.phase, caught.exception.code), ("run", "INVALID_EFFORT"))

    def test_legacy_persisted_xhigh_spec_fails_cleanly_before_start_and_allows_reverify(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "legacy")
        first = engine.run_slice(self.repo, "batch", "legacy")
        self.assertTrue(first["ok"], first)
        # Simulate a legacy persisted run spec containing retired worker effort "xhigh".
        _, state = _git.repository(self.repo)
        persisted = state.run("batch")
        persisted["slices"]["legacy"]["spec"]["effort"] = "xhigh"
        state.save_run(persisted)

        # Running a new worker turn fails before creating a started round (no ROUND_INTERRUPTED).
        with self.assertRaises(BbxError) as caught:
            engine.run_slice(self.repo, "batch", "legacy")
        self.assertEqual((caught.exception.phase, caught.exception.code), ("run", "INVALID_EFFORT"))
        self.assertEqual(len(state.run("batch")["slices"]["legacy"]["rounds"]), 1)

        # Reverify skips worker effort resolution and succeeds on the legacy slice.
        reverified = engine.reverify_slice(self.repo, "batch", "legacy", auto_stage=False)
        self.assertTrue(reverified["ok"], reverified)

        # After clearing/updating effort, normal slice execution continues cleanly.
        engine.update_spec(self.repo, "batch", "legacy", patch={"effort": ""})
        resumed = engine.run_slice(self.repo, "batch", "legacy", findings="Recheck", auto_stage=True)
        self.assertTrue(resumed["ok"], resumed)
        self.assertTrue(resumed["staged"])

    def test_interrupted_round_can_continue_committed_progress(self):
        head = None

        def worker(request):
            nonlocal head
            payload = parsed_prompt(request)
            if payload["round_id"] == "r1":
                self.commit(request)
                head = _git.head(request.cwd)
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


if __name__ == "__main__":
    unittest.main()
