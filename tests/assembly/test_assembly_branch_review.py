"""Branch goals, standalone work, and review receipt validation."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from threading import Barrier
from unittest.mock import patch

from assembly.container import build_runtime
from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fake_codex_server import commit_file
from tests.assembly.fixtures import init_repo


class AssemblyBranchReviewTests(_assembly_test_base.AssemblyTestBase):
    def test_goal_only_batch_review_and_upsert_enforce_latest_protection(self) -> None:
        repo = self.tmp / "goal-only"
        init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch = "feat/batch-goal"
        args = (str(repo), "--branch", branch)
        goal = "Deliver the two batch outputs"
        gate = "test -s one.txt && test -s two.txt"
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        initial = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate, "--protect", "README.md")
        slices = [{"slice_id": sid, "scope": {"allowed": [f"{sid}.txt"]}} for sid in ("one", "two")]
        envelopes = []
        workers_ready = Barrier(len(slices))

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            envelopes.append(envelope)
            self.assertEqual(envelope["goal"], goal)
            self.assertNotIn("plan", envelope)
            cwd = Path(request.cwd)
            if request.sandbox == "worktree":
                workers_ready.wait(timeout=10)
                self.assertNotIn("intent", envelope)
                self.assertEqual(envelope["verify_cmd"], "true")
                self.assertEqual(envelope["scope"]["protected"], ["README.md"])
                filename = envelope["slice_id"] + ".txt"
                (cwd / filename).write_text(filename + "\n", encoding="utf-8")
                commit_file(cwd, filename, envelope["slice_id"])
                return TurnResult(True, 0, worker_state="completed")
            subprocess.run(["sh", "-c", envelope["gate"]], cwd=cwd, check=True)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            work = self._local_bbx(rt, "work", *args, "--slices", json.dumps(slices),
                                   "--verify-cmd", "true", "--head-start-sec", "0")
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual(first["verdict"], "PASS")
            updated = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate,
                                      "--protect", "README.md,frozen.txt")
            self.assertEqual(updated["instance_id"], initial["instance_id"])
            self.assertEqual(updated["contract_version"], initial["contract_version"] + 1)
            result = self._local_bbx(rt, "review", *args)
            self.assertEqual(result["round"], 2)
            self.assertEqual(envelopes[-1]["protect"], ["README.md", "frozen.txt"])
        self.assertEqual(sorted(envelope["slice_id"] for envelope in envelopes if "slice_id" in envelope), ["one", "two"])
        self.assertEqual(envelopes[-1]["prior_review"], first["out"])

        leader = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md,hold.txt]"
        for tool, operands, expected in (
            ("edit_file", {"path": "frozen.txt"}, "deny"),
            ("run_command", {"commandLine": "git add frozen.txt"}, "deny"),
            ("bbx_work", {"repo": str(repo), "branch": branch, "verify_cmd": "true"}, "deny"),
            ("bbx_work", {"repo": str(repo), "branch": branch, "verify_cmd": "true", "protect": ["hold.txt"]}, "allow"),
            ("bbx_update_spec", {"repo": str(repo), "run_id": work["run_id"], "slice_id": "one", "patch": {
                "scope": {"allowed": ["one.txt"], "protected": ["README.md", "hold.txt"]},
            }}, "deny"),
        ):
            with self.subTest(tool=tool, operands=operands):
                code, out = self._local_hook(rt, "PreToolUse", json.dumps({
                    "cwd": updated["child_wt"], "lastUserInput": leader, "toolCall": {"name": tool, "args": operands},
                }))
                self.assertEqual(code, 0, out)
                self.assertEqual(json.loads(out)["decision"], expected, out)

    def test_standalone_work_review_export_and_invalid_review_receipt(self) -> None:
        repo = self.tmp / "standalone"
        self.init_repo(repo)
        plan = self.tmp / "plan.md"
        plan.write_text("Deliver standalone.txt.\n", encoding="utf-8")
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        args = (str(repo), "--branch", "feat/standalone")
        gate = "test -s standalone.txt"
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        code, work = self._run_bbx("work", *args, "--intent", "SLICE_TARGET=standalone.txt", "--plan", str(plan),
                                   "--protect", "README.md", "--verify-cmd", gate)
        self.assertEqual(code, 0, work)
        child = Path(work["child_wt"])
        self.assertEqual(self._local_bbx(rt, "review", *args, "--gate", gate, "--focus", "Review standalone",
                                        "--out", str(child / "review.json"), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertFalse((child / "review.json").exists())
        template = child / "README.md"
        self.assertEqual(self._local_bbx(rt, "exec", str(child), "--prompt-text", "Inspect",
                                        "--instructions", str(template), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertEqual(self._local_bbx(rt, "update-spec", str(repo), work["run_id"], "s1",
                                        "--patch", '{"verify_cmd":"cat ~/.netrc"}', expected_code=2)["code"],
                         "VERIFY_CMD_DISALLOWED")
        export = self.tmp / "out" / "review.json"
        review_args = ("review", *args, "--gate", gate, "--protect", "README.md", "--out", str(export))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text='{"intent_aligned":true}')):
            denied = self._local_bbx(rt, *review_args, "--focus", "Review standalone", expected_code=1)
        self.assertEqual(denied["code"], "INVALID_REVIEW_REPORT")
        self.assertFalse(export.exists())
        [status] = self._local_bbx(rt, "status", str(repo))["branches"]
        self.assertFalse(status["configured"])
        self.assertEqual(status["review_status"], "UNREVIEWED")
        self.assertIsNone(status["latest_review"])

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            self.assertEqual(envelope["plan"], str(plan))
            self.assertEqual(envelope["gate"], gate)
            self.assertEqual(envelope["protect"], ["README.md"])
            self.assertNotIn("goal", envelope)
            self.assertNotIn("prior_review", envelope)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            accepted = self._local_bbx(rt, *review_args, "--plan", str(plan))
        self.assertEqual((accepted["round"], accepted["verdict"], accepted["out"]), (1, "PASS", str(export)))
        self.assertEqual(Path(accepted["out_path"]).read_bytes(), export.read_bytes())
