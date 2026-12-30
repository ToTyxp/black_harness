"""Durable attempt handoff and process ownership evidence."""

from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boxes.codex_runner import CodexRunner, _stops
from boxes.codex_runner._app_hold import publish, released
from boxes.codex_runner.runner import _StartReport, _TURN_CONTROL_TIMEOUT_SEC, _CANCEL_RECEIPT_TIMEOUT_SEC
from boxes.codex_runner._defaults import CONTROL_TIMEOUT
from contracts.policies.model_policy import DETACH_TIMEOUT_SEC
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, PoolBinding, TurnRequest
from tests.contracts._codex_runner_test_base import InProcessAppServer, LiveRunnerTestBase, thread_response


class StopTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_late_reply_promotes_the_original_start_before_interrupt(self):
        self.check_late_start(fail_write=False)

    def test_failed_late_promotion_still_interrupts_and_charges_the_attempt(self):
        with self.assertLogs(level="ERROR"):
            self.check_late_start(fail_write=True)

    def check_late_start(self, *, fail_write):
        send = InProcessAppServer.send
        write = _stops.write_private
        pending = []
        records = {}
        bindings = []

        def delay(app, message):
            method = message.get("method")
            if method in ("turn/start", "turn/interrupt"):
                path, = (self.config / "turn-starts").glob("*.json")
                records[method] = json.loads(path.read_bytes())
            if method == "turn/start":
                pending.append(message["id"])
                return
            if method == "thread/turns/list" and pending:
                # Only detach can request this page, after the handshake timed out.
                app.fake.reply(pending.pop(), {"turn": {"id": "late"}})
            return send(app, message)

        def persist(path, data):
            if fail_write and path.parent.name == "turn-starts" and json.loads(data)["turn_id"] == "late":
                raise OSError("cannot promote start")
            write(path, data)

        request = replace(self.request, lease_id="lease", generation=3, budget=BudgetEnvelope(attempt_id="a"),
                          on_pool_binding=bindings.append)
        with (patch.object(InProcessAppServer, "send", delay), patch.object(_stops, "write_private", persist),
              patch("boxes.codex_runner.turn.APP_RPC_TIMEOUT_SEC", 0.1)):
            result = self.runner.run_turn(request, request_id="req")
        self.assertEqual((result.reason, result.started_attempt_ids), ("turn_timeout", ("a",)))
        self.assertFalse(result.stop_unconfirmed or bindings)
        self.assertEqual([row["turnId"] for row in self.log("turn/interrupt")], ["late"])
        provisional = records["turn/start"]
        self.assertTrue(provisional["turn_id"].startswith("pending-"))
        expected = provisional if fail_write else dict(provisional, turn_id="late")
        self.assertEqual(records["turn/interrupt"], expected)
        self.assertEqual(result.turn_id, None if fail_write else "late")
        proof = self.runner.recorded_stop("req", "a", "lease", 3, result.pool_instance_id,
                                          result.session_id, result.turn_id)
        self.assertEqual((proof.confirmed, proof.reason, proof.turn_id), (True, "stopped", expected["turn_id"]))

    def test_failed_normal_promotion_never_publishes_or_refunds_the_start(self):
        write = _stops.write_private
        bindings = []

        def fail_promotion(path, data):
            if path.parent.name == "turn-starts" and not json.loads(data)["turn_id"].startswith("pending-"):
                raise OSError("cannot promote start")
            write(path, data)

        request = replace(self.request, prompt="Idle turn", lease_id="lease", generation=2,
                          budget=BudgetEnvelope(attempt_id="a"), on_pool_binding=bindings.append)
        with patch.object(_stops, "write_private", fail_promotion):
            result = self.runner.run_turn(request, request_id="req")
        self.assertEqual((result.reason, result.started_attempt_ids), ("app_server_error", ("a",)))
        self.assertIsNone(result.turn_id)
        self.assertFalse(bindings or result.stop_unconfirmed)
        proof = self.runner.recorded_stop("req", "a", "lease", 2, result.pool_instance_id, result.session_id, None)
        self.assertEqual((proof.confirmed, proof.reason), (True, "stopped"))
        self.assertTrue(proof.turn_id.startswith("pending-"))

    def test_failed_provisional_write_withholds_pool_binding_until_settlement(self):
        send = InProcessAppServer.send
        write = _stops.write_private

        def stall(app, message):
            if message.get("method") not in ("thread/resume", "thread/turns/list"):
                return send(app, message)

        def persist(path, data):
            if path.parent.name == "turn-starts":
                raise OSError("cannot persist provisional evidence")
            write(path, data)

        request = replace(self.request, session_id="prior", lease_id="lease", generation=1,
                          budget=BudgetEnvelope(attempt_id="attempt"))
        with (patch.object(InProcessAppServer, "send", stall), patch.object(_stops, "write_private", persist),
              patch("boxes.codex_runner.turn.APP_RPC_TIMEOUT_SEC", 0.05),
              patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05), self.assertLogs(level="ERROR")):
            result = self.runner.run_turn(request, request_id="req")
            self.assertTrue(result.stop_unconfirmed and result.start_unknown)
            self.assertFalse(result.can_retry_salvage or result.started_attempt_ids)
            self.assertIsNone(result.pool_instance_id)
            self.assertTrue(self.runner.drain_pool(5))
        proof = self.runner.recorded_stop("req", "attempt", "lease", 1, None, None, None)
        self.assertTrue(proof.proves_unstarted(AttemptIdentity("req", "attempt", "lease", 1)))

    def test_confirmed_stop_removes_readonly_module_cache(self):
        created = []

        def populate_cache(params, sid):
            temporary = Path(params["config"]["shell_environment_policy"]["set"]["TMPDIR"])
            module = temporary / "go-mod/example.org/pkg@v1.0.0"
            module.mkdir(parents=True)
            (module / "pkg.go").write_text("package pkg\n")
            module.chmod(0o555)
            module.parent.chmod(0o555)
            created.append(temporary)
            return thread_response(params, sid)

        with patch("tests.contracts._codex_runner_test_base.thread_response", populate_cache):
            result = self.runner.run_turn(replace(self.request, sandbox="cow"))
        self.assertTrue(result.ok, result)
        self.assertFalse(result.stop_unconfirmed)
        self.assertNotIn("turn_tmp_retained", result.metrics)
        temporary, = created
        self.assertFalse(temporary.exists())

    def test_retry_is_registered_before_reservation_and_both_stops_survive(self):
        self.use_rejection_fixture()
        observed = []

        def reserve(previous):
            paths = list((self.config / "turn-starts").glob("*.json"))
            observed.extend(json.loads(path.read_text()) for path in paths)
            return "a:2"

        request = replace(self.request, prompt="Fail completed ultrafast", lease_id="lease", generation=1,
                          budget=BudgetEnvelope(attempt_id="a", max_attempts=2), reserve_attempt=reserve)
        result = self.runner.run_turn(request, request_id="request")
        self.assertTrue(result.ok, result)
        self.assertEqual(result.started_attempt_ids, ("a", "a:2"))
        self.assertEqual(len(observed), 1)
        self.assertEqual(len(observed[0]), 9)
        self.assertEqual(observed[0]["attempt_id"], "a:2")
        self.assertEqual(observed[0]["thread_id"], result.session_id)
        self.assertNotIn(":", observed[0]["turn_id"])
        self.assertFalse(list((self.config / "turn-starts").glob("*.json")))
        for attempt, start in zip(result.started_attempt_ids, self.log("turn/start"), strict=True):
            proof = self.runner.recorded_stop("request", attempt, "lease", 1, result.pool_instance_id,
                                              result.session_id, start["turnId"])
            self.assertTrue(proof.confirmed)
        self.assertEqual(self.runner.run_turn(request, request_id="request").reason, "lease_busy")


class OfflineStopTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config = root / "runtime"
        self.runner = CodexRunner(config_dir=self.config, turn_tmp_root=root / "turns")
        self.request = TurnRequest(str(root), str(root), "First turn")

    def test_unstarted_recovery_does_not_replace_conflicting_evidence(self):
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        binding = PoolBinding("pool", "thread", "real", "lease", 1)
        _stops.record_start(self.config, "req", "attempt", binding, os.getpid())
        with self.assertRaises(OSError):
            _stops.record_detaching_unstarted(self.config, identity, "pool", os.getpid())
        with self.assertRaises(OSError):
            _stops.record_unstarted(self.config, identity, "pool")
        self.assertFalse(list((self.config / "turn-stops").glob("*.json")))
        _stops.record_stop(self.config, "req", "attempt", binding)
        with self.assertRaises(OSError):
            _stops.record_unstarted(self.config, identity, "pool")
        proof = self.runner.recorded_stop("req", "attempt", "lease", 1, "pool", "thread", "real")
        self.assertEqual((proof.confirmed, proof.reason), (True, "stopped"))

    def test_detaching_unstarted_requires_exact_evidence_and_original_pool_release(self):
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        binding = PoolBinding("pool", lease_id="lease", generation=1)
        _stops.record_detaching_unstarted(self.config, identity, "pool", 123)
        path, = (self.config / "turn-starts").glob("*.json")
        original = json.loads(path.read_bytes())

        def proof(expected=binding, released=True):
            return _stops.read_stop(self.config, "req", "attempt", expected,
                                    lambda pool: released and pool == "pool")

        self.assertTrue(_stops.has_record(self.config, identity))
        self.assertFalse(self.runner.fence_offline_unstarted(identity).confirmed)
        for alive in (os.getpid(), 123):
            with patch.object(_stops, "_exited", side_effect=lambda pid: pid != alive):
                self.assertFalse(proof().confirmed)
        with patch.object(_stops, "_exited", return_value=True):
            self.assertFalse(proof(released=False).confirmed)
            self.assertTrue(proof().proves_unstarted(identity))
            for bad in (replace(binding, pool_instance_id="other"), replace(binding, thread_id="prior"),
                        replace(binding, turn_id="real")):
                self.assertFalse(proof(bad).confirmed)
            for key, value in (("request_id", "other"), ("attempt_id", "other"), ("lease_id", "other"),
                               ("generation", True), ("pool_instance_id", "other"), ("not_started", 1),
                               ("pool_pid", False), ("app_pid", 0), ("turn_id", "pending-1"), ("thread_id", None)):
                path.write_text(json.dumps({**original, key: value}))
                self.assertFalse(proof().confirmed, key)
            path.write_text(json.dumps(original))
            self.assertFalse(_stops.covered_starts(self.config, apply=True))
            self.assertTrue(path.exists())
        _stops.record_unstarted(self.config, identity, "pool")
        self.assertTrue(proof(released=False).proves_unstarted(identity))
        stop, = (self.config / "turn-stops").glob("*.json")
        stop.write_bytes(b"{}")
        with patch.object(_stops, "_exited", return_value=True):
            self.assertFalse(proof().confirmed)

    def test_double_absence_rereads_stop_after_atomic_handoff(self):
        for attempt in ("a", "a:2"):
            with self.subTest(attempt=attempt):
                self.check_atomic_handoff(attempt)

    def check_atomic_handoff(self, attempt):
        identity = AttemptIdentity("request", attempt, "lease", 1)
        binding = PoolBinding("pool", "thread", "turn", "lease", 1)
        _stops.record_start(self.config, "request", attempt, binding, os.getpid())
        read = _stops._read

        def concurrent(path):
            if path.parent.name == "turn-starts":
                _stops.record_stop(self.config, "request", attempt, binding)
                _stops.remove_start(self.config, identity)
            return read(path)

        with patch.object(_stops, "_read", concurrent):
            self.assertTrue(self.runner.recorded_stop("request", attempt, "lease", 1, None, None, None).confirmed)

    def test_connection_failure_leaves_first_reservation_unused(self):
        starts = _StartReport()
        req = replace(self.request, budget=BudgetEnvelope(attempt_id="a"))
        with patch("boxes.codex_runner.transport.read_state", return_value={"token": "token"}), \
                patch.object(self.runner.transport, "connect", side_effect=ConnectionRefusedError):
            with self.assertRaises(ConnectionRefusedError):
                self.runner._run({}, {}, req, starts, None)
        result = starts.interrupted(req, 75, "pool_unavailable")
        self.assertFalse(result.start_unknown or result.stop_unconfirmed)
        self.assertTrue(result.can_retry_salvage)

    def test_send_failure_preserves_first_reservation(self):
        starts = _StartReport()
        req = replace(self.request, budget=BudgetEnvelope(attempt_id="a"))
        client, peer = socket.socketpair()
        with client, peer, patch("boxes.codex_runner.transport.read_state", return_value={"token": "token"}), \
                patch.object(self.runner.transport, "connect", return_value=client), \
                patch.object(socket.socket, "sendall", side_effect=ConnectionResetError):
            with self.assertRaises(ConnectionResetError):
                self.runner._run({}, {}, req, starts, None)
        self.assertEqual(starts.pending, "a")
        result = starts.interrupted(req, 75, "pool_unavailable")
        self.assertTrue(result.start_unknown and result.stop_unconfirmed)
        self.assertFalse(result.can_retry_salvage)

    def test_control_deadline_includes_detach_timeout(self):
        self.assertEqual(_TURN_CONTROL_TIMEOUT_SEC, DETACH_TIMEOUT_SEC + CONTROL_TIMEOUT)
        self.assertEqual(_TURN_CONTROL_TIMEOUT_SEC, _CANCEL_RECEIPT_TIMEOUT_SEC)

    def test_unlocked_hold_never_signals_stale_process_group(self):
        self.config.mkdir(mode=0o700)
        os.close(self.runner._lock_pool(create=True))
        publish(self.config, "old", os.getpid())
        with patch("os.killpg") as signal_group, patch("os.getpgid") as lookup:
            self.assertTrue(self.runner.drain_pool())
            lookup.assert_not_called()
            signal_group.assert_not_called()

    def test_daemon_sigkill_leaves_only_the_inherited_app_lock(self):
        self.config.mkdir(mode=0o700)
        pool_fd = self.runner._lock_pool(create=True)
        app_fd = self.runner._try_lock("app-hold.lock", create=True)
        wait = [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"]
        with (subprocess.Popen(wait, stdin=subprocess.PIPE, pass_fds=(pool_fd,)) as daemon,
              subprocess.Popen(wait, stdin=subprocess.PIPE, pass_fds=(app_fd,), start_new_session=True) as app):
            os.close(pool_fd)
            os.close(app_fd)
            publish(self.config, "old", app.pid)
            identity = AttemptIdentity("req", "attempt", "lease", 1)
            with patch.object(os, "getpid", return_value=daemon.pid):
                _stops.record_detaching_unstarted(self.config, identity, "old", app.pid)
            args = ("req", "attempt", "lease", 1, "old", None, None)
            self.assertFalse(self.runner.recorded_stop(*args).confirmed)
            daemon.kill()
            daemon.wait(timeout=5)
            self.assertFalse(released(self.config))
            self.assertFalse(self.runner.recorded_stop(*args).confirmed)
            self.assertTrue(self.runner.drain_pool(5))
            self.assertEqual(app.wait(timeout=5), -signal.SIGTERM)
            self.assertTrue(released(self.config))
            self.assertTrue(self.runner.recorded_stop(*args).proves_unstarted(identity))

    def test_held_lock_requires_matching_group_and_release(self):
        self.config.mkdir(mode=0o700)
        os.close(self.runner._lock_pool(create=True))
        hold = self.runner._try_lock("app-hold.lock", create=True)
        publish(self.config, "old", 12345)
        with os.fdopen(hold, "rb") as owner, patch("os.killpg") as signal_group:
            with patch("os.getpgid", return_value=54321):
                self.assertFalse(self.runner.drain_pool(0.02))
                signal_group.assert_not_called()
            with patch("os.getpgid", return_value=12345):
                signal_group.side_effect = lambda *_: owner.close()
                self.assertTrue(self.runner.drain_pool(1))
                signal_group.assert_called_once_with(12345, signal.SIGTERM)
