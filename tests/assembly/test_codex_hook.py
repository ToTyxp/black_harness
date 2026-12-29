"""Exercise installed project hooks through Codex's stdin/stdout interface."""

import json
import os
import shlex
import subprocess
from unittest.mock import patch

from assembly import codex_hook
from assembly.confirmation import Confirmation
from assembly.codex_project import ENTRY, project_hooks
from tests.assembly._assembly_test_base import AssemblyTestBase
from tests.assembly.fixtures import ledger_rows


class CodexProjectHookTests(AssemblyTestBase):
    def setUp(self):
        super().setUp()
        self._use_local_snapshot()
        self.project = self.tmp / "my project"
        self.init_repo(self.project)
        self.hooks = project_hooks(self.project, self.releases_dir / "current")
        self.file = self.project / ".codex" / "hooks.json"
        self.file.parent.mkdir()
        groups = {event: [group] for event, group in self.hooks.items()}
        self.file.write_text(json.dumps({"hooks": groups}), encoding="utf-8")

    def invoke(self, event, *, cwd=None, raw=None, home=None, **fields):
        command = self.hooks[event]["hooks"][0]["command"]
        payload = {"session_id": "codex-session", "cwd": str(cwd or self.project),
                   "hook_event_name": event, **fields}
        env = dict(os.environ, HOME=str(self.home), BBX_CONFIG_DIR=str(self.cfg_dir),
                   CODEX_HOME=str(home or self.home / ".codex"), BBX_LOG_DIR=str(self.log_dir))
        proc = subprocess.run(shlex.split(command), input=json.dumps(payload) if raw is None else raw,
                              text=True, cwd=self.project, capture_output=True, env=env, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_context_only_for_enabled_root_checkout_and_primary_sessions(self):
        prompt = (self.snap_a / "bbx-conductor/prompts/CODEX.md").read_text(encoding="utf-8")
        subdir = self.project / "subdir"
        subdir.mkdir()
        for source in ("startup", "resume", "compact", "clear", "fork"):
            result = self.invoke("SessionStart", source=source, cwd=subdir)
            self.assertEqual(result, {"hookSpecificOutput": {
                "hookEventName": "SessionStart", "additionalContext": prompt,
            }})
        alias = self.project.with_name(self.project.name.upper())
        if alias.exists():
            self.assertEqual(self.invoke("SessionStart", source="startup", cwd=alias), result)
        nested = self.project / "nested"
        nested.mkdir()
        (nested / ".git").write_text("gitdir: ../.git/worktrees/nested\n", encoding="utf-8")
        for extra in ({"cwd": nested}, {"cwd": self.tmp}, {"agent_id": "agent"},
                      {"parent_session_id": "parent"}, {"home": self.cfg_dir / "worker"}):
            with self.subTest(extra=extra):
                self.assertEqual(self.invoke("SessionStart", source="startup", **extra), {})

    def test_installed_branch_entry_requires_codex_registration(self):
        for binary in (self.releases_dir / "current/bbx-runtime/bin/bbx", self.bbx_bin):
            args = [str(binary), "branch", str(self.project), "--branch", "feat/topic",
                    "--goal", "Add a test", "--gate", "python3 -B -m unittest"]
            for extra in ([], ["--coordinator", "codex"]):
                cmd = shlex.join(args + extra)
                result = self.invoke("PreToolUse", tool_name="Bash", tool_input={"command": cmd})
                if extra:
                    self.assertEqual(result, {}, cmd)
                else:
                    self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny", cmd)
                    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
                    self.assertIn("guard:host.branch_protect", reason)
                    self.assertIn(reason, ledger_rows(self.log_dir)[-1]["local_only"]["raw_diag"])

    def test_pre_tool_use_carries_child_signal_on_guard_request(self):
        current = self.releases_dir / "current"
        self.enterContext(patch.multiple(codex_hook, _CURRENT=current, _ENTRY=(current / ENTRY).resolve()))
        self.enterContext(patch("assembly.container.build_runtime", return_value=self.runtime))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home / ".codex")))
        guard = self.runtime.guard
        inspect = self.enterContext(patch.object(type(guard), "inspect_codex_tool", wraps=guard.inspect_codex_tool))
        payload = {
            "hook_event_name": "PreToolUse", "session_id": "codex-session", "cwd": str(self.project),
            "tool_name": "Bash", "tool_input": {"command": "git status"},
        }
        for fields, child in (
            ({}, False), ({"source": "subagent"}, True), ({"agent_id": "agent"}, True),
            ({"parent_thread_id": "parent"}, True), ({"parent_session_id": "parent"}, True),
        ):
            with self.subTest(fields=fields):
                inspect.reset_mock()
                self.assertEqual(codex_hook._handle("PreToolUse", self.project, {**payload, **fields}), {})
                inspect.assert_called_once()
                request, = inspect.call_args.args
                self.assertIs(request.subagent, child)
                self.assertEqual(request.conversation_id, "codex-session")

    def test_confirmation_rule_in_dialog_refusal_and_ledger(self):
        current = self.releases_dir / "current"
        self.enterContext(patch.multiple(codex_hook, _CURRENT=current, _ENTRY=(current / ENTRY).resolve()))
        self.enterContext(patch("assembly.container.build_runtime", return_value=self.runtime))
        payload = {
            "hook_event_name": "PreToolUse", "session_id": "codex-session", "cwd": str(self.project),
            "tool_name": "Bash", "tool_input": {"command": "git push"},
        }
        for decision in Confirmation:
            with patch("assembly.confirmation.confirm_operation", return_value=decision) as confirm:
                result = codex_hook._handle("PreToolUse", self.project, payload)
            rule = "guard:host.confirm_command"
            self.assertIn(rule, confirm.call_args.args[0])
            row = ledger_rows(self.log_dir)[-1]
            self.assertEqual(row["action"], "pre_tool_force_ask")
            self.assertIn(rule, row["local_only"]["raw_diag"])
            if decision is Confirmation.APPROVED:
                self.assertEqual(result, {})
            else:
                self.assertIn(rule, result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_corrupt_snapshot_policy_fails_closed_during_import(self):
        policy = self.snap_a / "bbx-runtime/model-policy.json"
        policy.chmod(0o600)
        policy.write_text("{", encoding="utf-8")
        proc = subprocess.run([self.hook_bin, "--event", "PreToolUse"], input=b"{}", capture_output=True,
                              timeout=15, check=True)
        self.assertTrue(proc.stdout.isascii())
        self.assertEqual(json.loads(proc.stdout)["decision"], "deny")
        result = self.invoke("PreToolUse", tool_name="Bash", tool_input={"command": "git status"})
        output = result["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertTrue(output["permissionDecisionReason"])
        self.assertTrue(self.invoke("SessionStart", source="startup")["systemMessage"])

    def test_explicit_refusal_for_bad_input_or_stale_installation(self):
        def assert_denied(**options):
            result = self.invoke("PreToolUse", **options)
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

        for raw in ("", "{", "[]", '{"hook_event_name":"SessionStart"}'):
            assert_denied(raw=raw)
        for name, args in (("Bash", {"command": "cat ~/.netrc"}), ("Bash", None),
                           ("apply_patch", {"command": "not a patch"}),
                           ("mcp__bbx__bbx_branch", {"repo": str(self.project), "branch": "feat/example",
                                                     "goal": "example", "gate": "true"})):
            assert_denied(tool_name=name, tool_input=args)
        safe = {"tool_name": "Bash", "tool_input": {"command": "git status"}}
        self.assertEqual(self.invoke("PreToolUse", **safe), {})
        self.file.write_text('{"hooks":{}}', encoding="utf-8")
        self.assertNotIn("hookSpecificOutput", self.invoke("SessionStart", source="startup"))
        assert_denied(**safe)
