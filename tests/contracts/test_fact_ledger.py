"""Contract exams for local fact persistence and path-free outbound allowlist projection."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from hashlib import sha256
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from boxes.fact_ledger import FactLedger, to_outbound_allowlist_record
from contracts.ports.ledger_contract import FactEventInput, FactLedgerPort
from contracts.ports.observer_contract import ObserverEvent, ObserverLedgerSnapshot, ObserverUsage
from tests.assembly.fixtures import git, init_repo
from vocab import BbxError


class FactLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ledger"
        self.events = self.root / "events"
        self.ledger: FactLedgerPort = FactLedger(self.root)

    def test_observer_reads_non_git_workspace_without_writes(self):
        workspace = str(self.root.parent)
        self.assertEqual(self.ledger.observer_snapshot(workspace), ObserverLedgerSnapshot())
        self.assertFalse(self.root.exists())
        self.events.mkdir(parents=True)
        daily = self.events / "2026-01-01.jsonl"
        repo_hash = "repo_" + sha256(os.fsencode(os.path.realpath(workspace))).hexdigest()[:12]
        row = {"repo_hash": repo_hash, "action": "probe", "local_only": {"raw_diag": "private"}}
        daily.write_bytes(json.dumps(row).encode() + b'\ninvalid\n[]\n{"repo_hash":[]}\n'
                          + json.dumps(row).encode() + b'\n{"unfinished":')

        def state():
            return {p: (p.stat().st_mode, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        before = state()
        snapshot = self.ledger.observer_snapshot(workspace)
        self.assertEqual(state(), before)
        self.assertEqual(snapshot.corrupt_events, 3)
        self.assertEqual(snapshot.events, (ObserverEvent(action="probe"),) * 2)
        with self.assertRaises(FrozenInstanceError):
            snapshot.events[0].action = "changed"

    def test_observer_preserves_zero_and_false_only_for_matching_fields(self):
        self.events.mkdir(parents=True)
        (self.events / "2026-01-01.jsonl").write_bytes(
            b'{"repo_hash":"r","exit_code":false,"is_anomaly":0,"raw_diag":"private"}\n'
            b'{"repo_hash":"r","exit_code":0,"is_anomaly":false,"action":null}\n'
        )
        self.assertEqual(self.ledger.observer_snapshot().events, (
            ObserverEvent(exit_code=0, is_anomaly=False), ObserverEvent(),
        ))

    def test_poisoned_records_are_counted_once_and_skipped_by_queries(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2026-01-01.jsonl"
        daily.write_bytes(
            b'{"repo_hash":"r","action":"first"}\n'
            b'{"repo_hash":"r","x":1,"x":2}\n'
            b'{"repo_hash":"r","x":NaN}\n'
            b'{"repo_hash":"r","x":1e999}\n'
            b'{"repo_hash":"r","action":"last"}\n'
        )
        snapshot = self.ledger.observer_snapshot()
        self.assertEqual(snapshot.corrupt_events, 3)
        self.assertEqual(snapshot.events, (ObserverEvent(action="last"), ObserverEvent(action="first")))
        self.assertEqual(self.ledger.summarize_recent().total_events, 2)

    def test_observer_linked_worktree_includes_common_repo_and_limits_usage(self):
        repo, linked = self.root.parent / "repo", self.root.parent / "linked"
        init_repo(repo)
        git(repo, "worktree", "add", "-q", "--detach", str(linked))
        event = FactEventInput("codex_runner", "turn_complete", 0, repo=str(repo), provider="codex",
                               duration_ms=12, metrics={"input_tokens": 5, "private": "secret"})
        self.ledger.append_event(event)
        main_id = self.ledger.append_event(event)
        linked_id = self.ledger.append_event(replace(event, repo=str(linked), action="turn_failed",
                                                       metrics={"output_tokens": 4}))
        agy_id = self.ledger.append_event(replace(event, repo=str(linked), provider="agy", action="agy_response",
                                                  metrics={"response_duration_ms": 7}))
        self.ledger.append_event(replace(event, repo=str(self.root.parent)))
        with patch.dict(os.environ, GIT_DIR=str(self.root / "missing")):
            snapshot = self.ledger.observer_snapshot(str(linked), limit=3)
        self.assertEqual([row.event_id for row in snapshot.events], [agy_id, linked_id, main_id])
        self.assertNotIn("secret", repr(snapshot))
        self.assertEqual(snapshot.usage, (
            ObserverUsage("codex", 2, duration_ms=24),
            ObserverUsage("agy", 1, duration_ms=7),
        ))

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
        snapshot = self.ledger.observer_snapshot(secret)
        self.assertEqual([row.action for row in snapshot.events], list(reversed(actions)))
        self.assertEqual(snapshot.usage, ())
        self.assertNotIn(secret, repr(snapshot))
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

    def test_phase_key_wins_over_shared_references_and_survives_rotation(self):
        reserve = FactEventInput(
            "codex_runner", "turn_preflight", 0, preflight_event_id="shared",
            idempotency_key="scope:1:1:reserve", correlation_id="attempt-1",
        )
        complete = replace(reserve, action="turn_complete", idempotency_key="scope:1:1:complete")
        first = self.ledger.append_event(reserve)
        (daily,) = self.events.glob("*.jsonl")
        daily.rename(self.events / "2000-01-01.jsonl")
        second = self.ledger.append_event(complete)
        self.assertNotEqual(first, second)
        for event, expected in ((reserve, first), (complete, second)):
            self.assertEqual(FactLedger(self.root).append_event(event), expected)
        records = [json.loads(path.read_bytes()) for path in sorted(self.events.glob("*.jsonl"))]
        for event, record in zip((reserve, complete), records, strict=True):
            self.assertEqual(record["idempotency_key"], event.idempotency_key)
            self.assertEqual(record["correlation_id"], "attempt-1")
            projected = to_outbound_allowlist_record(record)
            self.assertNotIn("idempotency_key", projected)
            self.assertNotIn("correlation_id", projected)

    def test_concurrent_keyed_writers_refresh_after_partial_tail(self):
        event = FactEventInput("codex_runner", "turn_preflight", 0, idempotency_key="scope:1:1:reserve")
        first = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        with daily.open("ab") as stream:
            stream.write(b'{"idempotency_key":"partial')
        self.assertEqual(self.ledger.append_event(event), first)
        next_event = replace(event, idempotency_key="scope:1:2:reserve")
        ready = Barrier(4)

        def append(_):
            ready.wait(timeout=5)
            return FactLedger(self.root).append_event(next_event)

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(append, range(4)))
        self.assertEqual(len(set(ids)), 1)
        self.assertNotEqual(ids[0], first)
        self.assertEqual(self.ledger.append_event(next_event), ids[0])
        self.assertEqual(self.ledger.summarize_recent().total_events, 2)

    def _append_in_process(self, key):
        # A historical diagnostic never belongs in the index or the unread suffix.
        script = """
