"""Snapshot hook decisions, receipt deduplication, and read-only pool polling."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from shlex import join
import subprocess
import textwrap
from unittest.mock import patch

from assembly.runtime_hook import main as hook_main
from boxes.fact_ledger import FactLedger
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION, MCP_OUTPUT_LIMIT_BYTES
from contracts.ports.runner_contract import PoolLiveSnapshot, ProbeSnapshot, TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git, ledger_rows
from tests.assembly._assembly_test_base import review_for_merge
from tests.contracts._occ_test_base import complete


class AssemblyHookTests(_assembly_test_base.AssemblyTestBase):
    def test_status_keeps_other_repository_and_session_private(self) -> None:
        turn = {"repo": "/private/other-repo", "repo_name": "other-repo",
                "session_id": "other-session", "step_count": 3}
        pool = PoolLiveSnapshot(running=True, active_turns=1, live_turns=(turn,))
        runner = self.runtime.runner
        with patch.object(runner, "read_pool_live_status", return_value=pool), \
                patch.object(runner, "probe", return_value=ProbeSnapshot(True, True, pool=pool)):
            for mode in ("--pool", "--probe", "--stats"):
                with self.subTest(mode=mode):
                    receipt = self._local_bbx(self.runtime, "status", mode)
                    self.assertEqual(receipt["pool"]["live_turns"][0]["step_count"], 3)
                    for private in (turn["repo"], turn["repo_name"], turn["session_id"]):
                        self.assertNotIn(private, json.dumps(receipt))
        with patch.object(runner, "probe", return_value=ProbeSnapshot(False, False, detail="offline")):
            failed = self._local_bbx(self.runtime, "status", "--stats", expected_code=1)
            self.assertIsNone(failed["pool"])
            self.assertEqual(failed["detail"], "offline")
            self.assertIn("ledger_stats", failed)
        self.assertEqual(turn["session_id"], "other-session")

    def test_turn_labels_and_session_are_local_to_each_invocation(self) -> None:
        repo = self.tmp / "turn-events"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/events")
        self._local_bbx(self.runtime, "branch", *common, "--goal", "Review", "--gate", "true")
        metrics = {"subagent_spawns": 2, "denial_rules": ["rule"], "approval_red": 1}
        turns = [TurnResult(False, 124, session_id="review-id", reason="turn_timeout", metrics=metrics),
                 TurnResult(True, 0, session_id="read-id", metrics=metrics)]
        with patch.object(self.runtime.runner, "run_turn", side_effect=turns):
            self._local_bbx(self.runtime, "review", *common, expected_code=124)
            self._local_bbx(self.runtime, "exec", str(repo), "--prompt-text", "Inspect")
        review, read = [row["metrics"] for row in ledger_rows(self.log_dir) if row["component"] == "codex_runner"]
        self.assertEqual(review, {**metrics, "branch": "feat/events", "session_id": "review-id"})
        self.assertEqual(read, {**metrics, "branch": "exec:readonly", "session_id": "read-id"})

    def test_status_rejects_observer_options(self) -> None:
        env = {**os.environ, "HOME": str(self.home), "BBX_CONFIG_DIR": str(self.cfg_dir),
               "BBX_LOG_DIR": str(self.log_dir)}
        for option in ("--observer", "--observer-detail"):
            with self.subTest(option=option):
                result = subprocess.run([self.bbx_bin, "status", option], env=env,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(json.loads(result.stdout)["code"], "INVALID_ARGUMENTS")
        self.assertEqual([row["action"] for row in ledger_rows(self.log_dir)], ["cli_rejected"] * 2)
        self.assertEqual(list(self.cfg_dir.iterdir()), [])

    def test_post_tool_truncated_failure_records_one_error_for_registered_receipt(self) -> None:
        rt = self.runtime
        receipt = {"ok": True, "preflight_event_id": "exec_probe"}

        def post(result):
            payload = json.dumps({
                "cwd": str(self.tmp),
                "toolCall": {"name": "bbx-runtime_bbx_bbx_exec", "args": {"repo": str(self.tmp)}},
                "toolResult": {
                    "isError": not result["ok"],
                    "content": [{"type": "text", "text": json.dumps(result)}],
                },
            })
            self.assertEqual(hook_main(["--event", "PostToolUse"], stdin_text=payload, container=rt), 0)

        post(receipt)
        self.assertTrue(rt.ledger.has_preflight_event("exec_probe"))
        failure = {**receipt, "ok": False, "exit_code": 19, "truncated": True}
        post(failure)
        post(failure)
        original, error = ledger_rows(self.log_dir)
        self.assertEqual(original["preflight_event_id"], "exec_probe")
        self.assertNotIn("preflight_event_id", error)
        self.assertEqual(error["idempotency_key"], "post_error_exec_probe")
        self.assertEqual((error["is_anomaly"], error["anomaly_type"], error["exit_code"]),
                         (True, "TOOL_EXEC_ERROR", 19))

    def test_pre_tool_unicode_denial_is_ascii_json(self):
        with patch("assembly.runtime_hook.handle_pre_tool_use", return_value={"decision": "deny", "reason": "路径"}):
            with redirect_stdout(StringIO()) as stream:
                code = hook_main(["--event", "PreToolUse"], stdin_text="{}", container=self.runtime)
        text = stream.getvalue()
        self.assertEqual(code, 0)
        self.assertTrue(text.isascii())
        self.assertEqual(json.loads(text)["reason"], "路径")

    def test_post_tool_reads_only_bounded_current_session_step(self):
        root = self.home / ".gemini" / "antigravity" / "brain" / "current"
        step = root / ".system_generated" / "steps" / "42"
        step.mkdir(parents=True)
        output = step / "output.txt"
        output.write_text('{"ok":true}')
        command = join(["bbx", "wait", str(self.tmp), "--branch", "feat/probe", "--lease-ids", "probe"])

        def check(expected, path=output, conversation="current", code=0):
            payload = json.dumps({
                "conversationId": conversation, "artifactDirectoryPath": str(root), "cwd": str(self.tmp),
                "toolCall": {"name": "run_command", "args": {"commandLine": command}},
                "toolResult": f"Command exited with code {code}.\nCommand output:\nFull output saved to {path}",
            })
            with patch.dict(os.environ, {"HOME": str(self.home)}):
                self.assertEqual(hook_main(["--event", "PostToolUse"], stdin_text=payload, container=self.runtime), 0)
            self.assertEqual(ledger_rows(self.log_dir)[-1]["exit_code"], expected)

        check(0)
        check(19, code=19)
        check(1, str(output) + ".bak")
        check(1, step / ".." / "42" / "output.txt")
        check(1, conversation="other")
        (step.parent / "43").symlink_to(step)
        check(1, step.parent / "43" / "output.txt")
        output.rename(step / "original")
        output.symlink_to(step / "original")
        check(1)
        output.unlink()
        os.mkfifo(output)
        check(1)
        output.unlink()
        output.write_text(" " * MCP_OUTPUT_LIMIT_BYTES + '{"ok":true}')
        check(1)

    def test_post_tool_mcp_reads_current_session_overflow(self) -> None:
        root = self.home / ".gemini" / "antigravity" / "brain" / "current"
        output = root / ".system_generated" / "steps" / "42" / "output.txt"
        output.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        arguments = {"repo": str(self.tmp), "branch": "feat/probe", "lease_ids": ["probe"]}
        lazy = {"name": "call_mcp_tool", "args": {
            "ServerName": "bbx", "ToolName": "bbx_wait", "Arguments": json.dumps(arguments),
        }}
        eager = {"name": "bbx-runtime_bbx_bbx_wait", "args": arguments}
        notice = f"Full output saved to {output}"
        content = {"content": [{"type": "text", "text": notice}]}
        for call, result, conversation, receipt, expected in (
            (lazy, notice, "current", {"ok": True}, 0),
            (eager, content, "current", {"ok": True}, 0),
            (lazy, {**content, "isError": True}, "current", {"ok": True}, 1),
            (eager, content, "other", {"ok": True}, 1),
            (lazy, notice, "current", {"ok": False, "exit_code": 19}, 19),
            (eager, content, "current", {}, 1),
        ):
            with self.subTest(call=call["name"], conversation=conversation, receipt=receipt, result=result):
                output.write_text(json.dumps(receipt), encoding="utf-8")
                payload = json.dumps({
                    "conversationId": conversation, "artifactDirectoryPath": str(root),
                    "toolCall": call, "toolResult": result,
                })
                before = len(ledger_rows(self.log_dir))
                self.assertEqual(hook_main(["--event", "PostToolUse"], stdin_text=payload, container=self.runtime), 0)
                event, = ledger_rows(self.log_dir)[before:]
                self.assertEqual(event["exit_code"], expected)
                self.assertEqual(event["is_anomaly"], bool(expected))

    def test_post_tool_wait_uses_only_the_final_receipt(self) -> None:
        command = join(["bbx", "wait", str(self.tmp), "--branch", "feat/probe",
                        "--lease-ids", "probe"])
        progress = '{"ok":true,"preflight_event_id":"progress"}\n'
        for output, expected_exit in (
            ('{"ok":true,"ok":false}', 1),
            ('{"ok":false,"value":NaN}', 1),
            (progress + '{"ok":false,"value":1e999}', 1),
            (progress + '{"ok":', 1),
            ("", 1),
            ("{}", 1),
            (progress + '{"ok":1}', 1),
            (progress + '{"ok":null}', 1),
            (progress + '{"ok":"true"}', 1),
            (progress + '{"ok":true,"evidence_incomplete":true}', 1),
            (progress + '{"ok":true,"evidence_incomplete":false}', 0),
            (progress + '{"ok":true,"evidence_incomplete":1}', 0),
            (progress + '{"ok":true,"exit_code":19}', 19),
            ('Command exited with code 7.\nCommand output:\n{"ok":true}', 7),
            ("Command exited with code 19.\nCommand output:\n{", 19),
            (progress + '{"ok":true}', 0),
        ):
            with self.subTest(output=output):
                payload = json.dumps({
                    "cwd": str(self.tmp),
                    "toolCall": {"name": "run_command", "args": {"commandLine": command}},
                    "toolResult": output,
                })
                before = len(ledger_rows(self.log_dir))
                self.assertEqual(hook_main(["--event", "PostToolUse"], stdin_text=payload, container=self.runtime), 0)
                event, = ledger_rows(self.log_dir)[before:]
                self.assertEqual(event["exit_code"], expected_exit)
                self.assertEqual(event["is_anomaly"], bool(expected_exit))
                self.assertEqual(event["anomaly_type"], "TOOL_EXEC_ERROR" if expected_exit else "NONE")
                self.assertFalse(self.runtime.ledger.has_preflight_event("progress"))

    def test_merge_replay_writes_session_keys_without_receipt_aliases(self):
        rt = self.runtime
        payload = {
            "conversationId": "case-A", "cwd": str(self.tmp),
            "transcriptPath": str(self.tmp / "transcript.jsonl"),
            "toolCall": {"name": "bbx-runtime_bbx_bbx_merge_main", "args": {
                "repo": str(self.tmp), "branch": "feat/x", "verified_sha": "A" * 40,
            }},
            "toolResult": json.dumps({"ok": True, "preflight_event_id": "evt_probe"}),
        }
        for _ in range(3):
            self.assertEqual(hook_main(["--event", "PostToolUse"], stdin_text=json.dumps(payload),
                                       container=rt), 0)
        merge, receipt, pointer = ledger_rows(self.log_dir)
        self.assertEqual(receipt["preflight_event_id"], "evt_probe")
        self.assertEqual(merge["idempotency_key"], "merge_sess_case-A_aaaaaaaaaaaa")
        self.assertTrue(pointer["idempotency_key"].startswith("sess_ptr_case-A_"))
        for row in merge, pointer:
            self.assertNotIn("preflight_event_id", row)

    def test_post_tool_merge_requires_success_evidence(self) -> None:
        repo = self.tmp / "post"
        self.init_repo(repo)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        rt = self.runtime
        branch = "feat/probe"
        args = (str(repo), "--branch", branch)
        gate = "test -s done.txt"
        self._local_bbx(rt, "branch", *args, "--goal", "Deliver done.txt", "--gate", gate)

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            return complete(request, "done.txt", contents={"done.txt": "delivered\n"})

        with patch.object(rt.runner, "run_turn", side_effect=worker):
            waited = self._submit_wait(*args, "--request-id", "initial", "--allow", "done.txt", "--verify-cmd", gate)
        sha = waited["landed_oid"]
        review_for_merge(self, repo, branch, sha)
        merged = self._local_bbx(rt, "merge-main", str(repo), "probe", sha)
        git(repo, "branch", "feat/another", sha)
        failed = self._local_bbx(rt, "merge-main", str(repo), "feat/another", sha, expected_code=1)
        self.assertEqual(failed["code"], "MERGE_RECORD_CONFLICT")
        arguments = {"repo": str(repo), "branch": branch, "verified_sha": sha}
        lazy = {"name": "call_mcp_tool", "args": {
            "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(arguments),
        }}
        eager = {"name": "bbx-runtime_bbx_bbx_merge_main", "args": arguments}
        output = {"content": [{"type": "text", "text": json.dumps(merged)}], "isError": False}
        ledger = FactLedger(self.log_dir)
        for conversation, call, fields, marked in (
            ("host-error", lazy, {"error": "command failed", "toolResult": output}, False),
            ("error-with-receipt", eager, {"error": True}, False),
            ("broken-receipt", eager, {"toolResult": '{"ok":true}\n{"ok":false,"value":NaN}'}, False),
            ("missing-ok", eager, {"toolResult": "{}"}, False),
            ("incomplete", eager, {"toolResult": {
                "isError": False,
                "content": [{"type": "text", "text": json.dumps({**merged, "evidence_incomplete": True})}],
            }}, False),
            ("mcp-error", eager, {"toolResult": {**output, "isError": True}}, False),
            ("unknown", {**eager, "args": {**arguments, "verified_sha": "f" * 40}}, {}, False),
            ("failed-merge", {**eager, "args": {**arguments, "branch": "feat/another"}}, {}, False),
            ("failed-cli-merge", {"name": "run_command", "args": {"commandLine": join([
                str(self.bbx_bin), "merge-main", str(repo), "feat/another", sha,
            ])}}, {}, False),
            ("lazy-success", lazy, {"toolResult": output}, True),
            ("eager-receipt", eager, {}, True),
            ("cli-receipt", {"name": "run_command", "args": {"commandLine": join([
                str(self.bbx_bin), "merge-main", str(repo), "refs/heads/feat/probe", sha,
            ])}}, {}, True),
        ):
            with self.subTest(conversation=conversation):
                payload = json.dumps({"conversationId": conversation, "cwd": str(repo), "toolCall": call, **fields})
                if conversation == "lazy-success":
                    hook_result = self._run_hook("PostToolUse", payload)
                else:
                    hook_result = self._local_hook(rt, "PostToolUse", payload)
                self.assertEqual(hook_result, (0, ""))
                self.assertEqual(ledger.has_preflight_event(f"merge_sess_{conversation}_{sha[:12]}"), marked)
                if marked:
                    before = ledger_rows(self.log_dir)
                    with patch.object(rt.ledger, "has_preflight_event", wraps=rt.ledger.has_preflight_event) as lookup:
                        self._local_hook(rt, "PostToolUse", payload.replace(sha, sha.upper()))
                        lookup.assert_called_once()
                    self.assertEqual(ledger_rows(self.log_dir), before)

        for row in ledger_rows(self.log_dir):
            if row["action"] == "merge_main" and row["exit_code"] == 0:
                self.assertTrue(row["idempotency_key"].startswith(("merge_cli_", "merge_sess_")))
                self.assertNotIn("preflight_event_id", row)
        conversations = {
            row["local_only"]["conversation_id"]
            for row in ledger_rows(self.log_dir)
            if row["action"] == "merge_main" and row["local_only"]["conversation_id"]
        }
        self.assertEqual(conversations,
                         {"lazy-success", "eager-receipt", "cli-receipt"})

    def test_stop_warns_on_complete_corruption_and_keeps_usage_and_plan_pointer(self) -> None:
        transcript = self.tmp / "transcript.jsonl"
        row = {"type": "PLANNER_RESPONSE", "step_index": 0, "created_at": "2026-12-15T01:15:07Z"}
        transcript.write_text(json.dumps(row) + '\n{"private":', encoding="utf-8")
        payload = {
            "conversationId": "conv-corrupt", "transcriptPath": str(transcript),
            "workspace": str(self.tmp), "artifactDirectoryPath": str(self.tmp),
        }
        self.assertEqual(hook_main(["--event", "Stop"], stdin_text=json.dumps(payload), container=self.runtime), 0)
        self.assertEqual([r["action"] for r in ledger_rows(self.log_dir)], ["agy_response"])

        with transcript.open("ab") as stream:
            stream.write(b'broken}\n\xff\n')
            stream.write(json.dumps({**row, "step_index": 1}).encode() + b"\n")
        payload["lastUserInput"] = "/plan"
        self.assertEqual(hook_main(["--event", "Stop"], stdin_text=json.dumps(payload), container=self.runtime), 0)
        first, second, warning, pointer = ledger_rows(self.log_dir)
        self.assertEqual([first["action"], second["action"]], ["agy_response", "agy_response"])
        self.assertEqual((warning["action"], warning["is_anomaly"], warning["anomaly_type"]),
                         ("stop_check", True, "TOOL_EXEC_ERROR"))
        self.assertNotEqual(warning["exit_code"], 0)
        self.assertEqual(warning["local_only"]["raw_diag"], "agy_meter corrupt_records=2")
        self.assertNotIn("preflight_event_id", pointer)
        self.assertEqual(pointer["idempotency_key"], "plan_sess_conv-corrupt")

    def test_snapshot_hook_dispatch_and_decision_events(self) -> None:
        # 1. Corrupt / empty PreToolUse stdin -> Fail-Closed deny; Stop -> exits 0
        code, empty_out = self._run_hook("PreToolUse", "")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(empty_out)["decision"], "deny")
        self.assertIn("HOOK_FAIL_CLOSED", json.loads(empty_out)["reason"])

        stop_code, stop_out = self._run_hook("Stop", "{corrupt-json")
        self.assertEqual(stop_code, 0)
        self.assertEqual(stop_out, "")

        rt = self.runtime
        # 2. Untrusted session (missing transcript & user input) -> deny edit_file & run_command
        for tool_name, args in (
            ("edit_file", {"path": str(self.tmp / "a.txt")}),
            ("run_command", {"commandLine": "ls -la"}),
        ):
            _, out = self._local_hook(
                rt, "PreToolUse",
                json.dumps({"cwd": str(self.tmp), "toolCall": {"name": tool_name, "args": args}}),
            )
            self.assertEqual(json.loads(out)["decision"], "deny")
            self.assertIn("guard:host.untrusted", json.loads(out)["reason"])
            self.assertIn(json.loads(out)["reason"], ledger_rows(self.log_dir)[-1]["local_only"]["raw_diag"])

        # 3. Coordinator touching CODEX_SENSITIVE_PATHS (~/.codex/.env) -> unconditional deny
        _, sens_out = self._local_hook(
            rt, "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Read env",
                "toolCall": {"name": "read_file", "args": {"path": str(self.home / ".codex" / ".env")}},
            }),
        )
        self.assertEqual(json.loads(sens_out)["decision"], "deny")
        self.assertIn("guard:host.protected_path", json.loads(sens_out)["reason"])

        # Coordinator submit and wait are allowed without a decision event.
        before = ledger_rows(self.log_dir)
        repo = self.tmp / "submit-repo"
        repo.mkdir()
        for command, options in (
            ("submit", ["--request-id", "probe", "--allow", "one.txt", "--intent", "Deliver", "--verify-cmd", "true"]),
            ("wait", ["--lease-ids", "lease-1", "--timeout-sec", "5"]),
        ):
            argv = ["python3", "-B", str(self.bbx_bin), command, str(repo), "--branch", "feat/x", *options]
            decision = self._pre_tool_decision(rt, {
                "cwd": str(repo),
                "lastUserInput": "Proceed",
                "toolCall": {"name": "run_command", "args": {"commandLine": join(argv)}},
            })
            self.assertEqual(decision["decision"], "allow", decision)
        self.assertEqual(ledger_rows(self.log_dir), before)

        verified_sha = "b" * 40
        merge_args = {"repo": str(repo), "branch": "feat/x", "verified_sha": verified_sha}
        tools = [
            ("bbx-runtime_bbx_bbx_merge_main", merge_args, "force_ask", "pre_tool_force_ask"),
            ("call_mcp_tool", {
                "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(merge_args),
            }, "force_ask", "pre_tool_force_ask"),
        ]
        for command, decision, action in (
            (join(["python3", "-B", str(self.bbx_bin), "merge-main", str(repo), "feat/x", verified_sha]),
             "force_ask", "pre_tool_force_ask"),
            (join(["python3", "-B", str(self.bbx_bin), "update-spec", str(repo), "run", "s1",
                   "--patch", '{"verify_cmd":"true"}']), "ask", "pre_tool_ask"),
            ("git push", "force_ask", "pre_tool_force_ask"),
        ):
            tools.append(("run_command", {"commandLine": command}, decision, action))

        for tool_name, args, decision, action in tools:
            with self.subTest(tool=tool_name, args=args):
                reply = self._pre_tool_decision(rt, {
                    "cwd": str(repo),
                    "lastUserInput": "Proceed",
                    "toolCall": {"name": tool_name, "args": args},
                })
                self.assertEqual(reply["decision"], decision)
                self.assertIn("guard:host.confirm_command", reply["reason"])
                rows = ledger_rows(self.log_dir)
                self.assertEqual([row["action"] for row in rows[len(before):]], [action])
                self.assertIn(reply["reason"], rows[-1]["local_only"]["raw_diag"])
                before = rows

    def test_headless_exec_wrapper_stripping_zero_event_polling(self) -> None:
        repo = self.tmp / "exec-repo"
        self.init_repo(repo)
        prompt_text = "COW_MUTATE_PROBE please inspect."
        session = self.home / ".gemini/antigravity/brain/exec-test"
        session.mkdir(parents=True)
        out_file = self.tmp / "review_out.md"

        # CoW exec mutates inside CoW copy while leaving source repo untouched!
        code, exec_res = self._run_bbx(
            "exec",
            str(repo),
            "--sandbox",
            "cow",
            "--prompt-text", "-", "--agy-session", str(session),
            "--out",
            str(out_file),
            stdin=prompt_text,
        )
        self.assertEqual(code, 0, exec_res)
        self.assertFalse((repo / "cow_probe.txt").exists())
        self.assertEqual(out_file.read_text(encoding="utf-8"), "COW_OK")
        self.assertTrue(exec_res["preflight_event_id"])
        event = next(row for row in ledger_rows(self.log_dir) if row["event_id"] == exec_res["preflight_event_id"])
        self.assertEqual(event["metrics"]["branch"], "exec:cow")
        self.assertEqual(event["metrics"]["session_id"], exec_res["session_id"])
        for name in ("subagent_spawns", "denial_rules", "approval_red"):
            self.assertEqual(event["metrics"][name], exec_res["metrics"][name])

        def _events_bytes() -> int:
            ev_dir = self.log_dir / "events"
            if not ev_dir.exists():
                return 0
            return sum(p.stat().st_size for p in ev_dir.glob("*.jsonl"))

        bytes_after_exec = _events_bytes()
        self.assertGreater(bytes_after_exec, 0)

        # Feed Antigravity-wrapped run_command output into PostToolUse -> preflight_event_id deduplicates (0 new bytes)!
        wrapped = textwrap.dedent(f"""\
            Created At: 2026-12-01T18:00:00+08:00
            Completed At: 2026-12-01T18:00:02+08:00
            Command exited with code 0.

            Command output:
            {json.dumps(exec_res)}
        """)
        rt = self.runtime
        self._local_hook(
            rt, "PostToolUse",
            json.dumps({
                "cwd": str(repo),
                "workspace": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {"commandLine": f"ENV_TAG=1 python3 -B {self.bbx_bin} exec {repo} --prompt-text=- --agy-session {session}"},
                },
                "toolResult": wrapped,
            }),
        )
        self.assertEqual(_events_bytes(), bytes_after_exec)

        status_code, status = self._run_bbx("status", "--pool")
        self.assertEqual(status_code, 0, status)
        self.assertTrue(status["pool"]["running"])
        for _ in range(2):
            self.assertTrue(self._local_bbx(rt, "status", "--pool")["pool"]["running"])
        self.assertEqual(_events_bytes(), bytes_after_exec)
        code, probe = self._run_bbx("status", "--probe", "--stats")
        self.assertEqual(code, 0, probe)
        self.assertEqual(probe["contract_version"], CLI_CONTRACT_VERSION)
        self.assertTrue(probe["proxy_ok"] and probe["codex_bin"] and probe["pool"]["running"])
        self.assertGreater(probe["ledger_stats"]["total_events"], 0)
        code, failed_probe = self._run_bbx("status", "--stats", extra_env={"BBX_PROXY_HOST": "not-an-ip"})
        self.assertEqual((code, failed_probe["ok"], failed_probe["proxy_ok"]), (1, False, False))
        self.assertIn("ledger_stats", failed_probe)

        # A hook anomaly appends an event.
        self._run_hook("PreToolUse", "")
        self.assertGreater(_events_bytes(), bytes_after_exec)

    def test_pre_tool_use_translates_agy_root_conversation(self) -> None:
        repo = self.tmp / "host-session"
        repo.mkdir()
        branch = {"name": "bbx_branch", "args": {
            "repo": str(repo), "branch": "feat/topic", "goal": "Inspect", "gate": "true",
        }}
        consult = {"name": "bbx_consult", "args": {"prompt_text": "Inspect"}}
        payload = {"cwd": str(repo), "lastUserInput": "Inspect", "conversationId": "current"}
        for fields, call, expected in (
            ({}, branch, "allow"),
            ({"rootConversationId": None}, branch, "allow"),
            ({"rootConversationId": "current"}, branch, "allow"),
            ({"rootConversationId": "parent"}, branch, "deny"),
            ({"rootConversationId": "parent"}, consult, "allow"),
        ):
            with self.subTest(fields=fields, tool=call["name"]):
                reply = self._pre_tool_decision(self.runtime, {**payload, **fields, "toolCall": call})
                self.assertEqual(reply["decision"], expected, reply)
                if expected == "deny":
                    self.assertIn("guard:host.bbx_role_denied", reply["reason"])

    def test_pre_tool_use_rejects_malformed_agy_conversation_pair(self) -> None:
        payload = {
            "cwd": str(self.tmp), "lastUserInput": "Inspect",
            "toolCall": {"name": "bbx_consult", "args": {"prompt_text": "Inspect"}},
        }
        cases = [{"rootConversationId": "parent"}]
        for invalid in ("", " \t", False, 0, [], {}):
            cases.append({"rootConversationId": invalid, "conversationId": "current"})
            cases.append({"rootConversationId": "parent", "conversationId": invalid})
        cases.append({"rootConversationId": "parent", "conversationId": None})
        for fields in cases:
            with self.subTest(fields=fields):
                reply = self._pre_tool_decision(self.runtime, {**payload, **fields})
                self.assertEqual(reply["decision"], "deny", reply)
                self.assertIn("HOOK_FAIL_CLOSED", reply["reason"])
                self.assertEqual(ledger_rows(self.log_dir)[-1]["anomaly_type"], "HOOK_FAIL_CLOSED")

    def test_pre_tool_use_allows_host_subagent_pipelines_and_blocks_bbx_mutations(self) -> None:
        rt = self.runtime
        repo = self.tmp / "boost-target"
        repo.mkdir()
        preamble = (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
            "It is provided by the system as important information to pay attention to.\n\n"
        )
        boost_dir = self.home / ".gemini/antigravity/brain/boost-session/.system_generated/logs"
        boost_dir.mkdir(parents=True)
        boost_transcript = boost_dir / "transcript_full.jsonl"
        boost_transcript.write_text(
            json.dumps({
                "step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE",
                "content": preamble + "<SYSTEM_MESSAGE>\nThis is a periodic system reminder.\n</SYSTEM_MESSAGE>",
            }) + "\n"
            + json.dumps({
                "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": (
                    preamble
                    + "<SYSTEM_MESSAGE>\n"
                    + "[Message] timestamp=2026-12-21T05:05:13Z sender=parent-conv priority=MESSAGE_PRIORITY_HIGH "
                    + "content=**Task**: /boost 围绕 docs/architecture.md 做深度推演\n</SYSTEM_MESSAGE>"
                ),
            }) + "\n",
            encoding="utf-8",
        )
        research_transcript = self.tmp / "research_transcript_full.jsonl"
        research_transcript.write_text(
            json.dumps({
                "step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE",
                "content": preamble + "<SYSTEM_MESSAGE>\nThe following system message was injected by a SessionStart hook:\n</SYSTEM_MESSAGE>",
            }) + "\n"
            + json.dumps({
                "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": (
                    preamble
                    + "<SYSTEM_MESSAGE>\n"
                    + "[Message] timestamp=2026-12-19T02:55:27Z sender=parent-conv priority=MESSAGE_PRIORITY_HIGH "
                    + "content=Check whether README.md exists.\n</SYSTEM_MESSAGE>"
                ),
            }) + "\n",
            encoding="utf-8",
        )
        broken_lock_transcript = self.tmp / "broken_lock_full.jsonl"
        broken_lock_transcript.write_text(
            json.dumps({
                "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": preamble + "<SYSTEM_MESSAGE>\n[Message] sender=parent-conv content=[SUBAGENT_LOCK role=unknown]\n</SYSTEM_MESSAGE>",
            }) + "\n",
            encoding="utf-8",
        )

        # /boost pipeline coordinator spawns nested L0 worker, runs shell, writes brain scratch, queries bbx_status.
        for tool_name, args in (
            ("invoke_subagent", {"TypeName": "DeepInvestigatorWorkerL0", "Role": "Layer 0 Investigator", "Prompt": "<original_task>audit</original_task>"}),
            ("run_command", {"CommandLine": "git status"}),
            ("write_file", {"Path": str(self.home / ".gemini/antigravity/brain/boost-session/scratch/notes.md"), "Content": "ok"}),
            ("bbx-runtime_bbx_bbx_status", {"repo": str(repo)}),
        ):
            with self.subTest(boost_allow=tool_name):
                decision = self._pre_tool_decision(rt, {
                    "cwd": str(repo),
                    "workspacePaths": [str(repo)],
                    "transcriptPath": str(boost_transcript),
                    "conversationId": "boost-session",
                    "toolCall": {"name": tool_name, "args": args},
                })
                self.assertEqual(decision["decision"], "allow", decision)

        # research subagent runs read-only shell command without false untrusted denial.
        research_decision = self._pre_tool_decision(rt, {
            "cwd": str(repo),
            "workspacePaths": [str(repo)],
            "transcriptPath": str(research_transcript),
            "conversationId": "research-session",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "test -f README.md && echo EXISTS"}},
        })
        self.assertEqual(research_decision["decision"], "allow", research_decision)

        # Guardrails stay active for host subagents: BBX writes, BBX agent spawn, credentials, high-risk git.
        for tool_name, args, expected_decision, expected_rule in (
            ("bbx-runtime_bbx_bbx_submit", {"repo": str(repo), "branch": "feat/x", "request_id": "r1", "allow": ["a.py"], "verify_cmd": "true"}, "deny", "guard:host.bbx_role_denied"),
            ("bbx-runtime_bbx_bbx_merge_main", {"repo": str(repo), "branch": "feat/x", "verified_sha": "a" * 40}, "deny", "guard:host.bbx_role_denied"),
            ("invoke_subagent", {"TypeName": "bbx-squad-lead", "Prompt": f'[SUBAGENT_LOCK role=squad_lead branch=feat/x repo="{repo}"]'}, "deny", "guard:host.subagent_role_denied"),
            ("read_file", {"Path": str(self.home / ".codex" / ".env")}, "deny", "guard:host.protected_path"),
            ("run_command", {"CommandLine": "git push origin main"}, "force_ask", "guard:host.confirm_command"),
        ):
            with self.subTest(boost_guard=tool_name):
                decision = self._pre_tool_decision(rt, {
                    "cwd": str(repo),
                    "workspacePaths": [str(repo)],
                    "transcriptPath": str(boost_transcript),
                    "conversationId": "boost-session",
                    "toolCall": {"name": tool_name, "args": args},
                })
                self.assertEqual(decision["decision"], expected_decision, decision)
                self.assertIn(expected_rule, decision["reason"])

        # Broken [SUBAGENT_LOCK] fails closed as untrusted; coordinator launching unlocked bbx-squad-lead is blocked at source.
        broken = self._pre_tool_decision(rt, {
            "cwd": str(repo),
            "transcriptPath": str(broken_lock_transcript),
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "DeepInvestigatorWorkerL0", "Prompt": "x"}},
        })
        self.assertEqual(broken["decision"], "deny", broken)
        self.assertIn("guard:host.untrusted", broken["reason"])

        unlocked_squad = self._pre_tool_decision(rt, {
            "cwd": str(repo),
            "lastUserInput": "Launch squad lead",
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "bbx-squad-lead", "Prompt": "missing lock"}},
        })
        self.assertEqual(unlocked_squad["decision"], "deny", unlocked_squad)
        self.assertIn("guard:host.subagent_role_denied", unlocked_squad["reason"])
