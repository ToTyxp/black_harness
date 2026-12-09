"""End-to-end work and exec tests through the runtime snapshot."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git, init_repo


class AssemblySmokeTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_exec_multi_agent_and_loop_breaker(self) -> None:
        repo = self.tmp / "exec"
        init_repo(repo)
        prompt = self.tmp / "prompt"
        prompt.write_text("Read the repository.", encoding="utf-8")
        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                code, result = self._run_bbx("exec", str(repo), "--prompt", str(prompt), "--sandbox", sandbox, "--multi-agent")
                self.assertEqual(code, 0, result)
                self.assertEqual(result["metrics"]["subagent_spawns"], 1)
                self.assertEqual(result["metrics"]["last_tool_kind"], "collabAgentToolCall")
        prompt.write_text("REPEATED_FAILURES", encoding="utf-8")
        code, result = self._run_bbx("exec", str(repo), "--prompt", str(prompt))
        self.assertEqual((code, result["reason"]), (1, "turn_loop_breaker"))
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == result["preflight_event_id"])
        self.assertEqual(event["anomaly_type"], "TURN_LOOP_BREAKER")
        self.assertEqual(event["metrics"]["step_count"], 4)

    def test_exec_receipt_anchors_the_checkout_and_writes_output_safely(self) -> None:
        repo = self.tmp / "audit"
        main_sha = init_repo(repo)
        child = self.tmp / "audit-child"
        git(repo, "worktree", "add", "-b", "feat/audit", str(child))
        git(child, "commit", "--allow-empty", "-m", "feat: audit target")
        expected = git(child, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(expected, main_sha)
        out = self.tmp / "reports" / "audit.txt"
        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                code, receipt = self._run_bbx(
                    "exec", str(child), "--prompt-text", "Review", "--sandbox", sandbox, "--out", str(out),
                )
                self.assertEqual(code, 0, receipt)
                self.assertEqual(receipt["repo_head_sha"], expected)
                self.assertEqual(receipt["out"], str(out))
                self.assertTrue(out.is_file())
                self.assertEqual(out.read_text(encoding="utf-8"), receipt["raw_text"] or receipt["summary"])
                self.assertEqual(list(out.parent.iterdir()), [out])

        target = self.tmp / "untouched.txt"
        target.write_text("original", encoding="utf-8")
        out.unlink()
        out.symlink_to(target)
        code, receipt = self._run_bbx("exec", str(child), "--prompt-text", "Review", "--out", str(out))
        self.assertEqual((code, receipt["code"]), (1, "OUTPUT_WRITE_FAILED"), receipt)
        self.assertTrue(out.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_exec_receipt_flags_readonly_head_drift_and_keeps_cow_pinned(self) -> None:
        repo = self.tmp / "drift"
        init_repo(repo)
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)

        def advance_during_turn(request: TurnRequest) -> TurnResult:
            git(repo, "commit", "--allow-empty", "-m", "Concurrent change")
            return TurnResult(True, 0, raw_text=_git.head(Path(request.cwd)))

        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                before = _git.head(repo)
                with patch.object(rt.runner, "run_turn", side_effect=advance_during_turn):
                    with redirect_stdout(StringIO()) as stdout:
                        code = bbx_main(["exec", str(repo), "--prompt-text", "Review", "--sandbox", sandbox],
                                        container=rt)
                receipt = json.loads(stdout.getvalue())
                self.assertEqual(code, 0, receipt)
                after = _git.head(repo)
                self.assertNotEqual(after, before)
                if sandbox == "readonly":
                    self.assertEqual(receipt["raw_text"], after)
                    self.assertIsNone(receipt["repo_head_sha"])
                    self.assertIs(receipt["head_drifted"], True)
                else:
                    self.assertEqual(receipt["raw_text"], before)
                    self.assertEqual(receipt["repo_head_sha"], before)
                    self.assertFalse(receipt.get("head_drifted"))

    def test_work_single_intent_and_agy_session(self) -> None:
        repo = self.tmp / "single"
        start = init_repo(repo)
        session = self.home / ".gemini/antigravity/brain/Plan_1"
        session.mkdir(parents=True)
        intent = "-SLICE_TARGET=README.md with 'single' and \"double\" quotes\nsecond line"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/readme", f"--intent={intent}",
            "--verify-cmd", "test -s README.md", "--context-refs", "README.md, AGENTS.md",
            "--agy-session", session.name,
        )
        self.assertEqual(code, 0, work)
        self.assertEqual(work["base_sha"], start)
        self.assertEqual(work["changed_files"], ["README.md"])
        self.assertIn("README.md", work["diff_stat"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)
        _, status = self._run_bbx("status", str(repo), work["run_id"], "s1")
        run = status["run"]
        spec = run["slices"]["s1"]["spec"]
        self.assertEqual((run["goal"], spec["intent"]), (intent, intent))
        self.assertEqual(spec["scope"], {"allowed": ["**"], "protected": []})
        self.assertEqual(spec["context_refs"], ["README.md", "AGENTS.md"])
        self.assertEqual(spec["agy_session_dir"], str(session))

        instructions = self.tmp / "instructions.txt"
        instructions.write_text("Keep the original instructions.", encoding="utf-8")
        code, executed = self._run_bbx(
            "exec", str(repo), "--prompt-text", "ECHO_INSTRUCTIONS",
            "--instructions", str(instructions), "--agy-session", str(session),
        )
        self.assertEqual(code, 0, executed)
        guidance, previous = executed["raw_text"].splitlines()
        for part in (str(session), "scratch/", "primary-source plan artifacts", "never modify"):
            self.assertIn(part, guidance)
        self.assertEqual(previous, instructions.read_text(encoding="utf-8"))

        alias = session.with_name("linked")
        alias.symlink_to(session, target_is_directory=True)
        for rejected in ("missing", alias.name, str(self.tmp), f"{session}/../{session.name}"):
            with self.subTest(rejected=rejected):
                code, result = self._run_bbx(
                    "exec", str(repo), "--prompt-text", "Read", "--agy-session", rejected,
                )
                self.assertEqual((code, result["code"]), (2, "AGY_SESSION_NOT_FOUND"))

    def test_slices_file_merges_protect_and_rejects_disallowed_verify_commands(self) -> None:
        repo = self.tmp / "file-batch"
        init_repo(repo)
        slices_file = self.tmp / "slices.json"
        flat = {"intent": "SLICE_TARGET=one.txt", "scope": {"allowed": ["one.txt"], "protected": ["one.md"]}}
        nested = {"intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"], "protected": ["two.md"]}}
        slices = [{"slice_id": "one", **flat}, {"slice_id": "two", "spec": nested}]
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/file", "--slices-file", str(slices_file),
            "--protect", "README.md,one.md,README.md", "--verify-cmd", "true", "--head-start-sec", "0",
        )
        self.assertEqual(code, 0, work)
        code, status = self._run_bbx("status", str(repo), work["run_id"])
        self.assertEqual(code, 0, status)
        self.assertEqual(
            [item["spec"]["scope"]["protected"] for item in status["run"]["slices"].values()],
            [["one.md", "README.md"], ["two.md", "README.md", "one.md"]],
        )

        denied = "git push"
        nested["verify_cmd"] = denied
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        for mode in (
            ("--slices-file", str(slices_file), "--verify-cmd", "true"),
            ("--slices", json.dumps([{**slices[0], "verify_cmd": " "}]), "--verify-cmd", denied),
            ("--intent", "SLICE_TARGET=one.txt", "--verify-cmd", denied),
        ):
            with self.subTest(mode=mode[0]):
                code, receipt = self._run_bbx("work", str(repo), "--branch", "feat/denied", *mode)
                self.assertEqual((code, receipt["code"]), (2, "VERIFY_CMD_DISALLOWED"), receipt)
        _, status = self._run_bbx("status", str(repo))
        self.assertEqual([run["run_id"] for run in status["runs"]], [work["run_id"]])
        self.assertNotEqual(git(repo, "show-ref", "--verify", "refs/heads/feat/denied", check=False).returncode, 0)

    def test_work_race_with_protected_path_and_shared_validation(self) -> None:
        repo = self.tmp / "race"
        init_repo(repo)
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/race", "--intent", "SLICE_TARGET=winner.txt RACE_WORKERS=2",
            "--verify-cmd", "test -s winner.txt", "--allow", "winner.txt,README.md",
            "--protect", '["README.md"]', "--race", "2",
        )
        self.assertEqual(code, 0, work)
        self.assertEqual(work["changed_files"], ["winner.txt"])
        [result] = work["results"]
        self.assertEqual(result["race_winner"], 1)
        self.assertEqual(len(result["race_candidates"]), 2)
        _, status = self._run_bbx("status", str(repo), work["run_id"], "s1")
        self.assertEqual(status["run"]["slices"]["s1"]["spec"]["scope"]["protected"], ["README.md"])

        slices = [{"slice_id": sid, "intent": "Write", "scope": {"allowed": ["winner.txt"]}}
                  for sid in ("a", "b")]
        for args, detail in (
            (("work", str(repo), "--branch", "feat/multi", "--slices", json.dumps(slices), "--race", "2"),
             "--race conflicts"),
            (("work", str(repo), "--branch", "feat/no-verifier", "--intent", "Write"), "requires --verify-cmd"),
            (("run", str(repo), "batch", "s1", "--race", "2", "--continue"), "conflicts with --continue"),
            (("update-spec", str(repo), "batch", "s1", "--patch", '{"scope":{"allowed":[]}}'),
             "requires both allowed and protected"),
        ):
            with self.subTest(args=args):
                code, failed = self._run_bbx(*args)
                self.assertEqual((code, failed["code"]), (2, "INVALID_ARGUMENTS"))
                self.assertIn(detail, failed["error"])
        code, failed = self._run_bbx(
            "update-spec", str(repo), "batch", "s1", "--patch", "-", stdin='{"scope":{"allowed":[]}}',
        )
        self.assertEqual((code, failed["code"]), (2, "INVALID_ARGUMENTS"))

    def test_snapshot_numeric_options_and_failed_batch_telemetry(self) -> None:
        repo = self.tmp / "invalid-and-failed"
        init_repo(repo)
        work = ("work", str(repo), "--branch", "feat/invalid", "--intent", "one", "--verify-cmd", "true")
        for args in (
            ("run", str(repo), "batch", "one", "--max-attempts", "0"),
            (*work, "--max-attempts", "-1"),
            (*work, "--max-attempts", "1.5"),
            (*work, "--head-start-sec", "-0.5"),
            (*work, "--head-start-sec", "nan"),
            (*work, "--head-start-sec", "inf"),
        ):
            with self.subTest(args=args):
                code, invalid = self._run_bbx(*args)
                self.assertEqual((code, invalid["phase"], invalid["code"]), (2, "cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "SLICE_TARGET=src/file.txt HEAL_VERIFY",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]
        code, batch = self._run_bbx(
            "work", str(repo), "--branch", "feat/failure", "--goal", "Fail verification",
            "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1",
        )
        self.assertEqual(code, 1, batch)
        first = batch["results"][0]
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual((event["exit_code"], event["anomaly_type"]), (1, "VERIFY_CMD_FAILED"))
        code, fresh = self._run_bbx("run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage")
        self.assertEqual(code, 0, fresh)
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])
