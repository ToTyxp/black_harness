"""Relay tools and the declarative AGY launcher use one restricted interface."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from time import time
import unittest
from unittest.mock import call, patch
from uuid import uuid4

from boxes.agy_relay import AgyRelay, _lines, _report, _stderr_preview
from contracts.ports.lead_contract import RELAY_AGENT, SQUAD_AGENT
from contracts.primitives.atomic_io import file_lock, try_lock_existing
from contracts.ports.worktree_contract import BranchContract, BranchInstanceSnapshot
from vocab import BbxError
from vocab.protocol import COLD_ARCHIVE_RETENTION_SEC


class DispatchTests(unittest.TestCase):
    poisons = ('"x":1,"x":2', '"x":NaN', '"x":1e999')

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.relay = AgyRelay(self.repo)
        self.relay.directory.mkdir()
        self.snapshot = BranchInstanceSnapshot("refs/heads/feat/a", "instance", contract_version=2,
                                               contract=BranchContract(gate="check"), coordinator="codex")
        key = sha256(f"{self.repo}\0{self.snapshot.instance_id}".encode()).hexdigest()
        self.path = self.relay.directory / key
        self.lock = self.path.with_suffix(".lock")

    def dispatch(self):
        return self.relay.dispatch(self.repo, self.snapshot, "flash", conversation=None, action=None)

    def pipe(self, data=b"", *, keep_open=False):
        reader, writer = os.pipe()
        os.write(writer, data)
        if keep_open:
            self.addCleanup(os.close, writer)
        else:
            os.close(writer)
        return os.fdopen(reader, "rb")

    def test_error_preview_scans_to_end(self):
        message = _stderr_preview(BytesIO(("头" + "中" * 50000 + "尾").encode()))
        self.assertRegex(message, r"(?s)^头中+.*elided.*中+尾$")
        self.assertLessEqual(len(message.encode()), 512)

    def test_buffered_events_share_one_deadline(self):
        with self.pipe(b"first\nsecond\n") as stream, patch("boxes.agy_relay.monotonic", side_effect=[0, 1, 2]):
            lines = _lines(stream, 2)
            self.assertEqual(next(lines), "first")
            with self.assertRaises(TimeoutExpired):
                next(lines)

    def test_gc_missing_sidecar_dry_run_and_cold_apply(self):
        missing = AgyRelay(self.repo / "missing")
        missing.gc()
        self.assertFalse(missing.directory.exists())
        self.path.write_text("{}")
        os.utime(self.path, (1, 1))
        foreign = self.path.with_name("a" * 64)
        foreign.write_text("{}")
        os.utime(foreign, (1, 1))
        self.assertEqual(self.relay.gc(sealed_keys=[self.path.name])["bindings"], [self.path.name])
        self.assertFalse(self.lock.exists())
        self.assertTrue(self.path.exists())
        self.relay.gc(apply=True, sealed_keys=[self.path.name])
        self.assertFalse(self.path.exists() or self.lock.exists())
        self.assertTrue(foreign.exists())

    def test_gc_skips_hot_and_active_before_lock_and_rechecks_cold(self):
        self.path.write_text("{}")
        self.lock.touch()
        cold = time() - COLD_ARCHIVE_RETENTION_SEC - 1
        with patch("boxes.agy_relay.try_lock_existing") as probe:
            os.utime(self.path, (cold, cold))
            self.relay.gc(apply=True, sealed_keys=[self.path.name])
            os.utime(self.lock, (cold, cold))
            self.relay.gc(apply=True)
            probe.assert_not_called()
        with file_lock(self.lock):
            self.assertEqual(self.relay.gc(sealed_keys=[self.path.name])["bindings"], [])
            self.relay.gc(apply=True, sealed_keys=[self.path.name])
        self.assertTrue(self.lock.exists() and self.path.exists())

        def refresh(lock):
            self.path.touch()
            return try_lock_existing(lock)

        with patch("boxes.agy_relay.try_lock_existing", side_effect=refresh):
            self.relay.gc(apply=True, sealed_keys=[self.path.name])
        self.assertTrue(self.lock.exists() and self.path.exists())
        os.utime(self.path, (cold, cold))
        self.relay.gc(apply=True, sealed_keys=[self.path.name])
        self.assertFalse(self.path.exists() or self.lock.exists())

    def test_removed_alias_proves_ownership_without_primary_and_rechecks_under_lock(self):
        mirror = self.path.with_name("b" * 64)
        lock = mirror.with_suffix(".lock")
        lock.touch()
        os.utime(lock, (1, 1))
        keys = (self.path.name,)

        def record(primary, members):
            mirror.write_text(json.dumps(dict(primary_key=primary, binding_keys=members)))
            os.utime(mirror, (1, 1))

        def collect(apply=False):
            return self.relay.gc(sealed_keys=keys, primary_keys=keys, apply=apply)["bindings"]

        record(self.path.name, keys)
        self.assertEqual(collect(True), [])
        record(self.path.name, [*keys, mirror.name])
        self.assertEqual(collect(), [mirror.name])

        def replace(path):
            record("c" * 64, ["c" * 64, mirror.name])
            return try_lock_existing(path)

        with patch("boxes.agy_relay.try_lock_existing", side_effect=replace):
            self.assertEqual(collect(True), [])
        self.assertTrue(mirror.exists() and lock.exists())
        record(self.path.name, [*keys, mirror.name])
        self.assertEqual(collect(True), [mirror.name])
        self.assertFalse(mirror.exists() or lock.exists())

    def test_resume_replaces_only_primary_and_ignores_busy_alias(self):
        alias = self.repo / "alias"
        alias.symlink_to(self.repo)
        raw = self.path.with_name(sha256(f"{alias}\0instance".encode()).hexdigest())
        core = dict(conversation=str(uuid4()), recipient=str(uuid4()), tier="flash", contract_version=2)
        raw.write_text("invalid")
        history = [self.path.name, "d" * 64]
        self.path.write_text(json.dumps(dict(core, primary_key=self.path.name, binding_keys=history)))

        def resume(repo, request, conversation, bind):
            bind(conversation, request["recipient"])

        with file_lock(raw.with_suffix(".lock")), patch("boxes.agy_relay._run", side_effect=resume):
            self.relay.dispatch(alias, self.snapshot, "flash", conversation=core["conversation"], action="sync")
        self.assertEqual(raw.read_text(), "invalid")
        self.assertEqual(json.loads(self.path.read_text()), dict(core, primary_key=self.path.name))

    def test_busy_sidecar_precedes_binding_read(self):
        self.path.write_text('{"x":NaN}')
        with file_lock(self.lock), self.assertRaises(BbxError) as busy:
            self.dispatch()
        self.assertEqual(busy.exception.code, "LEAD_BUSY")

    @patch("boxes.agy_relay._run")
    def test_stable_case_spelling_round_trip(self, run):
        operand = self.repo.with_name(self.repo.name.upper())
        stable = self.relay.directory / sha256(f"{operand.resolve()}\0instance".encode()).hexdigest()
        session, recipient = str(uuid4()), str(uuid4())
        binding = dict(conversation=session, recipient=recipient, tier="flash", contract_version=2)

        def contact(repo, request, conversation, bind):
            self.assertEqual(repo, self.repo)
            if conversation:
                self.assertEqual(request["recipient"], recipient)
            bind(session, recipient)

        run.side_effect = contact
        with patch("boxes.agy_relay.resolve_canonical_path", return_value=self.repo):
            self.path.write_text(json.dumps(binding))
            self.relay.dispatch(operand, self.snapshot, "flash", conversation=session, action="sync")
            self.assertEqual(json.loads(self.path.read_text()), dict(binding, primary_key=self.path.name))
            self.assertFalse(stable.exists())
            with self.assertRaises(BbxError) as conflict:
                self.relay.dispatch(operand, self.snapshot, "flash", conversation=str(uuid4()), action="sync")
            self.assertEqual(conflict.exception.code, "RELAY_SESSION_MISMATCH")
            with self.assertRaises(BbxError) as duplicate:
                self.dispatch()
            self.assertEqual(duplicate.exception.code, "LEAD_ALREADY_BOUND")
            run.assert_called_once()

    def contact_events(self, popen, session, recipient):
        request = json.loads(popen.call_args.args[0][-1])
        yield json.dumps(dict(event="init", conversation_id=session, init=dict(agent=RELAY_AGENT)))
        lead = dict(type_name=SQUAD_AGENT, initial_prompt=request["lock"], conversation_id=recipient)
        step = dict(state="DONE", conversation_id=session, tool_name="invoke_subagent",
                    subagent_info=dict(subagents=[lead]))
        yield json.dumps(dict(event="step_update", step_update=step))

    @patch("boxes.agy_relay.subprocess.Popen")
    def test_missing_agy_executable_is_unavailable_before_binding(self, popen):
        missing = FileNotFoundError(2, "No such file or directory", "agy")
        popen.side_effect = missing
        with self.assertRaises(BbxError) as error:
            self.dispatch()
        popen.assert_called_once()
        self.assertEqual(error.exception.code, "AGY_UNAVAILABLE")
        self.assertIs(error.exception.__cause__, missing)
        self.assertFalse(self.path.exists())

    @patch("boxes.agy_relay.subprocess.Popen")
    @patch("boxes.agy_relay.os.killpg", side_effect=[None, ProcessLookupError])
    def test_missing_local_file_after_contact_preserves_binding(self, killpg, popen):
        session, recipient = str(uuid4()), str(uuid4())
        binding = dict(conversation=session, recipient=recipient, tier="flash", contract_version=2)
        missing = FileNotFoundError(2, "No such file or directory", "local-state")

        def on_bound():
            self.assertEqual(json.loads(self.path.read_text()), dict(binding, primary_key=self.path.name))
            raise missing

        events = self.contact_events(popen, session, recipient)
        with patch("boxes.agy_relay._lines", return_value=events), self.assertRaises(BbxError) as error:
            self.relay.dispatch(self.repo, self.snapshot, "flash", conversation=None, action=None,
                                on_bound=on_bound)
        self.assertEqual(error.exception.code, "AGY_PROTOCOL_ERROR")
        self.assertIs(error.exception.__cause__, missing)
        self.assertEqual(error.exception.details, binding)
        self.assertEqual(json.loads(self.path.read_text()), dict(binding, primary_key=self.path.name))
        proc = popen.return_value
        self.assertEqual(killpg.call_args_list, [call(proc.pid, signal.SIGTERM), call(proc.pid, 0)])
        proc.wait.assert_called_once_with(timeout=5.0)
        proc.stdout.close.assert_called_once_with()

    @patch("boxes.agy_relay.subprocess.Popen")
    def test_contact_replaces_binding_under_same_lock_before_result(self, popen):
        old = '{"contract_version":1}'
        self.path.write_text(old)
        session, recipient = str(uuid4()), str(uuid4())
        proc = popen.return_value
        proc.wait.return_value = 0

        notifications = []

        def on_bound():
            record = json.loads(self.path.read_text())
            self.assertEqual(record["primary_key"], self.path.name)
            notifications.append(record["recipient"])

        def events():
            inode = self.lock.stat().st_ino
            yield from self.contact_events(popen, session, recipient)
            self.assertEqual(notifications, [recipient])
            self.assertEqual(self.lock.stat().st_ino, inode)
            self.assertEqual(previous.read(), old)
            self.assertEqual(json.loads(self.path.read_text()), dict(
                conversation=session, recipient=recipient, tier="flash", contract_version=2,
                primary_key=self.path.name))
            with ThreadPoolExecutor(max_workers=1) as pool, self.assertRaises(BbxError) as busy:
                pool.submit(self.dispatch).result(timeout=5)
            self.assertEqual(busy.exception.code, "LEAD_BUSY")
            yield json.dumps(dict(event="result", result=dict(status="SUCCESS", conversation_id=session,
                                                              response="{}")))

        stream = patch("boxes.agy_relay._lines", return_value=events())
        gitdir = self.repo / ".git/worktrees/linked"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text("../..\n")
        linked = self.repo / "linked"
        linked.mkdir()
        (linked / ".git").write_text(f"gitdir: {gitdir}\n")
        alias = self.repo / "alias"
        alias.symlink_to(linked)
        with stream, self.path.open() as previous, patch.dict(os.environ, GIT_DIR="bad", GIT_WORK_TREE="bad"):
            reply = self.relay.dispatch(alias, self.snapshot, "flash", conversation=None, action=None,
                                        on_bound=on_bound)
            self.assertEqual(notifications, [recipient])
            self.assertEqual(reply.recipient, recipient)
            self.assertEqual(set(self.relay.directory.iterdir()), {self.path, self.lock})
        env = popen.call_args.kwargs["env"]
        self.assertFalse(any(key.startswith("GIT_") for key in env))
        self.assertEqual(env["PATH"], os.environ["PATH"])
        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(popen.call_args.args[0][:-1],
                         ["agy", "--agent", RELAY_AGENT, "--output-format", "stream-json", "-p"])
        proc.wait.assert_called_once_with(timeout=5.0)
        with self.assertRaises(BbxError) as bound:
            self.dispatch()
        self.assertEqual(bound.exception.code, "LEAD_ALREADY_BOUND")
        popen.assert_called_once()

    @patch("boxes.agy_relay.subprocess.Popen")
    def test_invalid_binding_stops_before_launch(self, popen):
        for fields in self.poisons:
            raw = "{" + fields + "}"
            self.path.write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(BbxError) as error:
                self.dispatch()
            self.assertEqual(error.exception.code, "AGY_PROTOCOL_ERROR")
            self.assertEqual(self.path.read_text(), raw)
        popen.assert_not_called()

    @patch("boxes.agy_relay.subprocess.Popen")
    @patch("boxes.agy_relay.os.killpg")
    def test_invalid_stream_event_aborts_process(self, killpg, popen):
        proc = popen.return_value
        killpg.side_effect = [None, ProcessLookupError] * len(self.poisons)
        for fields in self.poisons:
            proc.stdout = self.pipe(('{"event":"progress",' + fields + '}').encode())
            with self.subTest(fields=fields), self.assertRaises(BbxError) as error:
                self.dispatch()
            self.assertEqual(error.exception.code, "AGY_PROTOCOL_ERROR")
            self.assertFalse(self.path.exists())
        self.assertEqual(killpg.call_args_list, [call(proc.pid, signal.SIGTERM), call(proc.pid, 0)] * len(self.poisons))
        self.assertEqual(proc.wait.call_args_list, [call(timeout=5.0)] * len(self.poisons))

    @patch("boxes.agy_relay.subprocess.Popen")
    @patch("boxes.agy_relay.os.killpg")
    def test_interrupt_escalates_only_after_grace_period(self, killpg, popen):
        proc = popen.return_value
        proc.attach_mock(killpg, "killpg")
        proc.pid = 123
        proc.wait.side_effect = [TimeoutExpired("agy", 5), -9]
        with patch("boxes.agy_relay._lines", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.dispatch()
        self.assertEqual(proc.method_calls, [
            call.killpg(proc.pid, signal.SIGTERM), call.wait(timeout=5.0), call.killpg(proc.pid, signal.SIGKILL),
            call.wait(timeout=5.0), call.stdout.close(),
        ])

    @patch("boxes.agy_relay.subprocess.Popen")
    @patch("boxes.agy_relay.os.killpg", side_effect=[None, ProcessLookupError])
    def test_exit_timeout_after_eof_cancels_client(self, killpg, popen):
        proc = popen.return_value
        proc.stdout = self.pipe()
        proc.wait.side_effect = [TimeoutExpired("agy", 5), -15]
        with self.assertRaises(BbxError) as error:
            self.dispatch()
        self.assertEqual(error.exception.code, "AGY_FAILED")
        self.assertEqual(proc.wait.call_args_list, [call(timeout=5.0)] * 2)
        self.assertEqual(killpg.call_args_list, [call(proc.pid, signal.SIGTERM), call(proc.pid, 0)])
        self.assertTrue(proc.stdout.closed)

    @patch("boxes.agy_relay.subprocess.Popen")
    @patch("boxes.agy_relay.os.killpg", side_effect=ProcessLookupError)
    def test_wall_timeout_with_unfinished_line(self, killpg, popen):
        proc = popen.return_value
        proc.stdout = self.pipe(b'{"event":"progress"}\n{"event":', keep_open=True)
        with patch("boxes.agy_relay.LEAD_WALL_TIMEOUT_SEC", 0.05), self.assertRaises(BbxError) as error:
            self.dispatch()
        self.assertEqual(error.exception.code, "AGY_FAILED")
        self.assertIsInstance(error.exception.__cause__, TimeoutExpired)
        killpg.assert_called_once_with(proc.pid, signal.SIGTERM)
        proc.wait.assert_called_once_with(timeout=5.0)
        self.assertTrue(proc.stdout.closed)

    @patch("boxes.agy_relay.subprocess.Popen")
    @patch("boxes.agy_relay.os.killpg")
    def test_failed_leader_leaves_group_to_reap(self, killpg, popen):
        proc = popen.return_value
        proc.stdout = self.pipe()
        proc.wait.return_value = 1
        with patch("boxes.agy_relay.sleep") as sleep, self.assertRaises(BbxError) as error:
            self.dispatch()
        self.assertEqual(error.exception.code, "AGY_FAILED")
        sleep.assert_called_once()
        self.assertEqual(killpg.call_args_list, [
            call(proc.pid, signal.SIGTERM), call(proc.pid, 0), call(proc.pid, signal.SIGKILL),
        ])

    def test_invalid_final_report(self):
        for fields in self.poisons:
            with self.subTest(fields=fields), self.assertRaises(BbxError) as error:
                _report("{" + fields + "}")
            self.assertEqual(error.exception.code, "INVALID_LEAD_REPORT")


class RelayTests(unittest.TestCase):
    def test_indented_final_report_after_progress(self):
        with self.subTest(format="fenced"):
            response = 'Working...\n{"progress": 1}\n```json\n  {\n    "result": {"ok": true}\n  }\n```'
            self.assertEqual(json.loads(_report(response)), {"result": {"ok": True}})
            with self.assertRaises(BbxError):
                _report(response + "\ntrailing text")
        with self.subTest(format="bare"):
            report = {"state": "completed", "verified_sha": "a" * 40, "assumptions": ["文档由另一支负责"]}
            response = 'Checking gate\n{"progress": 1}\n  ' + json.dumps(report, indent=2).replace("\n", "\n  ")
            self.assertEqual(json.loads(_report(response)), report)

    def test_agent_declares_communication_only(self):
        path = Path(__file__).resolve().parents[2] / "boxes/conductor/agents" / (RELAY_AGENT + ".md")
        doc = path.read_text()
        for anchor in (SQUAD_AGENT, "mainAgent: true", "subagent: false", "tools: [invoke_subagent, send_message]"):
            self.assertIn(anchor, doc)
