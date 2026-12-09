"""Snapshot hook decisions, receipt deduplication, and read-only pool polling."""

from __future__ import annotations

import json
import os
from shlex import join
import subprocess
import sys
import textwrap
from unittest.mock import patch

from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from contracts.cli_contract import CLI_CONTRACT_VERSION
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git


class AssemblyHookTests(_assembly_test_base.AssemblyTestBase):
    def test_post_tool_merge_requires_success_evidence(self) -> None:
        repo = self.tmp / "post"
        self.init_repo(repo)
        self.enterContext(patch.dict(os.environ, self._env()))
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        work = self._local_bbx(
            rt, "work", str(repo), "--branch", "feat/probe", "--intent", "SLICE_TARGET=done.txt",
            "--verify-cmd", "test -s done.txt",
        )
        sha = work["head_sha"]
        merged = self._local_bbx(rt, "merge-main", str(repo), "probe", sha)
        git(repo, "branch", "feat/another", sha)
        failed = self._local_bbx(rt, "merge-main", str(repo), "feat/another", sha, expected_code=1)
        self.assertEqual(failed["code"], "MERGE_RECORD_CONFLICT")
        arguments = {"repo": str(repo), "branch": "feat/probe", "verified_sha": sha}
        lazy = {"name": "call_mcp_tool", "args": {
            "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(arguments),
        }}
        eager = {"name": "bbx-runtime_bbx_bbx_merge_main", "args": arguments}
        output = {"content": [{"type": "text", "text": json.dumps(merged)}], "isError": False}
        ledger = FactLedger(self.log_dir)
        for conversation, call, fields, marked in (
            ("host-error", lazy, {"error": "command failed", "toolResult": output}, False),
            ("error-with-receipt", eager, {"error": True}, False),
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
                    cursor = ledger.current_tail_cursor()
                    self._local_hook(rt, "PostToolUse", payload)
                    self.assertEqual(ledger.current_tail_cursor(), cursor)

        pointers, _ = ledger.read_local_session_pointers()
        self.assertEqual({pointer.conversation_id for pointer in pointers},
                         {"lazy-success", "eager-receipt", "cli-receipt"})

    def test_2_five_slot_guard_and_fail_closed_hook_truth_table(self) -> None:
        # 1. Corrupt / empty PreToolUse stdin -> Fail-Closed deny; Stop -> exits 0
        code, empty_out = self._run_hook("PreToolUse", "")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(empty_out)["decision"], "deny")
        self.assertIn("HOOK_FAIL_CLOSED", json.loads(empty_out)["reason"])

        stop_code, stop_out = self._run_hook("Stop", "{corrupt-json")
        self.assertEqual(stop_code, 0)
        self.assertEqual(stop_out, "")

        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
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

        # 4. Coordinator work is allowed and merge-main requires host confirmation.
        repo = self.tmp / "work-repo"
        repo.mkdir()
        _, batch_allow_out = self._local_hook(
            rt, "PreToolUse",
            json.dumps({
                "cwd": str(repo),
                "lastUserInput": "Proceed",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "commandLine": f"python3 -B {self.bbx_bin} work {repo} --branch feat/x --goal g --slices '[]'"
                    },
                },
            }),
        )
        self.assertEqual(json.loads(batch_allow_out)["decision"], "allow")

        ledger = FactLedger(self.log_dir)
        cursor = ledger.current_tail_cursor()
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
            ("git merge feat/x", "force_ask", "pre_tool_force_ask"),
            ("git reset --hard", "force_ask", "pre_tool_force_ask"),
            ("git commit --am", "force_ask", "pre_tool_force_ask"),
            ("git commit -m --amend", "allow", None),
        ):
            tools.append(("run_command", {"commandLine": command}, decision, action))

        for tool_name, args, decision, action in tools:
            with self.subTest(tool=tool_name, args=args):
                code, out = self._local_hook(rt, "PreToolUse", json.dumps({
                    "cwd": str(repo),
                    "lastUserInput": "Proceed",
                    "toolCall": {"name": tool_name, "args": args},
                }))
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["decision"], decision)
                rows, cursor = ledger.read_outbound_allowlist_batch(since_cursor=cursor)
                self.assertEqual([row["action"] for row in rows], [action] if action else [])

    def test_3_headless_exec_wrapper_stripping_zero_event_polling_and_observer(self) -> None:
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
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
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

        # Poll `bbx status --pool` 3 times -> returns live running pool AND 0 bytes added to events/*.jsonl!
        for _ in range(3):
            s_code, s_res = self._run_bbx("status", "--pool")
            self.assertEqual(s_code, 0)
            self.assertTrue(s_res["pool"]["running"])
        self.assertEqual(_events_bytes(), bytes_after_exec)
        code, probe = self._run_bbx("status", "--probe", "--stats")
        self.assertEqual(code, 0, probe)
        self.assertEqual(probe["contract_version"], CLI_CONTRACT_VERSION)
        self.assertTrue(probe["proxy_ok"] and probe["codex_bin"] and probe["pool"]["running"])
        self.assertGreater(probe["ledger_stats"]["total_events"], 0)
        code, failed_probe = self._run_bbx("status", "--stats", extra_env={"BBX_PROXY_HOST": "not-an-ip"})
        self.assertEqual((code, failed_probe["ok"], failed_probe["proxy_ok"]), (1, False, False))
        self.assertIn("ledger_stats", failed_probe)

        # Trigger one anomaly and verify pure 3-bundle snapshot + observer ro_query!
        self._run_hook("PreToolUse", "")
        self.assertGreater(_events_bytes(), bytes_after_exec)

        ro_query = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        ro_repo_proc = subprocess.run(
            [sys.executable, "-B", str(ro_query), "--repo", str(repo)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(len(json.loads(ro_repo_proc.stdout)["events"]), 1)

        ro_global_proc = subprocess.run(
            [sys.executable, "-B", str(ro_query)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertGreaterEqual(len(json.loads(ro_global_proc.stdout)["events"]), 2)
