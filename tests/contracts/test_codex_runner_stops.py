"""Durable attempt handoff and process ownership evidence."""

from dataclasses import replace
import json
import os
import signal
from unittest.mock import patch

from boxes.codex_runner import _stops
from boxes.codex_runner._app_hold import publish
from boxes.codex_runner.runner import _StartReport, _TURN_CONTROL_TIMEOUT_SEC, _CANCEL_RECEIPT_TIMEOUT_SEC
from boxes.codex_runner._defaults import CONTROL_TIMEOUT
from contracts.policies.model_policy import DETACH_TIMEOUT_SEC
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, PoolBinding
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase


class StopTests(LiveRunnerTestBase):
    subprocess_app_server = False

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

    def test_double_absence_rereads_stop_after_atomic_handoff(self):
        identity = AttemptIdentity("request", "a", "lease", 1)
        binding = PoolBinding("pool", "thread", "turn", "lease", 1)
        _stops.record_start(self.config, "request", "a", binding, os.getpid())
        read = _stops._read

        def concurrent(path):
            if path.parent.name == "turn-starts":
                _stops.record_stop(self.config, "request", "a", binding)
                _stops.remove_start(self.config, identity)
            return read(path)

        with patch.object(_stops, "_read", concurrent):
            self.assertTrue(self.runner.recorded_stop("request", "a", "lease", 1, None, None, None).confirmed)

    def test_exchange_failure_preserves_first_reservation(self):
        starts = _StartReport()
        req = replace(self.request, budget=BudgetEnvelope(attempt_id="a"))
        with patch("boxes.codex_runner.runner.exchange", side_effect=OSError):
            with self.assertRaises(OSError):
                self.runner._run({}, {}, req, starts, None)
        self.assertEqual(starts.pending, "a")
        self.assertTrue(starts.interrupted(req, 75, "pool_unavailable").stop_unconfirmed)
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
