"""Contract exams for read-only AGY planner usage and keyed ledger replay."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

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

    def test_stop_replays_one_materialized_batch_without_pointer_lookups(self):
        self.path.write_text("".join(json.dumps({
            "type": "PLANNER_RESPONSE", "step_index": index, "created_at": "2026-12-15T01:15:07Z",
        }) + "\n" for index in range(2)))
        ledger = FactLedger(self.path.parent / "ledger")
        payload = json.dumps({
            "conversationId": "session-A", "transcriptPath": str(self.path),
            "workspace": str(self.path.parent), "lastUserInput": "/plan",
        })
        with (patch.object(ledger, "append_events", wraps=ledger.append_events) as batch,
              patch.object(ledger, "has_preflight_event") as lookup):
            for _ in range(2):
                handle_stop(payload, SimpleNamespace(ledger=ledger))
            lookup.assert_not_called()
            self.assertEqual(batch.call_count, 2)
            for args, _ in batch.call_args_list:
                self.assertEqual([event.action for event in args[0]], ["agy_response"] * 2)
        self.assertEqual(ledger.summarize_recent().total_events, 3)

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
        self.assertNotIn("preflight_event_id", pointer)
        self.assertEqual(pointer["idempotency_key"], "plan_sess_session-A")