import json
import sys
from boxes.fact_ledger import FactLedger
from contracts.ports.ledger_contract import FactEventInput

loads = json.loads
def check_suffix(data, *args, **kwargs):
    if "historical-diagnostic" in str(data):
        raise AssertionError("reparsed indexed history")
    return loads(data, *args, **kwargs)

json.loads = check_suffix
event = FactEventInput("codex_runner", "turn_preflight", 0, idempotency_key=sys.argv[2])
print(FactLedger(sys.argv[1]).append_event(event))
"""
        return subprocess.check_output(
            [sys.executable, "-B", "-c", script, str(self.root), key], text=True, timeout=5,
        ).strip()

    def test_processes_reuse_history_and_refresh_only_complete_suffix(self):
        event = FactEventInput("codex_runner", "turn_preflight", 0, idempotency_key="old",
                               raw_diag="historical-diagnostic")
        first = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        self.assertEqual(self._append_in_process("old"), first)
        with daily.open("ab") as stream:
            stream.write(b'{"event_id":"external","idempotency_key":"suffix"}\n')
            stream.write(b'{"event_id":"later","idempotency_key":"split"')
        self.assertEqual(self._append_in_process("suffix"), "external")
        with daily.open("ab") as stream:
            stream.write(b'}\n')
        self.assertEqual(self._append_in_process("split"), "later")
        with ThreadPoolExecutor(max_workers=3) as pool:
            ids = list(pool.map(self._append_in_process, ["new"] * 3))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.ledger.summarize_recent().total_events, 4)

    def test_process_rebuilds_after_replacement_truncation_and_index_damage(self):
        first = self._append_in_process("key")
        (daily,) = self.events.glob("*.jsonl")
        (index,) = self.events.glob(".*.keys-v1")
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o600)
        index.write_bytes(b"broken")
        index.chmod(0o640)
        self.assertEqual(self.ledger.summarize_recent().total_events, 1)
        self.assertEqual(index.read_bytes(), b"broken")
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o640)
        self.assertEqual(self._append_in_process("key"), first)
        replacement = self.root / "replacement"
        other = "x" * len(first)
        replacement.write_bytes(daily.read_bytes().replace(first.encode(), other.encode()))
        replacement.replace(daily)
        self.assertEqual(self._append_in_process("key"), other)
        daily.write_bytes(b"")
        self.assertNotIn(self._append_in_process("key"), (first, other))
        self.assertEqual(self.ledger.summarize_recent().total_events, 1)

    def test_index_publish_failure_blocks_reservation_and_replay_recovers(self):
        event = FactEventInput("codex_runner", "turn_preflight", 0, idempotency_key="key")
        with patch.object(os, "replace", side_effect=OSError(errno.ENOSPC, "publish")):
            with self.assertRaises(BbxError) as caught:
                self.ledger.append_event(event)
        self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        (daily,) = self.events.iterdir()
        self.assertEqual(self._append_in_process("key"), json.loads(daily.read_bytes())["event_id"])
        self.assertEqual(self.ledger.summarize_recent().total_events, 1)

    def test_reservation_requires_durable_write_even_on_replay(self):
        event = FactEventInput("codex_runner", "turn_preflight", 0, idempotency_key="scope:1:1:reserve")
        for operation, code in (("open", errno.EACCES), ("write", errno.ENOSPC)):
            with self.subTest(operation=operation), patch.object(os, operation, side_effect=OSError(code, operation)):
                with self.assertRaises(BbxError) as caught:
                    self.ledger.append_event(event)
                self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
                self.assertEqual(caught.exception.__cause__.errno, code)

        sync = os.fsync

        def fail_file_sync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "fsync")
            sync(fd)

        with patch.object(os, "fsync", side_effect=fail_file_sync):
            preflight = replace(event, idempotency_key=None, preflight_event_id="preflight")
            for attempt in (event, event, preflight, preflight):
                with self.assertRaises(BbxError) as caught:
                    self.ledger.append_event(attempt)
                self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        ids = [self.ledger.append_event(attempt) for attempt in (event, preflight)]
        with patch.object(os, "fsync", side_effect=fail_file_sync):
            with self.assertRaises(BbxError) as caught:
                FactLedger(self.root).append_event(event)
            self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        (daily,) = self.events.glob("*.jsonl")
        self.assertEqual([json.loads(line)["event_id"] for line in daily.read_bytes().splitlines()], ids)

    def test_readers_never_create_locks_or_change_modes(self):
        self.assertEqual(self.ledger.summarize_recent().total_events, 0)
        self.assertFalse(self.ledger.has_preflight_event("ref"))
        self.assertFalse(self.root.exists())
        self.events.mkdir(parents=True)
        daily = self.events / "2000-01-01.jsonl"
        daily.write_bytes(b'{"event_id":"ref"}\n')
        for path, mode in ((self.root, 0o755), (self.events, 0o750), (daily, 0o640)):
            path.chmod(mode)

        def snapshot():
            return {p: p.stat().st_mode for p in (self.root, *self.root.rglob("*"))}

        before = snapshot()
        self.assertEqual(self.ledger.summarize_recent().total_events, 1)
        self.assertTrue(self.ledger.has_preflight_event("ref"))
        self.assertEqual(snapshot(), before)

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
