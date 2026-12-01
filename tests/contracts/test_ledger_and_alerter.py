"""Contract exams for local fact persistence and independent anomaly triage."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from boxes.fact_ledger import FactLedger, to_outbound_allowlist_record
from boxes.triage_alerter import TriageAlerter, render_launchd_plist
from contracts.ledger_contract import FactEventInput, FactLedgerPort

TRIAGE_SCRIPTS = Path(__file__).resolve().parents[2] / "boxes" / "triage_alerter"


class FactLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ledger"
        self.events = self.root / "events"
        self.ledger: FactLedgerPort = FactLedger(self.root)

    def test_private_append_recovers_incomplete_tail_and_keeps_cursor(self):
        event = FactEventInput("runtime_hook", "probe", 0)
        first = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        self.assertEqual(stat.S_IMODE(self.events.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(daily.stat().st_mode), 0o600)
        self.assertTrue(stat.S_ISREG(daily.stat().st_mode))
        batch, cursor = self.ledger.read_outbound_allowlist_batch(limit=1)
        self.assertEqual([record["event_id"] for record in batch], [first])
        with daily.open("ab") as stream:
            stream.write(b'{"raw_diag":"interrupted ' + b"X" * 70000)
        self.assertEqual(self.ledger.read_outbound_allowlist_batch(since_cursor=cursor), ((), cursor))

        second = self.ledger.append_event(event)
        records = [json.loads(line) for line in daily.read_bytes().splitlines()]
        self.assertEqual([record["event_id"] for record in records], [first, second])
        batch, after = self.ledger.read_outbound_allowlist_batch(since_cursor=cursor)
        self.assertEqual([record["event_id"] for record in batch], [second])
        self.assertEqual(self.ledger.read_outbound_allowlist_batch(since_cursor=after), ((), after))

    def test_daily_symlink_is_neither_read_nor_appended(self):
        self.events.mkdir(parents=True)
        target = self.root / "unrelated.jsonl"
        target.write_text('{"keep":true}\n', encoding="utf-8")
        today = datetime.now(timezone.utc).date().isoformat()
        (self.events / f"{today}.jsonl").symlink_to(target)

        with self.assertRaises(OSError):
            self.ledger.append_event(FactEventInput("runtime_hook", "probe", 0))
        self.assertEqual(self.ledger.read_outbound_allowlist_batch(), ((), ""))
        self.assertEqual(target.read_text(encoding="utf-8"), '{"keep":true}\n')

    def test_preflight_deduplication_survives_new_instances_and_concurrent_writes(self):
        event = FactEventInput("codex_runner", "turn_preflight", 1, preflight_event_id="preflight-1")
        self.assertFalse(self.ledger.has_preflight_event("preflight-1"))
        ready = Barrier(4)

        def append(_):
            ready.wait(timeout=5)
            return FactLedger(self.root).append_event(event)

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(append, range(8)))
        self.assertEqual(len(set(ids)), 1)
        reopened: FactLedgerPort = FactLedger(self.root)
        self.assertTrue(reopened.has_preflight_event("preflight-1"))
        self.assertTrue(reopened.has_preflight_event(ids[0]))
        followup = FactEventInput("runtime_hook", "post_tool_bbx", 1, preflight_event_id=ids[0])
        self.assertEqual(reopened.append_event(followup), ids[0])
        self.assertEqual(reopened.summarize_recent().total_events, 1)

    def test_local_diagnostics_and_strict_outbound_allowlist(self):
        path = "/private/workspace/secret-project"
        prompt = "confidential prompt 独立标记"
        branch = "feature/private-branch"
        event = FactEventInput(
            "codex_runner", "turn_failed", 1, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
            workspace=path, repo=path, conversation_id=prompt, transcript_path=f"{path}/transcript.jsonl",
            raw_diag=f"{prompt}\n{path}\n{branch}", duration_ms=12, preflight_event_id=branch,
            metrics={"model": "gpt-private-tag", "tok_per_sec": 24.5, "cache_hit_rate": 0.75,
                     "input_tokens": 30, "resolved_tier": "fast", "requested_tier": branch,
                     "branch": branch, "output_tokens": [path], "suppressed_output_bytes": 2**64},
            merge_telemetry={"runs_landed": 2, "instance_bound": True, "intent_source_kind": "user_confirmed",
                             "prompt": prompt, "refs": {"branch": branch}},
        )
        event_id = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual(local["local_only"]["raw_diag"], event.raw_diag)
        self.assertEqual(local["merge_telemetry"]["prompt"], prompt)

        (record,), _ = self.ledger.read_outbound_allowlist_batch()
        self.assertEqual(record, to_outbound_allowlist_record(local))
        self.assertEqual(record["event_id"], event_id)
        self.assertRegex(record["repo_hash"], r"^repo_[a-f0-9]{12}$")
        self.assertEqual(record["metrics"], {
            "tok_per_sec": 24.5, "cache_hit_rate": 0.75, "input_tokens": 30, "resolved_tier": "fast",
        })
        self.assertEqual(record["merge_telemetry"], {
            "runs_landed": 2, "instance_bound": True, "intent_source_kind": "user_confirmed",
        })
        forged = to_outbound_allowlist_record({
            **local, "repo_hash": path, "ts_minute": path, "event_id": branch, "component": prompt,
            "action": branch, "anomaly_type": prompt, "exit_code": prompt, "duration_ms": True,
            "metrics": {"tok_per_sec": float("nan"), "spawn_ms": float("inf")},
        })
        self.assertEqual(forged["event_id"], "")
        self.assertEqual(forged["repo_hash"], "unknown")
        self.assertEqual(forged["metrics"], {})
        outbound = json.dumps([record, forged], ensure_ascii=False, allow_nan=False)
        for secret in (path, prompt, branch, "gpt-private-tag", "local_only", "preflight_event_id"):
            self.assertNotIn(secret, outbound)

        summary = self.ledger.summarize_recent(workspace=path, limit=1)
        self.assertEqual((summary.total_events, summary.anomaly_count), (1, 1))
        self.assertEqual(summary.recent_anomalies, (record,))
        self.assertEqual((summary.avg_tok_per_sec, summary.cache_hit_rate), (24.5, 0.75))
        self.assertEqual(self.ledger.summarize_recent(workspace="different").total_events, 0)

    def test_prune_removes_only_expired_daily_regular_files(self):
        self.ledger.append_event(FactEventInput("bbx_cli", "probe", 0))
        today = datetime.now(timezone.utc).date()
        expired = self.events / f"{today - timedelta(days=31)}.jsonl"
        boundary = self.events / f"{today - timedelta(days=30)}.jsonl"
        unrelated = self.events / "backup.jsonl"
        symlink = self.events / "2000-01-01.jsonl"
        for path in (expired, boundary, unrelated):
            path.touch()
        symlink.symlink_to(unrelated)
        self.assertEqual(self.ledger.prune_expired(), 1)
        self.assertFalse(expired.exists())
        self.assertTrue(boundary.exists())
        self.assertTrue(symlink.is_symlink())
        self.assertTrue(unrelated.exists())


class TriageAlerterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state_dir = self.root / "triage"
        self.ledger: FactLedgerPort = FactLedger(self.root / "ledger")
        self.event = FactEventInput(
            "codex_runner", "turn_failed", 1, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
            workspace="/private/repo", raw_diag="Private diagnostic and refs/heads/feature-branch",
        )

    def test_incremental_grouping_cooldown_and_ticket_resolution(self):
        current_time = [1_800_000_000.0]
        delivered = []
        alerter = TriageAlerter(
            self.ledger, self.state_dir, cooldown_sec=60, notify=delivered.append, clock=lambda: current_time[0],
        )
        first = self.ledger.append_event(self.event)
        self.ledger.append_event(FactEventInput("runtime_hook", "probe", 0))
        second = self.ledger.append_event(self.event)
        report = alerter.run_once()
        self.assertEqual((report["new_events"], report["anomalies"], report["new_tickets"]), (3, 2, 1))
        self.assertEqual(report["alerts"], delivered)
        (alert,) = delivered
        self.assertEqual((alert["kind"], alert["occurrence_count"]), ("initial", 2))
        ticket_id = alert["ticket_id"]
        self.assertEqual(alerter.run_once()["new_events"], 0)

        current_time[0] += 59
        third = self.ledger.append_event(self.event)
        alerter = TriageAlerter(
            self.ledger, self.state_dir, cooldown_sec=60, notify=delivered.append, clock=lambda: current_time[0],
        )
        report = alerter.run_once()
        self.assertEqual((report["new_tickets"], report["suppressed_alerts"], report["alerts"]), (0, 1, []))
        (ticket,) = alerter.list_open_tickets()
        self.assertEqual(ticket["event_ids"], [first, second, third])
        self.assertEqual(ticket["occurrence_count"], 3)

        current_time[0] += 1
        self.ledger.append_event(self.event)
        (reminder,) = alerter.run_once()["alerts"]
        self.assertEqual((reminder["ticket_id"], reminder["kind"], reminder["occurrence_count"]), (ticket_id, "reminder", 4))
        note = "fixed locally at /private/fix"
        resolution = alerter.resolve_ticket(ticket_id, commit_sha="a" * 40, note=note)
        self.assertEqual((resolution["status"], resolution["resolved_by_commit"], resolution["note"]),
                         ("RESOLVED", "a" * 40, note))
        self.assertEqual(alerter.list_open_tickets(), ())
        self.assertEqual(alerter.run_once()["alerts"], [])
        with self.assertRaises(ValueError):
            alerter.resolve_ticket(ticket_id)

        self.ledger.append_event(self.event)
        (reopened,) = alerter.run_once()["alerts"]
        self.assertNotEqual(reopened["ticket_id"], ticket_id)
        self.assertEqual(reopened["fingerprint"], reminder["fingerprint"])
        outbound = json.dumps(delivered)
        for secret in ("/private/", "Private diagnostic", "refs/heads/", note):
            self.assertNotIn(secret, outbound)
        self.assertEqual(stat.S_IMODE((self.state_dir / "inbox.json").stat().st_mode), 0o600)

    def test_failed_notification_retries_with_stable_id_and_without_replaying_events(self):
        self.ledger.append_event(self.event)
        attempts = []

        def fail(alert):
            attempts.append(alert)
            raise OSError("delivery failed")

        alerter = TriageAlerter(self.ledger, self.state_dir, notify=fail)
        with self.assertRaisesRegex(OSError, "delivery failed"):
            alerter.run_once()
        (ticket,) = alerter.list_open_tickets()
        self.assertEqual(ticket["occurrence_count"], 1)

        alerter = TriageAlerter(self.ledger, self.state_dir, notify=attempts.append)
        retry = alerter.run_once()
        self.assertEqual((retry["new_events"], retry["new_tickets"]), (0, 0))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(alerter.run_once()["alerts"], [])

    def test_launchagent_uses_standalone_scanner_and_resolver(self):
        self.ledger.append_event(self.event)
        (record,), _ = self.ledger.read_outbound_allowlist_batch()
        source = self.root / "outbound & alerts.jsonl"
        untrusted = {**record, "repo_hash": "/private/forged", "local_only": {"raw_diag": "secret"}}
        source.write_text(json.dumps(untrusted), encoding="utf-8")
        script = TRIAGE_SCRIPTS / "alerter.py"
        resolver = TRIAGE_SCRIPTS / "resolve_ticket.py"
        for path in (script, resolver):
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
        plist = plistlib.loads(render_launchd_plist(script, 1234, state_dir=self.state_dir, input_path=source))
        self.assertEqual(plist["Label"], "com.gemini-codex.triage-mailer")
        self.assertEqual(plist["StartInterval"], 1234)
        self.assertTrue(plist["RunAtLoad"])
        self.assertIn(str(script), plist["ProgramArguments"])

        def run(argv):
            output = subprocess.check_output(argv, cwd=self.root, text=True)
            self.assertNotIn("/private/", output)
            self.assertNotIn("secret", output)
            return json.loads(output)

        self.assertEqual(run(plist["ProgramArguments"])["new_events"], 0)
        with source.open("a", encoding="utf-8") as stream:
            stream.write("\n")
        (alert,) = run(plist["ProgramArguments"])["alerts"]
        self.assertEqual(alert["repo_hash"], "unknown")
        resolve_argv = [sys.executable, "-B", str(resolver), "--state-dir", str(self.state_dir)]
        listed = run([*resolve_argv, "list"])
        self.assertEqual(listed["open_tickets"][0]["ticket_id"], alert["ticket_id"])
        result = run([*resolve_argv, "resolve", "--ticket-id", alert["ticket_id"], "--note", "handled"])
        self.assertEqual(result["status"], "RESOLVED")
        self.assertEqual(run([*resolve_argv, "list"])["open_count"], 0)
        self.assertEqual(run(plist["ProgramArguments"])["alerts"], [])
