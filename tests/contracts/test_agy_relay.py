"""Relay tools and the declarative AGY launcher use one restricted interface."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from boxes.agy_relay import AgyRelay, _report
from boxes.security_guard import SecurityGuard
from contracts.ports.guard_contract import BranchBindingLookup, BranchWorktreeStatus, HostToolRequest
from contracts.ports.lead_contract import LEAD_TIERS, RELAY_AGENT, RELAY_RESUME, SQUAD_AGENT
from contracts.primitives.atomic_io import file_lock
from contracts.ports.worktree_contract import BranchContract, BranchInstanceSnapshot
from vocab import BbxError


class DispatchTests(unittest.TestCase):
    poisons = ('"x":1,"x":2', '"x":NaN', '"x":1e999')

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.relay = AgyRelay(self.repo)
        self.relay.directory.mkdir()
        self.snapshot = BranchInstanceSnapshot("refs/heads/feat/a", "instance", contract_version=2,
                                               contract=BranchContract(gate="check"), coordinator="codex")
        key = sha256(f"{self.repo}\0{self.snapshot.instance_id}".encode()).hexdigest()
        self.path = self.relay.directory / key
        self.lock = self.path.with_suffix(".lock")

    def dispatch(self):
        return self.relay.dispatch(self.repo, self.snapshot, "flash", conversation=None, action=None)

    def test_busy_sidecar_precedes_binding_read(self):
        self.path.write_text('{"x":NaN}')
        with file_lock(self.lock), self.assertRaises(BbxError) as busy:
            self.dispatch()
        self.assertEqual(busy.exception.code, "LEAD_BUSY")

    @patch("boxes.agy_relay.subprocess.Popen")
    def test_contact_replaces_binding_under_same_lock_before_result(self, popen):
        old = '{"contract_version":1}'
        self.path.write_text(old)
        session, recipient = str(uuid4()), str(uuid4())
        proc = popen.return_value.__enter__.return_value
        proc.wait.return_value = 0

        def events():
            inode = self.lock.stat().st_ino
            request = json.loads(popen.call_args.args[0][-1])
            yield json.dumps(dict(event="init", conversation_id=session, init=dict(agent=RELAY_AGENT)))
            lead = dict(type_name=SQUAD_AGENT, initial_prompt=request["lock"], conversation_id=recipient)
            step = dict(state="DONE", conversation_id=session, tool_name="invoke_subagent",
                        subagent_info=dict(subagents=[lead]))
            yield json.dumps(dict(event="step_update", step_update=step))
            self.assertEqual(self.lock.stat().st_ino, inode)
            self.assertEqual(previous.read(), old)
            self.assertEqual(json.loads(self.path.read_text()), dict(conversation=session, recipient=recipient,
                                                                     tier="flash", contract_version=2))
            with ThreadPoolExecutor(max_workers=1) as pool, self.assertRaises(BbxError) as busy:
                pool.submit(self.dispatch).result(timeout=5)
            self.assertEqual(busy.exception.code, "LEAD_BUSY")
            yield json.dumps(dict(event="result", result=dict(status="SUCCESS", conversation_id=session,
                                                              response="{}")))

        proc.stdout = events()
        with self.path.open() as previous:
            self.assertEqual(self.dispatch().recipient, recipient)
        with self.assertRaises(BbxError) as bound:
            self.dispatch()
        self.assertEqual(bound.exception.code, "LEAD_ALREADY_BOUND")
        popen.assert_called_once()

    @patch("boxes.agy_relay.subprocess.Popen")
    def test_invalid_binding_stops_before_launch(self, popen):
        for fields in self.poisons:
            raw = "{" + fields + "}"
            self.path.write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(BbxError) as error:
                self.dispatch()
            self.assertEqual(error.exception.code, "AGY_PROTOCOL_ERROR")
            self.assertEqual(self.path.read_text(), raw)
        popen.assert_not_called()

    @patch("boxes.agy_relay.subprocess.Popen")
    def test_invalid_stream_event_aborts_process(self, popen):
        proc = popen.return_value.__enter__.return_value
        for fields in self.poisons:
            proc.stdout = ['{"event":"progress",' + fields + '}']
            with self.subTest(fields=fields), self.assertRaises(BbxError) as error:
                self.dispatch()
            self.assertEqual(error.exception.code, "AGY_PROTOCOL_ERROR")
            self.assertFalse(self.path.exists())
        self.assertEqual(proc.kill.call_count, len(self.poisons))

    def test_invalid_final_report(self):
        for fields in self.poisons:
            with self.subTest(fields=fields), self.assertRaises(BbxError) as error:
                _report("{" + fields + "}")
            self.assertEqual(error.exception.code, "INVALID_LEAD_REPORT")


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
