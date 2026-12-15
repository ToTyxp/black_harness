"""Contract exams for read-only AGY planner usage and keyed ledger replay."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from assembly.runtime_hook import handle_post_tool_use, handle_stop
from boxes.fact_ledger import FactLedger, iter_agy_events, to_outbound_allowlist_record


class AgyMeterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "transcript.jsonl"
        self.row = {
            "type": "PLANNER_RESPONSE", "step_index": 0, "created_at": "2026-12-14T01:19:37Z",
            "input_tokens": 101, "cache_read_tokens": 73, "output_tokens": 9,
            "content": "private text", "thinking": "private text",
        }

    def write_rows(self, *rows):
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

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

    def test_read_only_usage_and_nulls_survive_append_and_projection(self):
        self.write_rows({"type": "USER_INPUT"}, self.row, {**self.row, "type": "TOOL_RESULT"})
        self.path.chmod(0o640)

        def snapshot():
            return [(p.name, p.stat().st_mode, p.stat().st_mtime_ns, p.read_bytes())
                    for p in self.path.parent.iterdir()]

        before = snapshot()
        event, = iter_agy_events(self.path, session_id="session-A")
        self.assertEqual(snapshot(), before)
        self.assertEqual((event.provider, event.action), ("agy", "agy_response"))
        self.assertEqual(event.idempotency_key, "agy:session-A:2026-12-14T01:19:37Z:0")
        usage = {
            "input_tokens": 101, "cached_input_tokens": 73, "output_tokens": 9,
            "reasoning_tokens": None, "response_duration_ms": None,
        }
        self.assertEqual(event.metrics, {**usage, "created_at": self.row["created_at"]})
        root = self.path.parent / "ledger"
        FactLedger(root).append_event(event)
        daily, = (root / "events").glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual(local["metrics"], event.metrics)
        self.assertNotIn("private text", json.dumps(local))
        projected = to_outbound_allowlist_record(local)
        self.assertEqual(projected["metrics"], usage)
        self.assertEqual(projected["provider"], "agy")
        self.assertNotIn("session-A", json.dumps(projected))

    def test_replay_distinguishes_session_timestamp_and_step(self):
        self.write_rows(self.row, {**self.row, "step_index": 1},
                        {**self.row, "created_at": "2026-12-14T01:19:38Z"})
        ledger = FactLedger(self.path.parent / "ledger")

        def append(session):
            return [ledger.append_event(e) for e in iter_agy_events(self.path, session_id=session)]

        first = append("A")
        self.assertEqual(append("A"), first)
        self.assertEqual(len(set(first + append("B"))), 6)
        self.assertEqual(ledger.summarize_recent().total_events, 6)

    def test_invalid_identity_and_incomplete_tail_are_skipped(self):
        self.write_rows({**self.row, "step_index": False}, {**self.row, "created_at": ""},
                        {**self.row, "input_tokens": -1, "cache_read_tokens": True, "output_tokens": 0})
        with self.path.open("ab") as stream:
            stream.write(b"invalid\n" + json.dumps(self.row).encode())
        event, = iter_agy_events(self.path, session_id="A")
        self.assertIsNone(event.metrics["input_tokens"])
        self.assertIsNone(event.metrics["cached_input_tokens"])
        self.assertEqual(event.metrics["output_tokens"], 0)

    def test_meter_reports_only_corrupt_complete_records(self):
        self.write_rows({"type": "USER_INPUT"}, self.row)
        with self.path.open("ab") as stream:
            stream.write(b'invalid\n\xff\n[]\n{"unfinished":')
        counts = []
        event, = iter_agy_events(self.path, session_id="A", on_corrupt=counts.append)
        self.assertEqual(event.metrics["input_tokens"], 101)
        self.assertEqual(counts, [3])
