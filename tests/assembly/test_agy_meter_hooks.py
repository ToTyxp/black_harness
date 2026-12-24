"""Contract exams for read-only AGY planner usage and keyed ledger replay."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from assembly.runtime_hook import handle_post_tool_use, handle_stop
from boxes.fact_ledger import FactLedger


class AgyMeterHookTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "transcript.jsonl"

    def test_post_review_requires_explicit_success(self):
        call = {"name": "bbx_review", "args": {"repo": str(self.path.parent)}}
        for index, (result, success) in enumerate((
            ("broken", False), ("{}", False), ('{"ok":false,"ok":true}', False),
            ('{"ok":true}\nbroken', False), ('progress\n{"ok":true}', True),
            ('{"ok":true}', True), ('Command exited with code 1.\nCommand output:\n{"ok":true}', False),
        )):
            with self.subTest(result=result):
                ledger = FactLedger(self.path.parent / str(index))
                handle_post_tool_use(json.dumps({"toolCall": call, "toolResult": result}),
                                     SimpleNamespace(ledger=ledger))
                stats = ledger.summarize_recent()
                self.assertEqual((stats.total_events, stats.anomaly_count), (1, int(not success)))

    def test_stop_warns_on_unreadable_transcript_and_keeps_plan_pointer(self):
        self.path.mkdir()
        root = self.path.parent / "ledger"
        ledger = FactLedger(root)
        handle_stop(json.dumps({
            "conversationId": "session-A", "transcriptPath": str(self.path),
            "workspace": str(self.path.parent), "lastUserInput": "/plan",
        }), SimpleNamespace(ledger=ledger))
        daily, = (root / "events").glob("*.jsonl")
        warning, pointer = map(json.loads, daily.read_text().splitlines())
        self.assertEqual((warning["action"], warning["anomaly_type"]), ("stop_check", "TOOL_EXEC_ERROR"))
        self.assertIn("agy_meter", warning["local_only"]["raw_diag"])
        self.assertEqual(pointer["preflight_event_id"], "plan_sess_session-A")
