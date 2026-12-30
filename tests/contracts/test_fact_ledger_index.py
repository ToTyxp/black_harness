"""Contract exams for local fact persistence and path-free outbound allowlist projection."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import errno
import fcntl
from hashlib import sha256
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
from vocab import BbxError


class FactLedgerIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ledger"
        self.events = self.root / "events"
        self.ledger: FactLedgerPort = FactLedger(self.root)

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

    def test_filesystem_byte_paths_survive_preflight_lookup_and_index_rebuild(self):
        repo = os.fsdecode(b"/workspace/repo-\xff")
        event = FactEventInput(
            "codex_runner", "turn_preflight", 0, repo=repo, workspace=repo,
            transcript_path=repo + "/turn.jsonl", preflight_event_id="byte-path-ref",
            idempotency_key="byte-path-reserve",
        )
        first = self.ledger.append_event(event)
        daily, = self.events.glob("*.jsonl")
        index, = self.events.glob(".*.keys-v2")
        before = daily.read_bytes()
        self.assertTrue(self.ledger.has_preflight_event("byte-path-ref"))
        index.unlink()
        reopened = FactLedger(self.root)
        self.assertTrue(reopened.has_preflight_event("byte-path-ref"))
        self.assertTrue(reopened.has_preflight_event(first))
        self.assertFalse(index.exists())
        self.assertEqual(reopened.append_event(event), first)
        self.assertTrue(index.is_file())
        rebuilt = json.loads(index.read_bytes().split(b"\n", 1)[1])
        self.assertEqual(rebuilt["keys"]["byte-path-reserve"], first)
        self.assertEqual(rebuilt["refs"]["byte-path-ref"], first)
        self.assertEqual(FactLedger(self.root).append_event(replace(event, idempotency_key=None)), first)
        self.assertEqual(daily.read_bytes(), before)
        self.assertEqual(reopened.summarize_recent(workspace=repo).total_events, 1)

    def test_legacy_surrogate_escaped_jsonl_supports_cold_lookup_rebuild_and_replay(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2026-01-01.jsonl"
        repo = os.fsdecode(b"/workspace/repo-\xff")
        legacy_id = "evt_20260101_112233445566"
        legacy_row = {
            "event_id": legacy_id,
            "ts": "2026-01-01T00:00:00+00:00",
            "ts_minute": "2026-01-01T00:00Z",
            "repo_hash": "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12],
            "component": "codex_runner",
            "action": "turn_preflight",
            "exit_code": 0,
            "duration_ms": 5,
            "is_anomaly": False,
            "anomaly_type": "NONE",
            "preflight_event_id": "legacy-byte-ref",
            "idempotency_key": "legacy-byte-key",
            "local_only": {
                "workspace": repo,
                "repo": repo,
                "conversation_id": None,
                "transcript_path": os.fsdecode(b"/logs/turn-\x80.jsonl"),
                "raw_diag": None,
            },
        }
        daily.write_bytes(json.dumps(legacy_row, separators=(",", ":")).encode("utf-8") + b"\n")
        before = daily.read_bytes()

        cold = FactLedger(self.root)
        self.assertTrue(cold.has_preflight_event("legacy-byte-ref"))
        self.assertTrue(cold.has_preflight_event(legacy_id))
        self.assertFalse(list(self.events.glob(".*.keys-v2")))

        replay = FactEventInput(
            "codex_runner", "turn_preflight", 0, repo=repo, workspace=repo,
            preflight_event_id="legacy-byte-ref", idempotency_key="legacy-byte-key",
        )
        self.assertEqual(cold.append_event(replay), legacy_id)
        self.assertEqual(FactLedger(self.root).append_events((replay, replace(replay, idempotency_key=None))),
                         (legacy_id, legacy_id))
        self.assertEqual(daily.read_bytes(), before)
        index, = self.events.glob(".*.keys-v2")
        rebuilt = json.loads(index.read_bytes().split(b"\n", 1)[1])
        self.assertEqual(rebuilt["keys"]["legacy-byte-key"], legacy_id)
        self.assertEqual(rebuilt["refs"]["legacy-byte-ref"], legacy_id)
        self.assertEqual(rebuilt["refs"][legacy_id], legacy_id)

        index.unlink()
        reopened = FactLedger(self.root)
        self.assertTrue(reopened.has_preflight_event("legacy-byte-ref"))
        self.assertEqual(reopened.append_event(replay), legacy_id)
        self.assertEqual(reopened.summarize_recent(workspace=repo).total_events, 1)
        self.assertEqual(daily.read_bytes(), before)

    def test_merge_session_folds_only_sha_in_pending_and_persisted_refs(self):
        prefix = "merge_sess_Team_A_"
        raw = prefix + "ABCdef012345"
        canonical = prefix + "abcdef012345"
        event = FactEventInput("runtime_hook", "merge_main", 0, preflight_event_id=raw)
        replay = replace(event, preflight_event_id=canonical)
        first, second = self.ledger.append_events((event, replay))
        self.assertEqual(first, second)
        daily, = self.events.glob("*.jsonl")
        self.assertEqual(json.loads(daily.read_bytes())["preflight_event_id"], raw)
        sidecar = self.events / f".{daily.name}.keys-v2"
        _, payload = sidecar.read_bytes().split(b"\n", 1)
        self.assertEqual(json.loads(payload)["refs"], {first: first, canonical: first})
        self.assertTrue(self.ledger.has_preflight_event(raw))
        self.assertFalse(self.ledger.has_preflight_event(raw.lower()))

        # An older, checksum-valid snapshot may still contain the raw alias.
        stale = payload.replace(canonical.encode(), raw.encode())
        sidecar.write_bytes(sha256(stale).hexdigest().encode() + b"\n" + stale)
        reopened = FactLedger(self.root)
        self.assertTrue(reopened.has_preflight_event(canonical))
        self.assertEqual(reopened.append_event(replay), first)
        self.assertEqual(reopened.append_event(event), first)
        self.assertEqual(reopened.append_event(replace(event, idempotency_key=raw)), first)
        self.assertEqual(reopened.append_event(replace(replay, preflight_event_id=None, idempotency_key=canonical)),
                         first)
        self.assertEqual(reopened.summarize_recent().total_events, 1)

    def test_conflicting_synthetic_receipts_in_valid_snapshot_rebuild_in_line_order(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2001-01-01.jsonl"
        daily.write_bytes(
            b'{"event_id":"first","preflight_event_id":"plan_sess_A"}\n'
            b'{"event_id":"later","idempotency_key":"plan_sess_A","preflight_event_id":"plan_sess_A"}\n'
        )
        event = FactEventInput("runtime_hook", "probe", 0, idempotency_key="plan_sess_A")
        self.assertEqual(self.ledger.append_event(event), "first")
        sidecar = self.events / f".{daily.name}.keys-v2"
        index = json.loads(sidecar.read_bytes().split(b"\n", 1)[1])
        index["keys"]["plan_sess_A"] = "later"
        payload = json.dumps(index).encode()
        sidecar.write_bytes(sha256(payload).hexdigest().encode() + b"\n" + payload)

        self.assertEqual(FactLedger(self.root).append_event(event), "first")
        with patch.object(os, "replace", side_effect=AssertionError("republished clean snapshot")):
            self.assertEqual(FactLedger(self.root).append_event(event), "first")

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
        (index,) = self.events.glob(".*.keys-v2")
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

    def test_batch_groups_writes_and_resyncs_replays_without_rewriting(self):
        with patch.object(os, "open", side_effect=AssertionError("empty batch did I/O")):
            self.assertEqual(self.ledger.append_events([]), ())
        first = FactEventInput("runtime_hook", "agy_response", 0, idempotency_key="a", preflight_event_id="ref")
        second = replace(first, idempotency_key="b")
        ref = replace(first, idempotency_key=None)
        batch = [first, second, first, ref]
        with (
            patch.object(fcntl, "flock", wraps=fcntl.flock) as lock,
            patch.object(os, "fsync", wraps=os.fsync) as sync,
            patch.object(os, "replace", wraps=os.replace) as publish,
            patch.object(os, "write", wraps=os.write) as write,
        ):
            ids = self.ledger.append_events(batch)
            self.assertNotEqual(ids[0], ids[1])
            self.assertEqual(ids[2:], (ids[0], ids[0]))
            lock.assert_called_once()
            publish.assert_called_once()
            write.assert_called_once()
            # Root creation, journal and snapshot each with their directory.
            self.assertEqual(sync.call_count, 5)
            sync.reset_mock()
            self.assertEqual(FactLedger(self.root).append_events(batch), ids)
            # Both keys and the reference hit the same journal. Sync it and its directory once.
            self.assertEqual(sync.call_count, 2)
            publish.assert_called_once()
            write.assert_called_once()
            self.assertEqual(lock.call_count, 2)
            self.assertEqual(self.ledger.summarize_recent().total_events, 2)

    def test_plain_appends_leave_snapshot_untouched(self):
        event = FactEventInput("runtime_hook", "probe", 0)
        self.ledger.append_event(event)
        self.assertFalse(list(self.events.glob(".*.keys-v2")))
        self.ledger.append_event(replace(event, action="turn_preflight"))
        (index,) = self.events.glob(".*.keys-v2")
        before = index.read_bytes()
        with patch.object(os, "fsync", wraps=os.fsync) as sync:
            first, second = self.ledger.append_events([event, event])
            self.assertEqual(sync.call_count, 2)
        self.assertNotEqual(first, second)
        self.assertTrue(self.ledger.has_preflight_event(second))
        self.assertEqual(index.read_bytes(), before)

    def test_domains_are_independent_and_refs_keep_first_file_match(self):
        self.events.mkdir(parents=True)
        daily = self.events / "2001-01-01.jsonl"
        daily.write_bytes(
            b'{"event_id":"first","preflight_event_id":"same","idempotency_key":"private"}\n'
            b'{"event_id":"same","preflight_event_id":"first"}\n'
            b'{"event_id":"third","idempotency_key":"same"}\n'
        )
        event = FactEventInput("runtime_hook", "probe", 0, preflight_event_id="same")
        self.assertEqual(self.ledger.append_event(event), "first")
        self.assertEqual(self.ledger.append_event(replace(event, idempotency_key="same")), "third")
        self.assertFalse(self.ledger.has_preflight_event("private"))
        (index,) = self.events.glob(".*.keys-v2")
        payload = json.loads(index.read_bytes().split(b"\n", 1)[1])
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["keys"], {"private": "first", "same": "third"})
        self.assertEqual(payload["refs"], {"first": "first", "same": "first", "third": "third"})

    def test_existence_shortcuts_and_earliest_receipt(self):
        self.events.mkdir(parents=True)
        target = "evt_20010102_abcdef012345"
        for day, event_id in (("01", "old"), ("02", target), ("03", "latest")):
            daily = self.events / f"2001-01-{day}.jsonl"
            daily.write_text(json.dumps({
                "event_id": event_id, "preflight_event_id": "shared", "idempotency_key": "duplicate",
                "raw_diag": "historical-diagnostic",
            }) + "\n")
        event = FactEventInput("runtime_hook", "probe", 0, preflight_event_id="shared")
        self.ledger.append_event(replace(event, idempotency_key="warm"))
        with patch.object(os, "listdir", side_effect=AssertionError("enumerated days")):
            self.assertTrue(self.ledger.has_preflight_event(target))
        loads = json.loads

        def check_history(data, *args, **kwargs):
            self.assertNotIn("historical-diagnostic", str(data))
            return loads(data, *args, **kwargs)

        with patch.object(json, "loads", side_effect=check_history):
            self.assertEqual(self.ledger.append_event(event), "old")
            self.assertEqual(self.ledger.append_event(replace(event, idempotency_key="duplicate")), "latest")
        with patch.object(os, "open", wraps=os.open) as opened:
            self.assertTrue(self.ledger.has_preflight_event("shared"))
            self.assertFalse(any("2001-01-02" in str(call.args[0]) for call in opened.call_args_list))

    def test_unlinked_snapshot_descriptor_falls_back_without_writes(self):
        event = FactEventInput("codex_runner", "turn_preflight", 0, preflight_event_id="ref")
        self.ledger.append_event(event)
        (index,) = self.events.glob(".*.keys-v2")
        replacement = self.root / "replacement"
        replacement.write_bytes(b"damaged")
        old = index.stat().st_ino
        fstat = os.fstat
        observed = []

        def replace_before_check(fd):
            if fstat(fd).st_ino == old:
                replacement.replace(index)
                observed.append(fstat(fd).st_nlink)
            return fstat(fd)

        with (
            patch.object(os, "fstat", side_effect=replace_before_check),
            patch.object(os, "fchmod", side_effect=AssertionError("chmod")),
            patch.object(fcntl, "flock", side_effect=AssertionError("lock")),
            patch.object(os, "fsync", side_effect=AssertionError("sync")),
        ):
            self.assertTrue(self.ledger.has_preflight_event("ref"))
            self.assertEqual(observed, [0])
            self.assertTrue(self.ledger.has_preflight_event("ref"))
        self.assertEqual(index.read_bytes(), b"damaged")

    def test_alternating_snapshot_versions_follow_journal_suffix(self):
        event = FactEventInput("runtime_hook", "agy_response", 0, idempotency_key="new",
                               raw_diag="historical-diagnostic")
        first = self.ledger.append_event(event)
        (daily,) = self.events.glob("*.jsonl")
        legacy = self.events / f".{daily.name}.keys-v1"
        offset = 0
        ids = {}
        for key in ("old1", "old2"):
            with daily.open("ab") as stream:
                stream.write(json.dumps({"event_id": key, "idempotency_key": key}).encode() + b"\n")
            journal = daily.read_bytes()
            for line in journal[offset:].splitlines():
                record = json.loads(line)
                ids.setdefault(record["idempotency_key"], record["event_id"])
            self.assertEqual(ids["new"], first)
            if key == "old2":
                self.assertIn("new-old1", ids)
            offset = len(journal)
            info = daily.stat()
            payload = json.dumps({
                "device": info.st_dev, "inode": info.st_ino, "size": offset,
                "modified": info.st_mtime_ns, "changed": info.st_ctime_ns, "offset": offset,
                "anchor": sha256(journal[-256:]).hexdigest(), "ids": ids,
            }).encode()
            snapshot = sha256(payload).hexdigest().encode() + b"\n" + payload
            legacy.write_bytes(snapshot)
            before = legacy.stat()
            self.assertEqual(self._append_in_process(key), key)
            self.assertEqual(self._append_in_process("new"), first)
            self._append_in_process("new-" + key)
            self.assertEqual(legacy.read_bytes(), snapshot)
            self.assertEqual(legacy.stat().st_ino, before.st_ino)
            self.assertEqual(legacy.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.ledger.summarize_recent().total_events, 5)

    def test_failed_batch_publication_replays_complete_records(self):
        event = FactEventInput("runtime_hook", "agy_response", 0, idempotency_key="a")
        batch = [event, replace(event, idempotency_key="b")]
        with patch.object(os, "replace", side_effect=OSError(errno.ENOSPC, "publish")):
            with self.assertRaises(BbxError) as caught:
                self.ledger.append_events(batch)
        self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        (daily,) = self.events.iterdir()
        before = daily.read_bytes()
        expected = tuple(json.loads(line)["event_id"] for line in before.splitlines())
        self.assertEqual(self.ledger.append_events(batch), expected)
        self.assertEqual(daily.read_bytes(), before)
        self.assertTrue(list(self.events.glob(".*.keys-v2")))

    def test_missing_keyed_event_id_blocks_reservation(self):
        self.events.mkdir(parents=True)
        (self.events / "2001-01-01.jsonl").write_bytes(b'{"idempotency_key":"bad"}\n')
        with self.assertRaises(BbxError) as caught:
            self.ledger.append_event(FactEventInput("codex_runner", "turn_preflight", 0, idempotency_key="bad"))
        self.assertEqual(caught.exception.code, "LEDGER_WRITE_FAILED")
        self.assertIsInstance(caught.exception.__cause__, ValueError)
