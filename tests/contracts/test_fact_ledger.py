"""Contract exams for local fact persistence and path-free outbound allowlist projection."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from shlex import quote
import stat
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from assembly.container import build_runtime
from assembly.runtime_hook import main as hook_main
from boxes.fact_ledger import FactLedger, to_outbound_allowlist_record
from contracts.ledger_contract import FactEventInput, FactLedgerPort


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

    def test_work_action_is_preserved_in_storage_and_projection(self):
        event_id = self.ledger.append_event(FactEventInput("worktree_occ", "work", 0))
        (daily,) = self.events.glob("*.jsonl")
        local = json.loads(daily.read_bytes())
        self.assertEqual((local["event_id"], local["action"]), (event_id, "work"))
        (record,), _ = self.ledger.read_outbound_allowlist_batch()
        self.assertEqual((record["event_id"], record["action"]), (event_id, "work"))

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

        batch, _ = self.ledger.read_outbound_allowlist_batch()
        local_records = (
            json.loads(line)
            for daily in sorted(self.events.glob("*.jsonl"))
            for line in daily.read_bytes().splitlines()
        )
        for record, local, event_id, case in zip(batch, local_records, event_ids, cases, strict=True):
            component, action, anomaly_type, metrics = case
            with self.subTest(action=action, anomaly_type=anomaly_type):
                self.assertEqual(record, to_outbound_allowlist_record(local))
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

    def test_read_local_session_pointers_filters_by_action_and_repo_hash_cursor(self):
        ws_a = "/workspace/repo-a"
        ws_b = "/workspace/repo-b"
        self.ledger.append_event(FactEventInput("bbx_cli", "probe", 0, workspace=ws_a, repo=ws_a))
        e1 = self.ledger.append_event(
            FactEventInput(
                "runtime_hook",
                "stop_check",
                0,
                workspace=ws_a,
                repo=ws_a,
                conversation_id="conv-1",
                transcript_path="/brain/conv-1/.system_generated/logs/transcript.jsonl",
                raw_diag="/brain/conv-1",
                preflight_event_id="plan_sess_conv-1",
            )
        )
        self.ledger.append_event(
            FactEventInput(
                "runtime_hook",
                "stop_check",
                0,
                workspace=ws_b,
                repo=ws_b,
                conversation_id="conv-2",
                transcript_path="/brain/conv-2/.system_generated/logs/transcript.jsonl",
                raw_diag="/brain/conv-2",
                preflight_event_id="plan_sess_conv-2",
            )
        )
        e3 = self.ledger.append_event(
            FactEventInput(
                "runtime_hook",
                "merge_main",
                0,
                workspace=ws_a,
                repo=ws_a,
                conversation_id="conv-1",
                transcript_path="/brain/conv-1/.system_generated/logs/transcript.jsonl",
                raw_diag="/brain/conv-1",
                preflight_event_id="merge_sess_conv-1_abcdef123456",
            )
        )
        all_ptrs, cur1 = self.ledger.read_local_session_pointers(limit=2)
        self.assertEqual([p.conversation_id for p in all_ptrs], ["conv-1", "conv-2"])
        self.assertEqual(all_ptrs[0].event_id, e1)
        self.assertEqual(all_ptrs[0].artifact_dir, "/brain/conv-1")
        rest_ptrs, cur2 = self.ledger.read_local_session_pointers(since_cursor=cur1)
        self.assertEqual([p.event_id for p in rest_ptrs], [e3])
        self.assertEqual(self.ledger.read_local_session_pointers(since_cursor=cur2), ((), cur2))
        filtered, _ = self.ledger.read_local_session_pointers(repo_hash=all_ptrs[0].repo_hash)
        self.assertEqual([p.event_id for p in filtered], [e1, e3])

    def test_stop_and_merge_main_hooks_emit_normalized_session_pointers(self) -> None:
        root = self.root.parent.resolve()
        real_repo = root / "real-repo"
        real_repo.mkdir()
        link_repo = root / "symlink-repo"
        link_repo.symlink_to(real_repo, target_is_directory=True)
        repo_hash = "repo_" + hashlib.sha256(str(real_repo).encode("utf-8", "surrogatepass")).hexdigest()[:12]
        brain_dir = root / "brain" / "conv-plan-01"
        logs_dir = brain_dir / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        transcript.write_text('{"step_index":0,"type":"USER_INPUT","content":"hello"}\n', encoding="utf-8")

        runtime = build_runtime(config_dir=root / "config", log_dir=self.root)
        stop_payload = {
            "conversationId": "conv-plan-01",
            "workspacePaths": [str(link_repo)],
            "transcriptPath": str(transcript),
        }
        (brain_dir / "task.md").write_text("# Task\n", encoding="utf-8")
        (brain_dir / "walkthrough.md").write_text("# Walkthrough\n", encoding="utf-8")
        rc = hook_main(
            ["--event", "Stop"],
            stdin_text=json.dumps({
                **stop_payload, "artifactDirectoryPath": str(brain_dir), "lastUserInput": "fix typo",
            }),
            container=runtime,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.ledger.read_local_session_pointers()[0], ())

        (brain_dir / "implementation_plan.md").write_text("# Plan\n", encoding="utf-8")
        for _ in range(2):
            rc = hook_main(
                ["--event", "Stop"],
                stdin_text=json.dumps({**stop_payload, "lastUserInput": "looks good"}),
                container=runtime,
            )
            self.assertEqual(rc, 0)
        (stop_pointer,), cursor = self.ledger.read_local_session_pointers()
        self.assertEqual(stop_pointer.repo_hash, repo_hash)

        cli_event = self.ledger.append_event(
            FactEventInput("worktree_occ", "merge_main", 0, workspace=str(real_repo), repo=str(real_repo))
        )
        rc = hook_main(
            ["--event", "PostToolUse"],
            stdin_text=json.dumps({
                **stop_payload,
                "conversationId": "conv-merge-02",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f"bbx merge-main {quote(str(link_repo))} feat/x {'a' * 40}"},
                },
                "toolResult": {"output": json.dumps({"ok": True, "preflight_event_id": str(cli_event)})},
            }),
            container=runtime,
        )
        self.assertEqual(rc, 0)

        (merge_pointer,), _ = self.ledger.read_local_session_pointers(repo_hash=repo_hash, since_cursor=cursor)
        self.assertEqual((stop_pointer.action, stop_pointer.conversation_id), ("stop_check", "conv-plan-01"))
        self.assertEqual((merge_pointer.action, merge_pointer.conversation_id), ("merge_main", "conv-merge-02"))
        for pointer in (stop_pointer, merge_pointer):
            self.assertEqual(pointer.repo, str(real_repo))
            self.assertEqual(pointer.workspace, str(real_repo))
            self.assertEqual(pointer.artifact_dir, str(brain_dir))
            self.assertEqual(pointer.transcript_path, str(transcript))

    def test_current_tail_cursor_and_local_anomaly_events_with_incomplete_tail(self):
        ws_a = "/workspace/repo-a"
        ws_b = "/workspace/repo-b"
        self.assertEqual(self.ledger.current_tail_cursor(), "")
        self.ledger.append_event(
            FactEventInput("codex_runner", "turn_failed", 1, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
                           workspace=ws_a, repo=ws_a, raw_diag="old failure")
        )
        (daily,) = self.events.glob("*.jsonl")
        with daily.open("ab") as stream:
            stream.write(b'{"event_id":"truncated')
        tail = self.ledger.current_tail_cursor()
        self.assertTrue(tail)
        # Subsequent append truncates the incomplete tail without invalidating tail cursor!
        e_new_a = self.ledger.append_event(
            FactEventInput("codex_runner", "turn_failed", 75, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
                           workspace=ws_a, repo=ws_a, raw_diag="failed to load workspace requirements")
        )
        self.ledger.append_event(
            FactEventInput("codex_runner", "turn_failed", 1, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
                           workspace=ws_b, repo=ws_b, raw_diag="other repo error")
        )
        self.ledger.append_event(FactEventInput("bbx_cli", "probe", 0, workspace=ws_a, repo=ws_a))
        batch_all, cur1 = self.ledger.read_local_anomaly_events(since_cursor=tail, limit=1)
        self.assertEqual(len(batch_all), 1)
        self.assertEqual(batch_all[0].event_id, e_new_a)
        self.assertEqual(batch_all[0].raw_diag, "failed to load workspace requirements")
        self.assertEqual(batch_all[0].exit_code, 75)
        batch_rest, cur2 = self.ledger.read_local_anomaly_events(since_cursor=cur1)
        self.assertEqual(len(batch_rest), 1)
        self.assertEqual(batch_rest[0].raw_diag, "other repo error")
        self.assertEqual(self.ledger.read_local_anomaly_events(since_cursor=cur2), ((), cur2))
        filtered, _ = self.ledger.read_local_anomaly_events(repo_hash=batch_all[0].repo_hash, since_cursor=tail)
        self.assertEqual([item.event_id for item in filtered], [e_new_a])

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
        items, _ = self.ledger.read_local_anomaly_events()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].repo_hash, items[1].repo_hash)


if __name__ == "__main__":
    unittest.main()
