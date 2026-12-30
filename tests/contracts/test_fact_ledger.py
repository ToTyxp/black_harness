"""Contract exams for local fact persistence and path-free outbound allowlist projection."""

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boxes.fact_ledger import FactLedger, to_outbound_allowlist_record
from contracts.ports.ledger_contract import FactEventInput, FactLedgerPort
from contracts.primitives.json_strict import loads_strict
from vocab import BbxError


class FactLedgerTests(unittest.TestCase):
    SYNTHETIC_PAIRS = (
        ("merge_cli_digest", "merge_cli_digest"),
        ("merge_sess_Team_A_AbCdEf012345", "merge_sess_Team_A_abcdef012345"),
        ("sess_ptr_Team_hash", "sess_ptr_Team_hash"),
        ("plan_sess_Team", "plan_sess_Team"),
        ("post_error_evt", "post_error_evt"),
    )

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ledger"
        self.events = self.root / "events"
        self.ledger: FactLedgerPort = FactLedger(self.root)

    def test_synthetic_replays_bridge_both_domains_without_rewriting_history(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2001-01-01.jsonl"
        pairs = self.SYNTHETIC_PAIRS
        for field in ("preflight_event_id", "idempotency_key"):
            rows = [{"event_id": f"{field}-{i}", field: ref if field == "preflight_event_id" else key}
                    for i, (ref, key) in enumerate(pairs)]
            daily.write_text("".join(json.dumps(row) + "\n" for row in rows))
            before = daily.read_bytes()
            for row, (ref, key) in zip(rows, pairs, strict=True):
                with self.subTest(field=field, key=key):
                    ledger = FactLedger(self.root)
                    self.assertTrue(ledger.has_preflight_event(ref))
                    self.assertTrue(ledger.has_preflight_event(key))
                    old = FactEventInput("runtime_hook", "probe", 0, preflight_event_id=ref)
                    keyed = replace(old, preflight_event_id=None, idempotency_key=key)
                    dual = replace(old, idempotency_key=key)
                    for event in (keyed, old, dual):
                        self.assertEqual(ledger.append_event(event), row["event_id"])
            self.assertFalse(self.ledger.has_preflight_event("merge_sess_team_a_abcdef012345"))
            self.assertEqual(daily.read_bytes(), before)
            self.assertEqual(self.ledger.summarize_recent().total_events, len(rows))

    def test_synthetic_replays_return_first_receipt_in_journal_order(self):
        for ref, key in self.SYNTHETIC_PAIRS:
            legacy = {"preflight_event_id": ref}
            keyed = {"idempotency_key": key}
            dual = legacy | keyed
            batch = tuple(FactEventInput("runtime_hook", "probe", 0, **fields)
                          for fields in (legacy, keyed, dual))
            histories = ((legacy, dual), (keyed, legacy), (legacy, keyed), (keyed, dual))
            for i, (early, late) in enumerate(histories):
                for day in ("01", "02"):
                    with self.subTest(key=key, early=early, late=late, day=day):
                        root = self.root / key / str(i) / day
                        events = root / "events"
                        events.mkdir(parents=True)
                        first = events / "2001-01-01.jsonl"
                        second = events / f"2001-01-{day}.jsonl"
                        first.write_text(json.dumps({"event_id": "z-first", **early}) + "\n")
                        with second.open("a") as stream:
                            stream.write(json.dumps({"event_id": "a-later", **late}) + "\n")
                        before = {path: path.read_bytes() for path in (first, second)}
                        expected = ("z-first",) * 3
                        self.assertEqual(FactLedger(root).append_events(batch), expected)
                        self.assertEqual(tuple(FactLedger(root).append_event(e) for e in batch), expected)
                        self.assertEqual({p: p.read_bytes() for p in events.glob("*.jsonl")}, before)

    def test_pending_synthetic_aliases_preserve_session_case_and_ordinary_key_isolation(self):
        raw = "merge_sess_Team_A_ABCDEF123456"
        key = "merge_sess_Team_A_abcdef123456"
        old = FactEventInput("runtime_hook", "merge_main", 0, preflight_event_id=raw)
        keyed = replace(old, preflight_event_id=None, idempotency_key=key)
        ids = self.ledger.append_events((
            old, keyed, replace(keyed, idempotency_key=key.lower()), replace(old, preflight_event_id=raw.lower()),
            replace(keyed, idempotency_key="ordinary"), replace(old, preflight_event_id="ordinary"),
        ))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(ids[2], ids[3])
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(self.ledger.append_event(replace(old, idempotency_key=raw)), ids[0])
        self.assertEqual(self.ledger.summarize_recent().total_events, 4)

    def test_batch_replay_syncs_each_matched_journal_once_before_acknowledging(self):
        self.events.mkdir(parents=True)
        first = self.events / "2001-01-01.jsonl"
        second = self.events / "2001-01-02.jsonl"
        first.write_bytes(b'{"event_id":"one","idempotency_key":"plan_sess_A"}\n')
        second.write_bytes(b'{"event_id":"two","preflight_event_id":"post_error_B"}\n')
        batch = (
            FactEventInput("runtime_hook", "probe", 0, preflight_event_id="plan_sess_A"),
            FactEventInput("runtime_hook", "probe", 0, idempotency_key="post_error_B"),
        )
        journals = {path.stat().st_ino for path in (first, second)}
        synced = []
        sync = os.fsync

        def sync_journal(fd):
            inode = os.fstat(fd).st_ino
            if inode in journals:
                synced.append(inode)
            sync(fd)

        with patch.object(os, "fsync", side_effect=OSError("interrupted sync")):
            with self.assertRaises(BbxError) as caught:
                self.ledger.append_events(batch)
            self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        with patch.object(os, "fsync", side_effect=sync_journal):
            for _ in range(2):
                synced.clear()
                self.assertEqual(self.ledger.append_events(batch * 2), ("one", "two") * 2)
                self.assertCountEqual(synced, journals)
        self.assertEqual(self.ledger.summarize_recent().total_events, 2)

    def test_failed_batch_sync_retries_the_journal_without_appending(self):
        event = FactEventInput("runtime_hook", "agy_response", 0, idempotency_key="response")
        sync = os.fsync

        def fail_journal(fd):
            if any(os.path.samestat(os.fstat(fd), path.stat()) for path in self.events.glob("*.jsonl")):
                raise OSError("journal sync failed")
            sync(fd)

        with patch.object(os, "fsync", side_effect=fail_journal):
            for _ in range(2):
                with self.assertRaises(BbxError) as caught:
                    self.ledger.append_events([event])
                self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        daily, = self.events.glob("*.jsonl")
        before = daily.read_bytes()
        self.assertEqual(self.ledger.append_events([event]), (json.loads(before)["event_id"],))
        self.assertEqual(daily.read_bytes(), before)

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

    def test_filesystem_paths_round_trip_and_match_only_the_original_workspace(self):
        workspace = os.fsdecode(b"/workspace/project-\xff")
        repo = os.fsdecode(b"/workspace/repo-\xfe")
        transcript = os.fsdecode(b"/logs/turn-\x80.jsonl")
        event = FactEventInput(
            "codex_runner", "turn_failed", 1, workspace=workspace, repo=repo,
            transcript_path=transcript, is_anomaly=True, anomaly_type="TURN_EXEC_ERROR",
        )
        literal = os.fsencode(workspace).hex()
        ordinary = replace(event, workspace=literal, repo="/工作区/项目", transcript_path="/日志/🙂.jsonl")
        delegated = FactEventInput("worktree_occ", "delegate_open", 0, workspace=workspace, repo=repo)
        ids = self.ledger.append_events((event, ordinary, delegated))
        rows = [loads_strict(line) for daily in sorted(self.events.glob("*.jsonl"))
                for line in daily.read_bytes().splitlines()]
        self.assertEqual(tuple(row["event_id"] for row in rows), ids)
        for field in ("workspace", "repo", "transcript_path"):
            encoded = rows[0]["local_only"][field]
            self.assertEqual(os.fsdecode(bytes.fromhex(encoded["fs_bytes_hex"])), getattr(event, field))
            self.assertEqual(rows[1]["local_only"][field], getattr(ordinary, field))
        self.assertEqual(rows[2]["local_only"], {"workspace_hash": sha256(os.fsencode(workspace)).hexdigest()})
        reopened = FactLedger(self.root)
        self.assertEqual(reopened.summarize_recent().total_events, 3)
        summary = reopened.summarize_recent(workspace=workspace)
        self.assertEqual((summary.total_events, summary.anomaly_count), (2, 1))
        self.assertEqual(summary.recent_anomalies[0]["event_id"], ids[0])
        self.assertNotIn("local_only", summary.recent_anomalies[0])
        self.assertEqual(reopened.summarize_recent(workspace=literal).total_events, 1)
        self.assertEqual(reopened.summarize_recent(workspace=os.fsdecode(b"/workspace/project-\xfe")).total_events, 0)

    def test_repo_hash_preserves_filesystem_bytes(self):
        repo = os.fsdecode(b"/workspace/repo-\xff")
        self.ledger.append_event(FactEventInput("bbx_cli", "probe", 0, repo=repo))
        (daily,) = self.events.glob("*.jsonl")
        self.assertEqual(loads_strict(daily.read_bytes())["repo_hash"],
                         "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12])
        self.assertEqual(self.ledger.summarize_recent().total_events, 1)

    def test_legacy_surrogate_escaped_paths_remain_readable_without_rewriting_journal(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2026-01-01.jsonl"
        workspace = os.fsdecode(b"/workspace/repo-\xff-\x80/" + "中文/🙂/".encode("utf-8")) + r"\udcff"
        repo = os.fsdecode(b"/workspace/repo-\xff")
        transcript = os.fsdecode(b"/logs/turn-\xfe.jsonl")
        legacy_row = {
            "event_id": "evt_20260101_abcdef012345",
            "ts": "2026-01-01T00:00:00+00:00",
            "ts_minute": "2026-01-01T00:00Z",
            "repo_hash": "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12],
            "component": "codex_runner",
            "action": "turn_failed",
            "exit_code": 1,
            "duration_ms": 15,
            "is_anomaly": True,
            "anomaly_type": "TURN_EXEC_ERROR",
            "local_only": {
                "workspace": workspace,
                "repo": repo,
                "conversation_id": None,
                "transcript_path": transcript,
                "raw_diag": r"\udcff",
            },
        }
        legacy_line = json.dumps(legacy_row, separators=(",", ":")).encode("utf-8") + b"\n"
        with self.assertRaises(ValueError):
            loads_strict(legacy_line)
        corrupt_lines = (
            b'{"event_id":"evt_20260101_000000000001","local_only":{"repo":"\\ud800"}}\n'
            b'{"event_id":"evt_20260101_000000000002","local_only":{"repo":"\\udc7f"}}\n'
            b'{"event_id":"evt_20260101_000000000003","local_only":{"raw_diag":"\\udcff"}}\n'
            b'{"event_id":"\\udcff","local_only":{"repo":"/ok"}}\n'
            b'{"event_id":"evt_20260101_000000000004","local_only":{"\\udcff":"/ok"}}\n'
            b'{"event_id":"evt_20260101_000000000005","x":1,"x":2,"local_only":{"repo":"\\udcff"}}\n'
        )
        daily.write_bytes(legacy_line + corrupt_lines)
        before = daily.read_bytes()

        summary = self.ledger.summarize_recent()
        self.assertEqual((summary.total_events, summary.anomaly_count), (1, 1))
        self.assertEqual(summary.recent_anomalies[0]["event_id"], "evt_20260101_abcdef012345")
        self.assertNotIn("local_only", summary.recent_anomalies[0])

        matched = self.ledger.summarize_recent(workspace=workspace)
        self.assertEqual((matched.total_events, matched.anomaly_count), (1, 1))
        self.assertEqual(self.ledger.summarize_recent(workspace=os.fsencode(workspace).hex()).total_events, 0)
        self.assertEqual(self.ledger.summarize_recent(workspace=os.fsdecode(b"/workspace/repo-\xfe")).total_events, 0)
        self.assertEqual(daily.read_bytes(), before)

        new_id = self.ledger.append_event(FactEventInput("codex_runner", "probe", 0, workspace=workspace, repo=repo))
        self.assertNotEqual(new_id, "evt_20260101_abcdef012345")
        self.assertEqual(self.ledger.summarize_recent(workspace=workspace).total_events, 2)
        self.assertEqual(daily.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
