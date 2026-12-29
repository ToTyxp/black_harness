"""Single-turn and single-worker smoke tests through the runtime snapshot."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from contracts.ports.runner_contract import TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git, ledger_rows


class AssemblySmokeTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_exec_multi_agent_and_loop_breaker(self) -> None:
        repo = self.tmp / "exec"
        self.init_repo(repo)
        prompt = self.tmp / "prompt"
        prompt.write_text("Read the repository.", encoding="utf-8")
        code, result = self._run_bbx("exec", str(repo), "--prompt", str(prompt), "--sandbox", "readonly", "--multi-agent")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["metrics"]["subagent_spawns"], 1)
        self.assertEqual(result["metrics"]["last_tool_kind"], "collabAgentToolCall")
        prompt.write_text("REPEATED_FAILURES", encoding="utf-8")
        code, result = self._run_bbx("exec", str(repo), "--prompt", str(prompt))
        self.assertEqual((code, result["reason"]), (1, "turn_loop_breaker"))
        rows = ledger_rows(self.log_dir)
        event = next(row for row in rows if row["event_id"] == result["preflight_event_id"])
        self.assertEqual(event["anomaly_type"], "TURN_LOOP_BREAKER")
        self.assertEqual(event["metrics"]["step_count"], 4)

    def test_expect_round_rejects_non_ascii_digits(self) -> None:
        repo = self.tmp / "round"
        self.init_repo(repo)
        for command in ("run", "reverify"):
            for value in ("²", "r²", "１", "r١"):
                with self.subTest(command=command, value=value):
                    result = self._local_bbx(self.runtime, command, str(repo), "run1", "s1",
                                             "--expect-round", value, expected_code=2)
                    self.assertEqual(result["code"], "INVALID_EXPECT_ROUND")

    def test_consult_initial_head_failure(self) -> None:
        repo = self.tmp / "unborn"
        self.init_repo(repo)
        git(repo, "symbolic-ref", "HEAD", "refs/heads/unborn")
        with patch.object(self.runtime.runner, "run_turn") as runner:
            result = self._local_bbx(self.runtime, "consult", str(repo), "--prompt-text", "Read", expected_code=2)
        runner.assert_not_called()
        self.assertEqual((result["phase"], result["code"]), ("consult", "REPO_HEAD_UNAVAILABLE"))

    def test_post_turn_head_failure_preserves_text_and_separate_events(self) -> None:
        text = "完整正文\n"
        for command in ("exec", "consult"):
            with self.subTest(command=command):
                repo = self.tmp / command
                self.init_repo(repo)
                out = self.tmp / "answer.md"
                out.write_text("previous", encoding="utf-8")
                options = ("--out", str(out)) if command == "exec" else ()

                def finish(request):
                    git(repo, "symbolic-ref", "HEAD", "refs/heads/unborn")
                    return TurnResult(True, 0, raw_text=text, metrics={"step_count": 3})

                with patch.object(self.runtime.runner, "run_turn", side_effect=finish):
                    result = self._local_bbx(self.runtime, command, str(repo), "--prompt-text", "Read",
                                             *options, expected_code=2)
                self.assertFalse(result["ok"])
                self.assertEqual((result["phase"], result["code"]), (command, "REPO_HEAD_UNAVAILABLE"))
                self.assertEqual(result["exit_code"], 2)
                self.assertIsNone(result["repo_head_sha"])
                self.assertIsNone(result["out"])
                self.assertEqual(result["raw_text"], text)
                self.assertEqual(result["partial_output_bytes"], len(text.encode("utf-8")))
                self.assertEqual(Path(result["partial_out"]).read_text(encoding="utf-8"), text)
                self.assertEqual(out.read_text(encoding="utf-8"), "previous")
                if command == "exec":
                    self.assertEqual(Path(result["partial_out"]), out.with_suffix(".md.partial"))
                rows = ledger_rows(self.log_dir)
                completed = [row for row in rows if row["action"] == "turn_complete"]
                rejected = [row for row in rows if row["action"] == "cli_rejected"]
                expected = 1 if command == "exec" else 2
                self.assertEqual((len(completed), len(rejected)), (expected, expected))
                self.assertEqual(completed[-1]["metrics"]["step_count"], 3)
                self.assertEqual(rejected[-1]["event_id"], result["preflight_event_id"])
                self.assertEqual(rejected[-1]["exit_code"], 2)

    def test_exec_reports_committed_output_when_partial_cleanup_fails(self) -> None:
        repo = self.tmp / "cleanup"
        self.init_repo(repo)
        out = self.tmp / "answer.md"
        partial = self.tmp / "answer.md.partial"
        partial.mkdir()
        unrelated = partial / "keep"
        unrelated.write_bytes(b"keep")
        with patch.object(self.runtime.runner, "run_turn", return_value=TurnResult(True, 0, raw_text="answer")):
            result = self._local_bbx(self.runtime, "exec", str(repo), "--prompt-text", "Read",
                                     "--out", str(out), expected_code=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "PARTIAL_CLEANUP_FAILED")
        self.assertIn(str(partial), result["error"])
        self.assertEqual(result["out"], str(out))
        self.assertEqual(out.read_bytes(), b"answer")
        self.assertEqual(unrelated.read_bytes(), b"keep")

    def test_submit_single_intent_and_agy_session(self) -> None:
        repo = self.tmp / "single"
        start = self.init_repo(repo)
        session = self.home / ".gemini/antigravity/brain/Plan_1"
        session.mkdir(parents=True)
        intent = "-SLICE_TARGET=README.md with 'single' and \"double\" quotes\nsecond line"
        code, submitted = self._run_bbx(
            "submit", str(repo), "--request-id", "single", "--allow", "README.md", "--branch", "feat/readme",
            f"--intent={intent}", "--verify-cmd", "test -s README.md", "--context-refs", "README.md, AGENTS.md",
            "--agy-session", session.name,
        )
        self.assertEqual(code, 0, submitted)
        [ticket] = submitted["tickets"]
        code, waited = self._run_bbx("wait", str(repo), "--branch", "feat/readme", "--timeout-sec", "30",
                                     "--lease-ids", ticket["lease_id"])
        self.assertEqual(code, 0, waited)
        self.assertEqual(waited["state"], "ABSORBED")
        changed = git(repo, "diff", "--name-only", start, waited["landed_oid"]).stdout.splitlines()
        self.assertEqual(changed, ["README.md"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)
        _, status = self._run_bbx("status", str(repo), submitted["run_id"], "s1")
        run = status["run"]
        spec = run["slices"]["s1"]["spec"]
        self.assertEqual((run["base_sha"], spec["intent"]), (start, intent))
        self.assertEqual(spec["scope"], {"allowed": ["README.md"], "protected": []})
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
        self.assertEqual(
            guidance,
            f"Primary-source plan artifacts and scratch/ reports explicitly referenced under {session} "
            "are strictly read-only; never modify them or read .system_generated/logs/.",
        )
        self.assertEqual(previous, instructions.read_text(encoding="utf-8"))

        alias = session.with_name("linked")
        alias.symlink_to(session, target_is_directory=True)
        for rejected in ("missing", alias.name, str(self.tmp), f"{session}/../{session.name}"):
            with self.subTest(rejected=rejected):
                code, result = self._run_bbx(
                    "exec", str(repo), "--prompt-text", "Read", "--agy-session", rejected,
                )
                self.assertEqual((code, result["code"]), (2, "AGY_SESSION_NOT_FOUND"))
