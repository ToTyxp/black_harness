"""Codex project policy is additive and does not grant AGY permissions."""

from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from boxes.security_guard import SecurityGuard
from contracts.cli.cli_contract import mcp_args_to_cli_argv, mcp_tool_name
from contracts.ports.guard_contract import BranchBindingLookup, BranchWorktreeStatus, HostToolRequest
from contracts.ports.worktree_contract import BranchContract, BranchInstanceSnapshot
from vocab import BranchRef, WORKTREE_ROOT_PREFIX


class CodexGuardTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory(prefix="bbx project "))).resolve()
        self.guard = SecurityGuard()
        self.binding = Mock(spec=BranchBindingLookup)
        self.branch = "feat/topic"
        self.sha = "a" * 40
        self.cli = (sys.executable, "-B", str(Path(__file__).resolve().parents[2] / "assembly/bbx_cli.py"))

    def inspect(self, tool, arguments, *, child=False):
        request = HostToolRequest(tool, arguments, cwd=str(self.repo), workspace=str(self.repo), conversation_id="cid")
        verdict = self.guard.inspect_codex_tool(request, subagent=child, branch_binding=self.binding)
        self.assertIsNone(verdict.identity)
        self.assertNotEqual(verdict.action, "allow")
        if verdict.action in {"deny", "ask", "force_ask"}:
            self.assertTrue(verdict.rule.startswith("guard:host."), verdict)
        self.assertEqual(self.guard.authenticate(request).kind, "untrusted")
        return verdict.action

    def shell(self, source, **options):
        return self.inspect("Bash", {"command": source}, **options)

    def test_subagent_paths_and_consult_role(self):
        for child in (True, False):
            self.assertEqual(self.inspect("bbx_consult", {"prompt_text": "inspect"}, child=child), "deny")
            self.assertEqual(self.shell("cat .system_generated/logs/events", child=child),
                             "deny" if child else "abstain")
            self.assertEqual(self.shell("cat ~/.agents/skills/item", child=child), "deny" if child else "abstain")

    def test_subagent_signals_apply_to_paths_and_bbx_dispatch(self):
        branch = {"repo": str(self.repo), "branch": self.branch, "goal": "Test", "gate": "true", "coordinator": "codex"}
        for flag in (False, True):
            for explicit in (False, True):
                for tool, args in (
                    ("Bash", {"command": "cat .system_generated/logs/events"}),
                    ("mcp__bbx__bbx_branch", branch),
                ):
                    with self.subTest(flag=flag, explicit=explicit, tool=tool):
                        request = HostToolRequest(tool, args, cwd=str(self.repo), workspace=str(self.repo), subagent=flag)
                        verdict = self.guard.inspect_codex_tool(request, subagent=explicit, branch_binding=self.binding)
                        self.assertEqual(verdict.action, "deny" if flag or explicit else "abstain")
                        self.assertIsNone(verdict.identity)
                        if flag and not explicit:
                            self.assertEqual(self.guard.inspect_codex_tool(request, branch_binding=self.binding), verdict)

    def test_quoted_heredocs_keep_data_out_of_command_and_binding_streams(self):
        data = "cat <<'ONE' <<-\"TWO\"\nbbx consult\nONE\n\tbbx submit\n\tTWO\n"
        self.assertEqual(self.shell(data + "echo done", child=True), "abstain")
        self.assertEqual(self.shell(data + 'secret=.netrc; cat "$secret"', child=True), "deny")
        self.assertEqual(self.shell(data + "bbx submit", child=True), "deny")
        self.assertEqual(self.shell("cat <<'EOF'\nbbx submit\nEOF", child=True), "abstain")
        for source in ("cat <<EOF\ntext\nEOF", "cat <<'EOF'\ntext", "cat <<-'EOF'\ntext\n EOF",
                       "sh <<'EOF'\nbbx submit\nEOF"):
            self.assertEqual(self.shell(source, child=True), "deny")

    def test_recursive_brace_operands_on_both_hosts(self):
        build = self.repo / "build"
        (build / "debug").mkdir(parents=True)
        (build / "release").mkdir()
        (self.repo / "out").mkdir()
        for protected in (False, True):
            if protected:
                metadata = build / "debug/.task-tmp"
                metadata.mkdir()
                (metadata / "scope.json").touch()
            expected = "deny" if protected else "abstain"
            for command in ("rm -rf build/{debug,release}", "mv build/{release,debug} out",
                            "chmod -R 755 build/{release,deb*}", "find build/{release,debug} -delete",
                            "find -type f -delete"):
                with self.subTest(command=command, protected=protected):
                    agy = HostToolRequest("run_command", {"command": command}, cwd=str(self.repo),
                                          last_user_input="Root")
                    self.assertEqual(self.guard.evaluate_host_tool(agy, branch_binding=self.binding).action, expected)
                    self.assertEqual(self.shell(command), expected)

    def test_glob_writes_check_matched_metadata_and_credentials(self):
        metadata = self.repo / ".task-tmp"
        metadata.mkdir()
        (metadata / "scope.json").touch()
        (self.repo / "auth.json").touch()
        (self.repo / "ordinary").mkdir()
        for command in ("rm -rf .task-*", "rm .task-*/scope.json", "touch .task-*/new", "rm auth.*"):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command), "deny")
        self.assertEqual(self.shell("rm -rf ordin*"), "abstain")

    def test_codex_rules_identify_confirmation_path_and_role(self):
        for command, child, rule in (
            ("git push", False, "confirm_command"),
            (shlex.join([*self.cli, "gc", ".", "--apply"]), False, "confirm_command"),
            ("cat ~/.netrc", False, "protected_path"),
            (f"touch {WORKTREE_ROOT_PREFIX}project/run/wt-one/out", False, "slice_write"),
            (shlex.join([*self.cli, "exec", ".", "--prompt-text", "inspect"]), True, "bbx_role_denied"),
        ):
            with self.subTest(command=command):
                req = HostToolRequest("Bash", {"command": command}, cwd=str(self.repo), workspace=str(self.repo))
                verdict = self.guard.inspect_codex_tool(req, subagent=child, branch_binding=self.binding)
                self.assertEqual(verdict.rule, "guard:host." + rule)

    def test_branch_requires_explicit_coordinator_and_project_for_cli_and_mcp(self):
        for root, owner, expected in (
            (self.repo, "codex", "abstain"), (self.repo, "agy", "deny"),
            (self.repo, None, "deny"), (self.repo.parent, "codex", "deny"),
        ):
            with self.subTest(root=root, owner=owner):
                args = [*self.cli, "branch", str(root), "--branch", self.branch, "--goal", "purpose", "--gate", "true"]
                values = {"repo": str(root), "branch": self.branch, "goal": "purpose", "gate": "true"}
                if owner:
                    args.extend(("--coordinator", owner))
                    values["coordinator"] = owner
                source = shlex.join(args)
                self.assertEqual(self.shell(source), expected)
                self.assertEqual(self.inspect("mcp__bbx__bbx_branch", values), expected)
                self.assertEqual(self.shell(source, child=True), "deny")
                self.assertEqual(self.inspect("mcp__bbx__bbx_branch", values, child=True), "deny")
                for indirect in (f"true && {source}", shlex.join(["sh", "-c", source]), "VAR=1 " + source):
                    self.assertEqual(self.shell(indirect), "deny")

    def test_only_bound_codex_instance_can_reach_runtime_delivery(self):
        args = {"repo": str(self.repo), "branch": self.branch, "verified_sha": self.sha}
        merge = shlex.join([*self.cli, "merge-main", ".", self.branch, self.sha])
        lead = shlex.join([*self.cli, "lead", ".", "--branch", self.branch, "--tier", "flash"])
        for owner, expected in (("agy", "deny"), ("codex", "abstain")):
            self.binding.active_branch.return_value = BranchInstanceSnapshot(
                BranchRef("refs/heads/" + self.branch), "instance", coordinator=owner,
            )
            self.assertEqual(self.shell(merge), expected)
            self.assertEqual(self.inspect("mcp__bbx__bbx_merge_main", args), expected)
            self.assertEqual(self.shell(lead), expected)
            self.assertEqual(self.shell(lead, child=True), "deny")
            self.assertEqual(self.shell(merge, child=True), "deny")
        self.binding.active_branch.side_effect = RuntimeError
        self.assertEqual(self.shell(merge), "deny")
        self.assertEqual(self.inspect("mcp__bbx__bbx_merge_main", args), "deny")
        lock = f'[SUBAGENT_LOCK role=squad_lead branch={self.branch} repo="{self.repo}"]'
        locked = HostToolRequest("run_command", {"command": lead}, cwd=str(self.repo), last_user_input=lock)
        self.assertEqual(self.guard.evaluate_host_tool(locked, branch_binding=self.binding).action, "deny")

    def test_lease_commands_require_root_and_active_codex_project(self):
        for command, options in (
            ("submit", {"request_id": "req-1", "intent": "Test", "verify_cmd": "true"}),
            ("wait", {"lease_ids": ["lease-1"]}),
            ("abort", {"lease_id": "lease-1"}),
        ):
            args = {"repo": str(self.repo), "branch": self.branch, **options}
            argv, _ = mcp_args_to_cli_argv(command, args)
            source = shlex.join([*self.cli, *argv])
            tool = "mcp__bbx__" + mcp_tool_name(command)
            for owner, expected in (("agy", "deny"), ("codex", "abstain")):
                with self.subTest(command=command, owner=owner):
                    self.binding.active_branch.return_value = BranchInstanceSnapshot(
                        BranchRef("refs/heads/" + self.branch), "instance", coordinator=owner,
                    )
                    self.assertEqual(self.inspect(tool, args), expected)
                    self.assertEqual(self.shell(source), expected)
                    self.assertEqual(self.inspect(tool, args, child=True), "deny")
                    self.assertEqual(self.shell(source, child=True), "deny")
                    self.assertEqual(self.inspect(tool, {**args, "repo": str(self.repo.parent)}), "deny")

    def test_inline_edits_are_checked_before_dispatch_or_confirmation(self):
        self.binding.active_branch.return_value = BranchInstanceSnapshot(
            BranchRef("refs/heads/" + self.branch), "instance", coordinator="codex",
            contract=BranchContract(protect=("src/frozen",)),
        )
        submit = {"repo": str(self.repo), "branch": self.branch, "request_id": "req"}
        update = {"repo": str(self.repo), "run_id": "run-1", "slice_id": "one"}
        scope = {"allowed": ["src/**"], "protected": ["src/private/**"]}
        for source, target, valid in (
            ("src/a", "src/b", True), ("other/a", "src/b", False),
            ("src/a", "other/b", False), ("src/private/a", "src/b", False),
        ):
            spec = {"scope": scope, "edits": [{"op": "rename", "path": target, "from_path": source}]}
            for command, args, success in (
                ("submit", {**submit, "slices": [{"slice_id": "one", **spec}]}, "abstain"),
                ("update-spec", {**update, "patch": spec}, "ask"),
            ):
                with self.subTest(command=command, source=source, target=target):
                    expected = success if valid else "deny"
                    argv, _ = mcp_args_to_cli_argv(command, args, stdin_threshold_bytes=sys.maxsize)
                    self.assertEqual(self.shell(shlex.join([*self.cli, *argv])), expected)
                    self.assertEqual(self.inspect(mcp_tool_name(command), args), expected)
        item = {"slice_id": "one", "scope": scope, "edits": [{"op": "delete", "path": "src/frozen"}]}
        self.assertEqual(self.inspect("bbx_submit", {**submit, "slices": [item]}), "deny")

    def test_delegate_requires_enabled_project_and_codex_parent_for_cli_and_mcp(self):
        for parent in (self.branch + "--sub", "feat/api--dep"):
            with self.subTest(parent=parent):
                self._check_delegate_parent(parent)

    def _check_delegate_parent(self, parent):
        child = parent + "--dep-docs"
        ref = BranchRef("refs/heads/" + parent)
        tool = "mcp__bbx__bbx_delegate"
        for action, options in (
            ("open", {"deputy_id": "docs", "allow": ["docs/**"], "goal": "Docs", "gate": "true"}),
            ("shrink", {"allow": ["docs/a"]}), ("escalate", {}),
            ("takeover", {"draft_sha": self.sha}), ("abort", {}),
        ):
            self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(
                self.repo.parent / "child", True, delegation_id="docs", delegation_parent_ref=ref,
                delegation_state="ESCALATED" if action == "takeover" else "ACTIVE",
            )
            for repo, owner, expected in (
                (self.repo, "codex", "abstain"), (self.repo, "agy", "deny"), (self.repo.parent, "codex", "deny"),
            ):
                with self.subTest(action=action, repo=repo, owner=owner):
                    args = {"repo": str(repo), "action": action,
                            "branch": parent if action == "open" else child, **options}
                    argv, _ = mcp_args_to_cli_argv("delegate", args)
                    source = shlex.join([*self.cli, *argv])
                    self.binding.active_branch.return_value = BranchInstanceSnapshot(ref, "instance", coordinator=owner)
                    for inspect, inputs in ((self.shell, (source,)), (self.inspect, (tool, args))):
                        self.binding.reset_mock()
                        self.assertEqual(inspect(*inputs), expected)
                        if repo == self.repo:
                            self.binding.active_branch.assert_called_once_with(repo, parent)
                        else:
                            self.binding.active_branch.assert_not_called()
                        self.assertEqual(inspect(*inputs, child=True), "deny")

    def test_ordinary_commands_and_nested_delegations_reject_reserved_names_before_lookup(self):
        branch = "feat/plan--dep-update"
        for command, options in (
            ("branch", dict(coordinator="codex", goal="Test", gate="true")),
            ("review", {}), ("merge-main", dict(verified_sha=self.sha)),
            ("wait", dict(lease_ids=["one"])), ("abort", dict(lease_id="one")),
            ("submit", dict(request_id="req", allow=["src/**"])),
        ):
            args = {"repo": str(self.repo), "branch": branch, **options}
            argv, _ = mcp_args_to_cli_argv(command, args)
            for tool, payload in (
                ("run_command", {"command": shlex.join([*self.cli, *argv])}), (mcp_tool_name(command), args),
            ):
                with self.subTest(command=command, options=options, tool=tool):
                    agy = HostToolRequest(tool, payload, cwd=str(self.repo), last_user_input="Root")
                    codex = HostToolRequest("Bash" if tool == "run_command" else tool, payload,
                                            cwd=str(self.repo), workspace=str(self.repo))
                    for verdict in (self.guard.evaluate_host_tool(agy, branch_binding=self.binding),
                                    self.guard.inspect_codex_tool(codex, subagent=False, branch_binding=self.binding)):
                        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.branch_protect"))
        for argv, args in (
            (
                ["delegate", "--action=open", f"--branch={branch}", "--deputy-id=docs",
                 "--allow=docs/**", "--goal=Docs", "--gate=true", "--", str(self.repo)],
                {"repo": str(self.repo), "branch": branch, "action": "open",
                 "deputy_id": "docs", "goal": "Docs", "gate": "true", "allow": ["docs/**"]},
            ),
            (
                ["delegate", "--action=abort", f"--branch={branch}--dep-docs", "--", str(self.repo)],
                {"repo": str(self.repo), "branch": branch + "--dep-docs", "action": "abort"},
            ),
        ):
            for tool, payload in (
                ("run_command", {"command": shlex.join([*self.cli, *argv])}), ("bbx_delegate", args),
            ):
                with self.subTest(argv=argv, tool=tool):
                    agy = HostToolRequest(tool, payload, cwd=str(self.repo), last_user_input="Root")
                    codex = HostToolRequest("Bash" if tool == "run_command" else tool, payload,
                                            cwd=str(self.repo), workspace=str(self.repo))
                    for verdict in (self.guard.evaluate_host_tool(agy, branch_binding=self.binding),
                                    self.guard.inspect_codex_tool(codex, subagent=False, branch_binding=self.binding)):
                        self.assertEqual(verdict.action, "deny")
                        self.assertIn(verdict.rule, ("guard:host.invalid_request", "guard:host.branch_protect"))
        self.binding.resolve_child_worktree.assert_not_called()
        self.binding.active_branch.assert_not_called()

    def test_delegate_abort_requires_registered_parent_binding(self):
        args = {"repo": str(self.repo), "action": "abort", "branch": self.branch + "--dep-docs"}
        argv, _ = mcp_args_to_cli_argv("delegate", args)
        self.binding.active_branch.return_value = BranchInstanceSnapshot(
            BranchRef("refs/heads/" + self.branch), "instance", coordinator="codex",
        )
        for status in (None, BranchWorktreeStatus(
            self.repo.parent / "child", True, delegation_id="docs", delegation_state="ACTIVE",
            delegation_parent_ref="refs/heads/feat/other",
        )):
            self.binding.resolve_child_worktree.return_value = status
            self.assertEqual(self.shell(shlex.join([*self.cli, *argv])), "deny")
            self.assertEqual(self.inspect("mcp__bbx__bbx_delegate", args), "deny")

    def test_patch_checks_every_target_and_rename_destination(self):
        for record, action in (
            ("*** Update File: ok.txt\n*** Move to: moved.txt", "abstain"),
            ("*** Add File: a\n+hi\n*** Delete File: ~/.ssh/key", "deny"),
            ("*** Update File: ok.txt\n*** Move to: ~/.codex/config.toml", "deny"),
            (f"*** Add File: {WORKTREE_ROOT_PREFIX}test/run/wt-one/entry", "deny"),
            ("*** Add File: .jj/store", "deny"), ("*** Move to: .task-tmp/scope.json", "deny"),
            ("*** Add File: .git/config", "deny"), ("*** Bad: entry", "deny"), ("", "deny"),
        ):
            patch = f"*** Begin Patch\n{record}\n*** End Patch"
            self.assertEqual(self.inspect("apply_patch", {"command": patch}), action, record)

    def test_command_and_mcp_restrictions(self):
        self.assertEqual(self.shell("git status"), "abstain")
        self.assertEqual(self.shell("python3 -B -m assembly.bbx_cli branch . --branch feat/a --goal test --gate true"),
                         "deny")
        self.assertEqual(self.shell("git push"), "force_ask")
        self.assertEqual(self.shell("git push && cat ~/.netrc"), "deny")
        self.assertEqual(self.shell(""), "deny")
        self.assertEqual(self.inspect("mcp__other__list", {}), "abstain")
        self.assertEqual(self.inspect("mcp__bbx__bbx_lead", {}), "deny")
        self.assertEqual(self.inspect("mcp__bbx__bbx_work", {"repo": str(self.repo)}), "deny")
