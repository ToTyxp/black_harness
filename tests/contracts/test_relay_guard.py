"""Relay tools and the declarative AGY launcher use one restricted interface."""

import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from boxes.security_guard import SecurityGuard
from contracts.ports.guard_contract import BranchBindingLookup, BranchWorktreeStatus, HostToolRequest
from contracts.ports.lead_contract import LEAD_TIERS, RELAY_RESUME, SQUAD_AGENT


class RelayGuardTests(unittest.TestCase):
    prompt = '[SUBAGENT_LOCK role=squad_lead branch=feat/a repo="/project a" protect=docs/**]'

    def setUp(self):
        self.binding = Mock(spec=BranchBindingLookup)
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(Path("/child"), True, ("docs/**",))
        self.entry = dict(bbx_relay="start", tier="flash", lock=self.prompt)
        self.args = dict(TypeName=SQUAD_AGENT, Model="flash", Prompt=self.prompt)

    def verdict(self, name, args):
        req = HostToolRequest(name, args, cwd="/project a", last_user_input=json.dumps(self.entry))
        return SecurityGuard().evaluate_host_tool(req, branch_binding=self.binding).action

    def test_only_one_matching_squad(self):
        for tier in LEAD_TIERS:
            self.entry["tier"] = tier
            args = dict(self.args, Model=tier)
            for payload in (args, {"Subagents": [args]}):
                self.assertEqual(self.verdict("invoke_subagent", payload), "abstain")
            for payload in ({"Subagents": [args, args]}, dict(args, TypeName="self"), dict(args, Prompt="other"),
                            dict(args, Model="pro"), dict(args, Workspace="/other")):
                self.assertEqual(self.verdict("invoke_subagent", payload), "deny")
        for tool in ("run_command", "edit_file", "bbx_submit", "bbx_wait", "bbx_merge_main",
                     "call_mcp_tool", "send_message"):
            self.assertEqual(self.verdict(tool, {}), "deny")
        self.binding.resolve_child_worktree.return_value = None
        self.assertEqual(self.verdict("invoke_subagent", args), "deny")

    def test_resume_only_bound_recipient_and_message(self):
        for action, message in RELAY_RESUME.items():
            self.entry.update(bbx_relay=action, recipient="original")
            self.assertEqual(self.verdict("invoke_subagent", self.args), "deny")
            args = dict(Recipient="original", Message=message)
            self.assertEqual(self.verdict("send_message", args), "abstain")
            self.assertEqual(self.verdict("send_message", dict(args, Recipient="other")), "deny")
            self.assertEqual(self.verdict("send_message", dict(args, Message="extra")), "deny")
