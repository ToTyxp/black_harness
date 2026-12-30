"""Shared fixtures for security guard contract tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from boxes.security_guard import SecurityGuard
from contracts.cli.cli_contract import mcp_args_to_cli_argv, mcp_tool_name
from contracts.ports.guard_contract import (
    BranchBindingLookup, BranchWorktreeStatus, HostToolRequest, RPC_COMMAND_APPROVAL,
    RpcApprovalRequest, SecurityGuardPort,
)
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR, BranchContract, BranchInstanceSnapshot
from vocab.ids import CHILD_WORKTREES_DIR, WORKTREE_ROOT_PREFIX, parse_branch_ref


class _SecurityGuardTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.wt = self.root / "wt-security"
        # The guard signs a future directory. The runner owns its exclusive creation.
        self.turn_tmp = Path("/bbx-turn-tmp") / self.root.name
        self.repo = self.root / "host checkout"
        self.home = self.root / "home"
        self.entry = self.home / ".gemini/config/plugins/bbx-runtime/bin/bbx"
        self.outside = self.root / "wt-other"
        self.worktrees = self.root / (WORKTREE_ROOT_PREFIX + "repo")
        self.slice = self.worktrees / "run-1/wt-security"
        self.child = self.worktrees / CHILD_WORKTREES_DIR / "feature-1234"
        for directory in (self.wt, self.repo, self.entry.parent, self.outside, self.slice / ".task-tmp", self.child):
            directory.mkdir(parents=True)
        self.entry.write_text("#!/bin/sh\n", encoding="utf-8")
        self.entry.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.guard: SecurityGuardPort = SecurityGuard()
        self.lock = f'[SUBAGENT_LOCK role=squad_lead branch=feat/topic repo="{self.repo}"]'
        self.protected_lock = self.lock[:-1] + ' protect="docs/**, Café?.md"]'
        self.binding = Mock(spec=BranchBindingLookup)
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, True)
        self.binding.run_matches_branch.return_value = True
        self.antigravity = self.home / ".gemini/antigravity"
        self.brain = self.antigravity / "brain/cid"
        self.brain.mkdir(parents=True)

    def use_symlink_home(self):
        alias = self.root / "home-link"
        alias.symlink_to(self.home, target_is_directory=True)
        self.enterContext(patch.dict(os.environ, HOME=str(alias)))
        return alias

    def host(
        self, tool="run_command", *, login="Root request", args=None, command="", cwd=None, binding=True,
        transcript_path="",
    ):
        default_cwd = self.child if login.startswith("[SUBAGENT_LOCK role=squad_lead branch=") else self.wt
        request = HostToolRequest(
            tool, {"CommandLine": command} if args is None else args,
            cwd=str(cwd or default_cwd), transcript_path=str(transcript_path),
            last_user_input=login, conversation_id="cid",
        )
        return self.guard.evaluate_host_tool(request, branch_binding=self.binding if binding is True else binding)

    def bbx(self, *words):
        return shlex.join([str(self.entry), *words])

    def mcp_calls(self, subcommand, arguments):
        tool = mcp_tool_name(subcommand)
        return (
            (tool, arguments),
            (f"bbx-runtime_bbx_{tool}", arguments),
            ("call_mcp_tool", {"ServerName": "bbx", "ToolName": tool, "Arguments": arguments}),
            ("call_mcp_tool", {"serverName": "custom_bbx", "toolName": tool, "arguments": json.dumps(arguments)}),
        )

    def assert_bbx(self, action, subcommand, arguments, *, login="Root request", binding=True,
                   cli=None, reason=None, rule=None, transcript_path=""):
        if cli is None:
            cli, _ = mcp_args_to_cli_argv(subcommand, arguments, stdin_threshold_bytes=sys.maxsize)
        calls = (("run_command", {"CommandLine": self.bbx(*cli)}), *self.mcp_calls(subcommand, arguments))
        for tool, payload in calls:
            with self.subTest(subcommand=subcommand, tool=tool):
                verdict = self.host(
                    tool, args=payload, login=login, binding=binding, transcript_path=transcript_path,
                )
                if reason is None:
                    self.assertEqual(verdict.action, action)
                else:
                    self.assertEqual((verdict.action, verdict.reason), (action, reason))
                if rule is not None:
                    self.assertEqual(verdict.rule, rule)

    def rpc(self, method=RPC_COMMAND_APPROVAL, *, readonly=True, config_dir="", policy=None, **params):
        return self.guard.evaluate_rpc_approval(RpcApprovalRequest(
            method, params, cwd=str(self.wt), repo=str(self.repo), sandbox_policy=policy,
            readonly=readonly, config_dir=str(config_dir), sandbox="readonly" if readonly else "cow",
            turn_tmp="" if readonly else str(self.turn_tmp),
        ))


class _DelegationGuardBase(_SecurityGuardTestCase):
    def setUp(self):
        super().setUp()
        self.branch = "feat/topic--dep-ui"
        self.deputy = (
            f'[SUBAGENT_LOCK role=deputy branch={self.branch} parent=feat/topic '
            f'delegation=lease-43 gen=2 repo="{self.repo}" protect=src/locked.py]'
        )
        self.dep = self.child.parent / DELEGATION_WORKTREES_DIR / "deputy"
        (self.dep / "src").mkdir(parents=True)
        self.status = BranchWorktreeStatus(
            self.dep, True, ("src/frozen.py", "src/locked.py"), base_ref="refs/heads/feat/topic",
            delegation_id="lease-43", delegation_generation=2, delegation_state="ACTIVE",
            delegation_parent_ref="refs/heads/feat/topic", allowed_scope=("src/**", "test_?.py"),
        )
        self.parent = BranchWorktreeStatus(self.child, True, active_delegation_scopes=(("src/**",),))
        self.binding.resolve_child_worktree.side_effect = lambda repo, branch: {
            "feat/topic": self.parent, self.branch: self.status,
        }.get(branch)
        self.gate = "make check"
        self.binding.active_branch.side_effect = lambda repo, branch: BranchInstanceSnapshot(
            parse_branch_ref(branch), "instance", contract=BranchContract(
                gate=self.gate, delegation_depth=int(branch == self.branch),
            ),
        )
        self.base = {"repo": str(self.repo), "branch": self.branch}
        self.submit = {**self.base, "request_id": "req", "intent": "Wire UI", "verify_cmd": "true"}
        self.launch = {"TypeName": "bbx-deputy-lead", "Prompt": self.deputy + "\nWire UI"}
