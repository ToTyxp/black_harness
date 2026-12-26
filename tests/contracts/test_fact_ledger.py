"""Contract exams for local fact persistence and path-free outbound allowlist projection."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest

from boxes.fact_ledger import FactLedger, to_outbound_allowlist_record
from contracts.ports.ledger_contract import FactEventInput, FactLedgerPort


class FactLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ledger"
        self.events = self.root / "events"
        self.ledger: FactLedgerPort = FactLedger(self.root)

    def test_poisoned_records_are_skipped_by_summary(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2026-01-01.jsonl"
        daily.write_bytes(
            b'{"repo_hash":"r","action":"first"}\n'
            b'{"repo_hash":"r","x":1,"x":2}\n'
            b'{"repo_hash":"r","x":NaN}\n'
            b'{"repo_hash":"r","x":1e999}\n'
            b'{"repo_hash":"r","action":"last"}\n'
        )
        self.assertEqual(self.ledger.summarize_recent().total_events, 2)

    def test_private_append_recovers_incomplete_tail(self):
        event = FactEventInput("runtime_hook", "probe", 0)
        first = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        self.assertEqual(stat.S_IMODE(self.events.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(daily.stat().st_mode), 0o600)
        self.assertTrue(stat.S_ISREG(daily.stat().st_mode))
        with daily.open("ab") as stream:
            stream.write(b'{"raw_diag":"interrupted ' + b"X" * 70000)
        self.assertEqual(self.ledger.summarize_recent().total_events, 1)

        second = self.ledger.append_event(event)
        records = [json.loads(line) for line in daily.read_bytes().splitlines()]
        self.assertEqual([record["event_id"] for record in records], [first, second])

    def test_provider_allowlist_applies_to_storage_and_untrusted_projection(self):
        providers = ("codex", "agy", None, "/private/session")
        for provider in providers:
            self.ledger.append_event(FactEventInput("other", "probe", 0, provider=provider))
        records = [
            json.loads(line) for daily in sorted(self.events.glob("*.jsonl"))
            for line in daily.read_bytes().splitlines()
        ]
        for provider, local in zip(providers, records, strict=True):
            projected = to_outbound_allowlist_record({**local, "provider": provider})
            for record in (local, projected):
                if provider in ("codex", "agy"):
                    self.assertEqual(record["provider"], provider)
                else:
                    self.assertNotIn("provider", record)

    def test_work_action_is_preserved_in_storage_and_projection(self):
        event_id = self.ledger.append_event(FactEventInput("worktree_occ", "submit", 0))
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual((local["event_id"], local["action"]), (event_id, "submit"))
        record = to_outbound_allowlist_record(local)
        self.assertEqual((record["event_id"], record["action"]), (event_id, "submit"))

    def test_merge_branch_action_is_preserved_in_storage_and_projection(self):
        event_id = self.ledger.append_event(FactEventInput("worktree_occ", "merge_branch", 0))
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual((local["event_id"], local["action"]), (event_id, "merge_branch"))
        record = to_outbound_allowlist_record(local)
        self.assertEqual((record["event_id"], record["action"]), (event_id, "merge_branch"))

    def test_delegation_events_are_redacted_before_append_and_projection(self):
        secret = "/private/delegation"
        workspace = secret + "/workspace"
        actions = ("delegate_open", "delegate_shrink", "delegate_escalate",
                   "delegate_takeover", "delegate_abort")
        ids = []
        for action in actions:
            event = FactEventInput(
                "worktree_occ", action, 0, workspace=workspace, repo=secret, duration_ms=12,
                conversation_id=secret, transcript_path=secret, raw_diag=secret,
                correlation_id=secret, preflight_event_id=secret,
                metrics={"write_scope": [secret], "lock_header": secret},
                merge_telemetry={"child_branch": secret, "verified_sha": "a" * 40},
            )
            ids.append(self.ledger.append_event(event))

        rows = [json.loads(line) for daily in sorted(self.events.glob("*.jsonl"))
                for line in daily.read_bytes().splitlines()]
        for action, event_id, row in zip(actions, ids, rows, strict=True):
            projected = to_outbound_allowlist_record(row)
            for record in (row, projected):
                self.assertEqual((record["action"], record["event_id"]), (action, event_id))
                self.assertEqual(record["duration_ms"], 12)
                self.assertNotIn(secret, json.dumps(record))
                self.assertNotIn("merge_telemetry", record)
        self.assertEqual(self.ledger.summarize_recent(workspace=workspace).total_events, 5)
        self.assertEqual(self.ledger.summarize_recent(workspace=secret).total_events, 0)

    def test_delegation_replay_keeps_key_private_and_reports_one_anomaly(self):
        event = FactEventInput("bbx_cli", "delegate_abort", 1, is_anomaly=True,
                               idempotency_key="private-branch:abort")
        event_id = self.ledger.append_event(event)
        self.assertEqual(FactLedger(self.root).append_event(event), event_id)
        for path in self.events.iterdir():
            if path.is_file():
                self.assertNotIn(event.idempotency_key.encode(), path.read_bytes())
        summary = self.ledger.summarize_recent()
        self.assertEqual((summary.total_events, summary.anomaly_count), (1, 1))
        self.assertEqual(summary.recent_anomalies[0]["action"], event.action)

    def test_daily_symlink_is_neither_read_nor_appended(self):
        self.events.mkdir(parents=True)
        target = self.root / "unrelated.jsonl"
        target.write_text('{"keep":true}\n', encoding="utf-8")
        today = datetime.now(timezone.utc).date().isoformat()
        (self.events / f"{today}.jsonl").symlink_to(target)

        with self.assertRaises(OSError):
            self.ledger.append_event(FactEventInput("runtime_hook", "probe", 0))
        self.assertEqual(self.ledger.summarize_recent().total_events, 0)
        self.assertEqual(target.read_text(encoding="utf-8"), '{"keep":true}\n')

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
                     "branch": branch, "output_tokens": [path], "approval_gray": 1,
                     "suppressed_output_bytes": 2, "spawn_ms": 3, "pool_hit": True},
            merge_telemetry={"verified_sha": "a" * 40, "branch": branch, "prompt": prompt},
        )
        event_id = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual(local["local_only"]["raw_diag"], event.raw_diag)
        self.assertEqual(local["merge_telemetry"]["prompt"], prompt)

        record = to_outbound_allowlist_record(local)
        self.assertEqual(record["event_id"], event_id)
        self.assertRegex(record["repo_hash"], r"^repo_[a-f0-9]{12}$")
        self.assertEqual(record["metrics"], {
            "tok_per_sec": 24.5, "cache_hit_rate": 0.75, "input_tokens": 30, "resolved_tier": "fast",
        })
        self.assertNotIn("merge_telemetry", record)
        forged = to_outbound_allowlist_record({
            **local, "repo_hash": path, "ts_minute": path, "event_id": branch, "component": prompt,
            "action": branch, "anomaly_type": prompt, "exit_code": prompt, "duration_ms": True,
            "metrics": {"tok_per_sec": float("nan"), "elapsed_sec": float("inf")},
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

    def test_cache_hit_rate_enforces_unit_interval_across_projection_summary_and_delegation(self):
        other = {"tok_per_sec": 11, "elapsed_sec": 2, "parallel_speedup_ratio": 3.5}
        for rate in (0, 0.0, 0.5, 1, 1.0):
            with self.subTest(rate=rate):
                metrics = {**other, "cache_hit_rate": rate}
                projected = to_outbound_allowlist_record({"metrics": metrics})
                self.assertEqual(projected["metrics"], metrics)
                self.assertIs(type(projected["metrics"]["cache_hit_rate"]), type(rate))
        for rate in (-0.01, 1.000001, 1.01, 3, True, False, float("nan"), float("inf")):
            with self.subTest(rate=rate):
                projected = to_outbound_allowlist_record({"metrics": {**other, "cache_hit_rate": rate}})
                self.assertEqual(projected["metrics"], other)

        def snapshot():
            return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                    for path in self.events.glob("*.jsonl")}

        for rate in (3, 1.01):
            with self.subTest(rate=rate):
                workspace = str(self.root / str(rate))
                self.ledger.append_event(FactEventInput(
                    "codex_runner", "turn_preflight", 0, workspace=workspace,
                    metrics={"tok_per_sec": 4.0, "cache_hit_rate": 0.5},
                ))
                metrics = {"tok_per_sec": 11.0, "cache_hit_rate": rate}
                failed = self.ledger.append_event(FactEventInput(
                    "codex_runner", "turn_failed", 1, workspace=workspace, is_anomaly=True,
                    metrics=metrics,
                ))
                delegated = self.ledger.append_event(FactEventInput(
                    "worktree_occ", "delegate_open", 0, metrics=metrics,
                ))
                before = snapshot()
                stored = {row["event_id"]: row["metrics"] for data, _ in before.values()
                          for row in map(json.loads, data.splitlines())}
                self.assertEqual(stored[failed], metrics)
                self.assertEqual(stored[delegated], {"tok_per_sec": 11.0})

                summary = self.ledger.summarize_recent(workspace=workspace, limit=1)
                self.assertEqual(snapshot(), before)
                self.assertEqual((summary.total_events, summary.anomaly_count), (2, 1))
                self.assertEqual((summary.avg_tok_per_sec, summary.cache_hit_rate), (7.5, 0.5))
                self.assertEqual(summary.recent_anomalies[0]["metrics"], {"tok_per_sec": 11.0})

    def test_merge_projection_validates_full_commit_oids(self):
        sha = "Ab" * 32
        event = {
            "component": "worktree_occ", "action": "merge_main", "exit_code": 0,
            "merge_telemetry": {"verified_sha": sha, "branch": "feat/private"},
        }
        self.assertEqual(to_outbound_allowlist_record(event)["merge_telemetry"], {"verified_sha": sha.lower()})

        for invalid in (None, {}, [], {"verified_sha": True}, {"verified_sha": 123},
                        {"verified_sha": sha[:12]}, {"verified_sha": "g" * 40},
                        {"verified_sha": sha + "\n"}, {"verified_sha": "/private/repo"}):
            with self.subTest(merge_telemetry=invalid):
                self.assertNotIn("merge_telemetry", to_outbound_allowlist_record({
                    **event, "merge_telemetry": invalid,
                }))

    def test_post_tool_merge_projection_requires_a_successful_merge_marker(self):
        sha = "a" * 40
        merge = {"verified_sha": sha, "subcommand": "merge-main", "raw_diag": "private text"}
        event = {
            "component": "runtime_hook", "action": "post_tool_bbx", "exit_code": 0,
            "merge_telemetry": merge,
        }
        self.assertEqual(to_outbound_allowlist_record(event)["merge_telemetry"], {
            "verified_sha": sha, "subcommand": "merge-main",
        })
        for overrides in (
            {"merge_telemetry": {"verified_sha": sha}},
            {"merge_telemetry": {**merge, "subcommand": "feat/private"}},
            {"exit_code": 1},
            {"exit_code": False},
            {"is_anomaly": True},
            {"action": "land_batch"},
            {"component": "worktree_occ"},
        ):
            with self.subTest(overrides=overrides):
                self.assertNotIn("merge_telemetry", to_outbound_allowlist_record({**event, **overrides}))

    def test_batch_scorecard_and_turn_anomalies_are_projected(self):
        path = "/private/workspace/swarm-project"
        cases = (
            ("bbx_cli", "run_batch", "NONE", {
                "batch_wall_ms": 1500, "critical_path_ms": 1000, "coordinator_wakeups": 2,
                "auto_healed_slices": 0, "loop_breakers_tripped": 1, "parallel_speedup_ratio": 1.25,
            }),
            ("codex_runner", "turn_failed", "TURN_TIMEOUT", {
                "partial_output_bytes": 42, "idle_for_sec": 1.5,
                "step_count": 4, "elapsed_sec": 2.5, "effort": "xhigh", "last_tool_kind": "commandExecution",
            }),
            ("codex_runner", "turn_failed", "TURN_LOOP_BREAKER", {
                "step_count": 0, "elapsed_sec": 0, "effort": "max", "last_tool_kind": "none",
            }),
        )
        event_ids = []
        for component, action, anomaly_type, metrics in cases:
            is_anomaly = anomaly_type != "NONE"
            event_ids.append(self.ledger.append_event(FactEventInput(
                component, action, int(is_anomaly), is_anomaly=is_anomaly, anomaly_type=anomaly_type,
                workspace=path, repo=path, raw_diag=path, metrics={**metrics, "cwd": path},
            )))

        local_records = (
            json.loads(line)
            for daily in sorted(self.events.glob("*.jsonl"))
            for line in daily.read_bytes().splitlines()
        )
        batch = [to_outbound_allowlist_record(local) for local in local_records]
        for record, event_id, case in zip(batch, event_ids, cases, strict=True):
            component, action, anomaly_type, metrics = case
            with self.subTest(action=action, anomaly_type=anomaly_type):
                self.assertEqual(record["event_id"], event_id)
                self.assertEqual(record["component"], component)
                self.assertEqual(record["action"], action)
                self.assertEqual(record["anomaly_type"], anomaly_type)
                self.assertEqual(record["metrics"], metrics)
        self.assertNotIn(path, json.dumps(batch, allow_nan=False))

    def test_swarm_metrics_reject_invalid_values(self):
        counters = (
            "step_count", "batch_wall_ms", "critical_path_ms", "coordinator_wakeups",
            "auto_healed_slices", "loop_breakers_tripped", "partial_output_bytes",
        )
        measurements = ("idle_for_sec", "elapsed_sec", "parallel_speedup_ratio")
        path = "/private/workspace/tool"
        for invalid in (float("nan"), float("inf"), float("-inf"), True, -1, 2**63, path):
            with self.subTest(invalid=invalid):
                record = to_outbound_allowlist_record({"metrics": dict.fromkeys(counters + measurements, invalid)})
                self.assertEqual(record["metrics"], {})
        record = to_outbound_allowlist_record({
            "metrics": {**dict.fromkeys(counters, 1.5), "last_tool_kind": path, "effort": path},
        })
        self.assertEqual(record["metrics"], {})

    def test_repo_hash_canonicalizes_existing_symlink_paths(self):
        real_repo = self.root / "real-repo"
        real_repo.mkdir(parents=True)
        link_repo = self.root / "link-repo"
        link_repo.symlink_to(real_repo)
        self.ledger.append_event(
            FactEventInput("codex_runner", "turn_failed", 1, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
                           workspace=str(real_repo), repo=str(real_repo), raw_diag="from real")
        )
        self.ledger.append_event(
            FactEventInput("codex_runner", "turn_failed", 1, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
                           workspace=str(link_repo), repo=str(link_repo), raw_diag="from link")
        )
        items = self.ledger.summarize_recent().recent_anomalies
        expected = "repo_" + sha256(os.fsencode(real_repo.resolve())).hexdigest()[:12]
        self.assertEqual([item["repo_hash"] for item in items], [expected, expected])

    def test_repo_hash_preserves_filesystem_bytes(self):
        repo = os.fsdecode(b"/workspace/repo-\xff")
        self.ledger.append_event(FactEventInput("bbx_cli", "probe", 0, repo=repo))
        (daily,) = self.events.glob("*.jsonl")
        self.assertEqual(json.loads(daily.read_bytes())["repo_hash"],
                         "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12])


if __name__ == "__main__":
    unittest.main()
