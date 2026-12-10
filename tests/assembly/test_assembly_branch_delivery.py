"""Branch delivery, review repair, merge cleanup, and exec receipts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from stat import S_IMODE
from unittest.mock import patch

from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fake_codex_server import commit_file
from tests.assembly.fixtures import commit, git


class AssemblyBranchDeliveryTests(_assembly_test_base.RuntimeTestBase):
    def test_branch_plan_work_review_repair_sync_and_cleanup(self) -> None:
        repo = self.tmp / "delivery"
        base = self.init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        session = self.home / ".gemini/antigravity/brain/delivery"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_text("Deliver feature.txt with a checked result.\n", encoding="utf-8")
        rt = self.runtime
        args = (str(repo), "--branch", "feat/delivery")
        gate = "test -s feature.txt"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        branch = self._local_bbx(rt, "branch", *args, "--plan", str(plan), "--gate", gate,
                                 "--protect", '["README.md"]')
        child = Path(branch["child_wt"])
        self.assertEqual(branch["contract"]["agy_session_dir"], str(session))
        self.assertEqual(branch["contract"]["plan"], str(plan))
        payloads = []

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            cwd = Path(request.cwd)
            payloads.append(envelope)
            self.assertEqual(envelope["plan"], str(plan))
            self.assertNotIn("goal", envelope)
            if request.sandbox == "worktree":
                self.assertNotIn("gate", envelope)
                self.assertEqual(envelope["verify_cmd"], gate)
                prior = envelope.get("prior_review")
                text = "fixed" if prior else "draft"
                if prior:
                    self.assertEqual(json.loads(Path(prior).read_bytes())["verdict"], "ISSUES_FOUND")
                (cwd / "feature.txt").write_text(text + "\n", encoding="utf-8")
                commit_file(cwd, "feature.txt", envelope["slice_id"])
                return TurnResult(True, 0, worker_state="completed")
            self.assertEqual(request.sandbox, "cow")
            self.assertNotEqual(cwd, child)
            self.assertEqual(git(cwd, "rev-parse", "HEAD").stdout.strip(), envelope["head_sha"])
            self.assertEqual(git(cwd, "rev-parse", "refs/heads/main").stdout.strip(), envelope["main_base_sha"])
            self.assertIn("1 file changed", envelope["diff_stat"])
            self.assertEqual(envelope["gate"], gate)
            self.assertEqual(envelope["gate_verified"], {"ok": True, "command": gate, "exit_code": 0})
            self.assertIn("strictly read-only", request.instructions)
            self.assertIn("verdict", request.output_schema["required"])
            verdict = "PASS" if (cwd / "feature.txt").read_text().strip() == "fixed" else "ISSUES_FOUND"
            return TurnResult(True, 0, raw_text=json.dumps({"verdict": verdict, "intent_aligned": True}))

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            initial = self._local_bbx(rt, "work", *args, "--verify-cmd", gate)
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual((first["verdict"], first["round"], first["repo_head_sha"], first["main_base_sha"]),
                             ("ISSUES_FOUND", 1, initial["head_sha"], base))
            report = session / "scratch" / "bbx-reviews" / branch["instance_id"] / "r1.json"
            self.assertEqual(first["out"], str(report))
            self.assertEqual(S_IMODE(report.stat().st_mode), 0o400)
            fixed = self._local_bbx(rt, "work", *args, "--verify-cmd", gate)
            second = self._local_bbx(rt, "review", *args)
            self.assertEqual((second["verdict"], second["round"], second["repo_head_sha"]), ("PASS", 2, fixed["head_sha"]))
            self.assertEqual(payloads[2]["prior_review"], str(report))
            self.assertEqual(payloads[3]["prior_review"], str(report))

            (repo / "upstream.txt").write_text("upstream\n", encoding="utf-8")
            git(repo, "add", "upstream.txt")
            main = commit(repo, "-m", "Advance main")
            [status] = self._local_bbx(rt, "status", str(repo))["branches"]
            self.assertEqual(status["review_status"], "MAIN_DRIFTED")
            git(child, "merge", "--no-edit", "main")
            third = self._local_bbx(rt, "review", *args)
            self.assertEqual((third["verdict"], third["round"], third["main_base_sha"]), ("PASS", 3, main))
            self.assertEqual(third["repo_head_sha"], git(child, "rev-parse", "HEAD").stdout.strip())
            self.assertTrue(third["skipped_llm"])
            self.assertTrue(third["gate_only_refresh"])
            self.assertEqual(len(payloads), 4)

        merged = self._local_bbx(rt, "merge-main", str(repo), "feat/delivery", third["repo_head_sha"], "--cleanup")
        self.assertTrue(merged["ok"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), third["repo_head_sha"])
        self.assertFalse(child.exists())
        self.assertEqual(self._local_bbx(rt, "status", str(repo))["branches"], [])
        self.assertEqual(sorted(path.name for path in report.parent.glob("r*.json")), ["r1.json", "r2.json", "r3.json"])

    def test_exec_and_review_exports_cannot_replace_an_archived_report(self) -> None:
        repo = self.tmp / "archive"
        self.init_repo(repo)
        rt = self.runtime
        branch_args = (str(repo), "--branch", "feat/archive")
        self._local_bbx(rt, "branch", *branch_args, "--goal", "Deliver", "--gate", "true")
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(
            True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}',
        )) as run:
            record = self._local_bbx(rt, "review", *branch_args)
            archive = Path(record["out_path"])
            report = archive.read_bytes()
            alias = self.tmp / "reports"
            alias.symlink_to(archive.parent.parent, target_is_directory=True)
            for output in (archive, alias / archive.parent.name / archive.name):
                with self.subTest(output=output):
                    for args in (("exec", str(repo), "--prompt-text", "Export"), ("review", *branch_args)):
                        result = self._local_bbx(rt, *args, "--out", str(output), expected_code=2)
                        self.assertEqual(result["code"], "HOST_PATH_DISALLOWED")
            run.assert_called_once()
            self.assertEqual(archive.read_bytes(), report)


class AssemblyExecTests(_assembly_test_base.RuntimeTestBase):
    def test_exec_receipt_anchors_the_checkout_and_writes_output_safely(self) -> None:
        repo = self.tmp / "audit"
        main_sha = self.init_repo(repo)
        child = self.tmp / "audit-child"
        git(repo, "worktree", "add", "-b", "feat/audit", str(child))
        expected = commit(child, "--allow-empty", "-m", "feat: audit target")
        self.assertNotEqual(expected, main_sha)
        out = self.tmp / "reports" / "audit.txt"
        rt = self.runtime
        for sandbox in ("readonly", "cow"):
            turn = TurnResult(True, 0, raw_text=f"Review from {sandbox}")
            with self.subTest(sandbox=sandbox), patch.object(rt.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(
                    rt, "exec", str(child), "--prompt-text", "Review", "--sandbox", sandbox, "--out", str(out),
                )
                self.assertEqual(receipt["repo_head_sha"], expected)
                self.assertEqual(receipt["out"], str(out))
                self.assertEqual(receipt["raw_text"], turn.raw_text)
                self.assertTrue(out.is_file())
                self.assertEqual(out.read_text(encoding="utf-8"), turn.raw_text)
                self.assertEqual(list(out.parent.iterdir()), [out])

        target = self.tmp / "untouched.txt"
        target.write_text("original", encoding="utf-8")
        out.unlink()
        out.symlink_to(target)
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text="Review")):
            receipt = self._local_bbx(
                rt, "exec", str(child), "--prompt-text", "Review", "--out", str(out), expected_code=1,
            )
        self.assertEqual(receipt["code"], "OUTPUT_WRITE_FAILED", receipt)
        self.assertTrue(out.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_exec_receipt_flags_readonly_head_drift_and_keeps_cow_pinned(self) -> None:
        repo = self.tmp / "drift"
        self.init_repo(repo)
        rt = self.runtime

        def advance_during_turn(request: TurnRequest) -> TurnResult:
            git(repo, "commit", "--allow-empty", "-m", "Concurrent change")
            return TurnResult(True, 0, raw_text=git(Path(request.cwd), "rev-parse", "HEAD").stdout.strip())

        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                before = git(repo, "rev-parse", "HEAD").stdout.strip()
                with patch.object(rt.runner, "run_turn", side_effect=advance_during_turn):
                    receipt = self._local_bbx(rt, "exec", str(repo), "--prompt-text", "Review", "--sandbox", sandbox)
                after = git(repo, "rev-parse", "HEAD").stdout.strip()
                self.assertNotEqual(after, before)
                if sandbox == "readonly":
                    self.assertEqual(receipt["raw_text"], after)
                    self.assertIsNone(receipt["repo_head_sha"])
                    self.assertIs(receipt["head_drifted"], True)
                else:
                    self.assertEqual(receipt["raw_text"], before)
                    self.assertEqual(receipt["repo_head_sha"], before)
                    self.assertFalse(receipt.get("head_drifted"))
