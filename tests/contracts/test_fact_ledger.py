"""Contract exams for local fact persistence and path-free outbound allowlist projection."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from boxes.fact_ledger import FactLedger, to_outbound_allowlist_record
from contracts.ledger_contract import FactEventInput, FactLedgerPort


class FactLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ledger"
        self.events = self.root / "events"
        self.ledger: FactLedgerPort = FactLedger(self.root)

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

    def test_work_action_is_preserved_in_storage_and_projection(self):
        event_id = self.ledger.append_event(FactEventInput("worktree_occ", "work", 0))
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual((local["event_id"], local["action"]), (event_id, "work"))
        record = to_outbound_allowlist_record(local)
        self.assertEqual((record["event_id"], record["action"]), (event_id, "work"))

    def test_merge_branch_action_is_preserved_in_storage_and_projection(self):
        event_id = self.ledger.append_event(FactEventInput("worktree_occ", "merge_branch", 0))
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual((local["event_id"], local["action"]), (event_id, "merge_branch"))
        record = to_outbound_allowlist_record(local)
        self.assertEqual((record["event_id"], record["action"]), (event_id, "merge_branch"))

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
            "auto_healed_slices", "loop_breakers_tripped",
        )
        measurements = ("elapsed_sec", "parallel_speedup_ratio")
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
