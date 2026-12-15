"""Relay tools and the declarative AGY launcher use one restricted interface."""

import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from boxes.agy_relay import _report
from boxes.security_guard import SecurityGuard
from contracts.guard_contract import BranchBindingLookup, BranchWorktreeStatus, HostToolRequest
from contracts.lead_contract import LEAD_TIERS, RELAY_AGENT, RELAY_RESUME, SQUAD_AGENT
from vocab import BbxError


class RelayTests(unittest.TestCase):
    prompt = '[SUBAGENT_LOCK role=squad_lead branch=feat/a repo="/project a" protect=docs/**]'

    def setUp(self):
        self.binding = Mock(spec=BranchBindingLookup)
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(Path("/child"), True, ("docs/**",))
        self.entry = dict(bbx_relay="start", tier="flash", lock=self.prompt)
        self.args = dict(TypeName=SQUAD_AGENT, Model="flash", Prompt=self.prompt)

    def verdict(self, name, args):
        req = HostToolRequest(name, args, cwd="/project a", last_user_input=json.dumps(self.entry))
        return SecurityGuard().evaluate_host_tool(req, branch_binding=self.binding).action

    def test_indented_final_report_after_progress(self):
        response = 'Working...\n{"progress": 1}\n```json\n  {\n    "result": {"ok": true}\n  }\n```'
        self.assertEqual(json.loads(_report(response)), {"result": {"ok": True}})
        with self.assertRaises(BbxError):
            _report(response + "\ntrailing text")

    def test_agent_declares_communication_only(self):
        path = Path(__file__).resolve().parents[2] / "boxes/conductor/agents" / (RELAY_AGENT + ".md")
        doc = path.read_text()
        for anchor in (SQUAD_AGENT, "mainAgent: true", "subagent: false", "tools: [invoke_subagent, send_message]"):
            self.assertIn(anchor, doc)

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
