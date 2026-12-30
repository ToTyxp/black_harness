"""Runner preflight, app-server routing, local Unix transport, and pool lifecycle contracts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from threading import Event
import tomllib
import unittest
from unittest.mock import AsyncMock, Mock, call, create_autospec, patch

from boxes.codex_runner import CodexRunner, DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS, PoolTransport
from boxes.codex_runner._app_hold import publish, reap
from boxes.codex_runner._diagnostics import DAEMON_LOG, LOG_LIMIT, drain_stderr, open_log
from boxes.codex_runner._stops import record_start, record_stop, record_unstarted
from boxes.codex_runner.app_server import AppServer, TurnRoute
from boxes.codex_runner.daemon import Pool, TurnConnection
from boxes.codex_runner.home import (
    child_environment, inherited_effort, native_config_digest, prepare_home,
    proxy_preflight,
)
from boxes.codex_runner.runner import _StartReport, _request, _result
from boxes.codex_runner.transport import LineReader, UnixPoolTransport, check_cancelled, new_socket_path, remove_socket
from boxes.codex_runner.turn import Turn
from boxes.codex_runner.wire import PoolProtocolError, decode, encode, read_state
from contracts.ports.guard_contract import RpcApprovalDecision, TurnSandboxRequest
from contracts.policies.model_policy import VALID_REASONING_EFFORTS, get_pool_policy, resolve_role_turn_policy
from contracts.ports.runner_contract import (
    CODEX_HOME_MAX_LOG_DB_BYTES, AttemptIdentity, BudgetEnvelope, PoolBinding, PoolLiveSnapshot, TurnRequest, WORKER_RECEIPT_SCHEMA,
)
from contracts.primitives.atomic_io import file_lock
from contracts.primitives.text_budget import HeadTailBytesBuffer
from contracts.primitives.runtime_env import resolve_canonical_path, sandbox_prefix
from tests.contracts._codex_runner_test_base import (
    APPROVALS, CUSTOM_SCHEMA, LiveRunnerTestBase, sandbox_policy, thread_response,
)


class OfflineRunnerTests(unittest.TestCase):
    def test_snapshot_switch_at_launch_gate_precedes_any_control(self):
        path = Path(self.enterContext(TemporaryDirectory())).resolve()
        runner = CodexRunner(config_dir=path / "runtime", sandbox_resolver=sandbox_policy,
                             turn_tmp_root=path / "turns")
        request = TurnRequest(str(path), str(path), "First turn")
        root = path / "old" / "bbx-runtime"
        root.mkdir(parents=True)
        current = path / "current"
        current.symlink_to(root.parent)
        new = path / "new"
        new.mkdir()
        acquire = runner._try_launch_gate

        def switch():
            current.unlink()
            current.symlink_to(new)
            return acquire()

        with (patch.dict(os.environ, CODEX_HOME=str(path / "home")),
              patch("boxes.codex_runner.runner.PACKAGE_ROOT", root),
              patch("boxes.codex_runner.runner.proxy_preflight", return_value={}),
              patch("boxes.codex_runner.runner.executable", return_value=sys.executable),
              patch("boxes.codex_runner.runner.checked_bin_paths"),
              patch.object(runner, "_try_launch_gate", side_effect=switch) as gate,
              patch("boxes.codex_runner.runner.control") as control,
              patch.object(runner.transport, "launch") as launch):
            result = runner.run_turn(request)
        gate.assert_called_once_with()
        self.assertEqual((result.phase, result.reason), ("release", "STALE_SNAPSHOT"))
        control.assert_not_called()
        launch.assert_not_called()

    def test_exec_policy_validates_overrides_before_dispatch(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())).resolve()
        runner = CodexRunner(config_dir=path / "runtime")
        preflight = self.enterContext(patch("boxes.codex_runner.runner.proxy_preflight"))
        for sandbox in ("readonly", "cow"):
            req = TurnRequest(str(path), str(path), "First turn", sandbox=sandbox)
            for level in VALID_REASONING_EFFORTS:
                turn = _request(replace(req, effort=level.upper(), service_tier=" FLEX "))
                self.assertEqual((turn["effort"], turn["service_tier"]), (level, "flex"))
            for invalid in (replace(req, effort="unsupported"), replace(req, model=" padded "),
                            replace(req, service_tier="unsupported")):
                self.assertEqual(runner.run_turn(invalid).reason, "invalid_codex_request")
        preflight.assert_not_called()

    def test_startup_diagnostics_keep_both_edges(self):
        diagnostics = HeadTailBytesBuffer(256)
        for chunk in (b"begin\n", b"x" * 4096, b"\nend"):
            diagnostics.feed(chunk)
        self.assertRegex(diagnostics.text(), r"(?s)^begin.*elided.*end$")
        self.assertLessEqual(len(diagnostics.text().encode()), 256)

    def test_offline_fence_and_cold_gc_share_three_nonblocking_locks(self):
        config = Path(self.enterContext(TemporaryDirectory()))
        runner = CodexRunner(config_dir=config, turn_tmp_root=config / "tmp")
        home = config / "codex-home"
        home.mkdir()
        logs = [home / ("logs_2.sqlite" + suffix) for suffix in ("", "-wal", "-shm")]
        with logs[0].open("wb") as stream:
            stream.truncate(CODEX_HOME_MAX_LOG_DB_BYTES - 2)
        logs[1].write_bytes(b"x")
        logs[2].touch()
        protected = [home / name for name in ("state_5.sqlite", "thread_history_1.sqlite-wal", "sessions")]
        for path in protected:
            path.touch()
        binding = PoolBinding("pool", "thread", "turn", "lease", 1)
        for attempt in ("same", "different"):
            record_start(config, "req", attempt, binding, os.getpid())
            record_stop(config, "req", attempt, binding if attempt == "same" else replace(binding, turn_id="other"))
        with patch("os.kill") as kill, patch("os.killpg") as group:
            self.assertFalse(runner.gc()["logs_2"])
            logs[2].write_bytes(b"x")
            report = runner.gc()
            self.assertCountEqual(report["logs_2"], list(map(str, logs)))
            self.assertEqual(len(report["turn_starts"]), 1)
            self.assertFalse(list(config.glob("*.lock")))
            identity = AttemptIdentity("req", "absent", "lease", 2)
            for lock in (".pool-launch.lock", "pool.lock", "app-hold.lock"):
                with file_lock(config / lock):
                    self.assertFalse(runner.fence_offline_unstarted(identity).confirmed)
                    self.assertFalse(runner.gc(apply=True)["turn_starts"])
                    self.assertTrue(all(path.exists() for path in logs))
            self.assertTrue(runner.fence_offline_unstarted(identity).proves_unstarted(identity))
            self.assertFalse(runner.fence_offline_unstarted(identity).confirmed)
            runner.gc(apply=True)
            kill.assert_not_called()
            group.assert_not_called()
        self.assertTrue(all(path.exists() for path in protected))
        self.assertFalse(any(path.exists() for path in logs))
        self.assertEqual(len(list((config / "turn-starts").glob("*.json"))), 1)
        self.assertEqual(len(list((config / "turn-stops").glob("*.json"))), 3)

    def test_only_matching_provisional_start_can_coexist_with_unstarted(self):
        config = Path(self.enterContext(TemporaryDirectory()))
        runner = CodexRunner(config_dir=config)
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        record_unstarted(config, identity, "pool")
        for pool, turn, valid in (("old", "pending-1", False), ("pool", "real", False), ("pool", "pending-1", True)):
            record_start(config, "req", "attempt", PoolBinding(pool, "thread", turn, "lease", 1), os.getpid())
            proof = runner.recorded_stop("req", "attempt", "lease", 1, None, None, None)
            self.assertEqual(proof.proves_unstarted(identity), valid)

    def test_reap_signals_held_group_after_leader_exits(self):
        config = Path(self.enterContext(TemporaryDirectory()))
        pid = os.getpgrp() + 1
        publish(config, "pool", pid)
        with (file_lock(config / "app-hold.lock"), patch("os.getpgid", side_effect=ProcessLookupError),
              patch("os.killpg") as kill):
            self.assertFalse(reap(config, time.monotonic(), "pool"))
        self.assertEqual(kill.call_args_list, [call(pid, signal.SIGTERM), call(pid, signal.SIGKILL)])

    def test_gc_retains_live_turn_under_cache_case_alias(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        cache = root / "Cache"
        cache.mkdir()
        alias = root / "cache"
        if not alias.exists() or resolve_canonical_path(alias) != cache:
            self.skipTest("requires case-insensitive storage with canonical spelling")
        with patch.dict(os.environ, BBX_CACHE_DIR=str(alias)):
            runner = CodexRunner(config_dir=root)
        prefix = sandbox_prefix("turn", root)
        live = cache / "bbx-turn-tmp" / (prefix + "live")
        stale = live.with_name(prefix + "stale")
        live.mkdir(parents=True)
        stale.mkdir()
        (stale / "source.go").touch()
        stale.chmod(0o555)
        with patch.object(runner, "_sandbox_liveness", return_value=((str(root), str(live)),)):
            runner.gc(apply=True)
        self.assertTrue(live.is_dir())
        self.assertFalse(stale.exists())

    def test_launcher_reads_private_failure_diagnostics(self):
        config = Path(self.enterContext(TemporaryDirectory()))

        def launch(*args, stderr, **kwargs):
            stderr.write(b"head" + b"x" * 5000 + b"tail")
            return Mock(pid=123, stdin=io.BytesIO(), poll=Mock(return_value=1))

        with patch("subprocess.Popen", side_effect=launch), patch("os.killpg"):
            with self.assertRaisesRegex(OSError, "(?s)head.*elided.*tail"):
                UnixPoolTransport().launch(config, 4, {"codex": "test", "snapshot_root": "/"}, {},
                                           time.monotonic() + 2)
        self.assertEqual((config / "pool-daemon.stderr.log").stat().st_mode & 0o777, 0o600)

    def test_daemon_inherited_stderr_follows_rotation(self):
        path = Path(self.enterContext(TemporaryDirectory())) / DAEMON_LOG
        script = """
import os
from pathlib import Path
import sys
from boxes.codex_runner._diagnostics import LOG_LIMIT, RollingLog

sys.stderr = RollingLog(sys.stderr.buffer, Path(sys.argv[1]))
print("head" + "x" * LOG_LIMIT + "tail", file=sys.stderr, flush=True)
os.write(2, b"direct write\\n")
print("continued", file=sys.stderr, flush=True)
"""
        with open_log(path) as diagnostics:
            subprocess.run([sys.executable, "-B", "-c", script, str(path)], stderr=diagnostics,
                           check=True, timeout=5)
            self.assertFalse(os.path.samestat(os.fstat(diagnostics.fileno()), path.stat()))
        data = path.read_bytes()
        self.assertLessEqual(len(data), LOG_LIMIT)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(data.startswith(b"head"))
        self.assertTrue(data.endswith(b"tail\ndirect write\ncontinued\n"))

    def test_launch_timeout_reaps_group_with_bounded_waits(self):
        process = Mock(pid=123, stdin=io.BytesIO(), stderr=io.BytesIO())
        process.wait.side_effect = [subprocess.TimeoutExpired("daemon", 1), -9]
        with patch("subprocess.Popen", return_value=process), patch("os.killpg") as killpg:
            with self.assertRaises(TimeoutError):
                UnixPoolTransport().launch(Path(self.enterContext(TemporaryDirectory())), 4, {"codex": "test", "snapshot_root": "/"}, {}, 0)
        self.assertEqual(killpg.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
        self.assertEqual(process.wait.call_count, 2)
        for invocation in process.wait.call_args_list:
            self.assertGreater(invocation.kwargs["timeout"], 0)

    def test_switch_requires_launch_lock_and_observed_pid_exit(self):
        runner = CodexRunner(config_dir=Path(self.enterContext(TemporaryDirectory())))
        swap = Mock()
        gate = runner._try_launch_gate()
        try:
            with self.assertRaisesRegex(RuntimeError, "launch lock"):
                runner.drain_under_launch_lock(swap, 0.05)
        finally:
            os.close(gate)
        lock = runner._lock_pool(create=True)

        def stop(*args):
            os.close(lock)
            return {"stopping": True, "pid": os.getpid()}

        with patch("boxes.codex_runner.runner.control", side_effect=stop):
            with self.assertRaisesRegex(RuntimeError, "drain"):
                runner.drain_under_launch_lock(swap, 0.15)
        swap.assert_not_called()

    def test_drain_cannot_succeed_on_pid_change_while_locked(self):
        runner = CodexRunner(config_dir=Path(self.enterContext(TemporaryDirectory())))
        lock = runner._lock_pool(create=True)
        self.addCleanup(os.close, lock)
        replies = [{"stopping": True, "pid": 123}, {"running": True, "pid": 456}]
        with patch("boxes.codex_runner.runner.control", side_effect=replies + [{}] * 4) as control:
            self.assertFalse(runner.drain_pool(0.2))
        self.assertGreaterEqual(control.call_count, 2)

    def test_matching_live_pool_owns_admission_through_reaping(self):
        transport = create_autospec(PoolTransport, instance=True)
        runner = CodexRunner(config_dir=Path(self.enterContext(TemporaryDirectory())), transport=transport)
        identity = dict(snapshot_root="snapshot")
        for phase in ("DRAINING", "REAPING"):
            status = dict(identity, running=True, stopping=False, pid=os.getpid(), phase=phase)
            with patch("boxes.codex_runner.runner.control", return_value=status) as control:
                runner._ensure_pool(identity, {}, None, ())
                self.assertEqual([args.args[2] for args in control.call_args_list], ["status"])
        transport.launch.assert_not_called()

    def test_rotation_waits_for_observed_pid_after_lock_release(self):
        transport = create_autospec(PoolTransport, instance=True)
        runner = CodexRunner(config_dir=Path(self.enterContext(TemporaryDirectory())), transport=transport)
        old = {"running": True, "pid": os.getpid(), "stopping": False}
        with patch("boxes.codex_runner.runner.control", side_effect=[old, dict(old, stopping=True), {}, {}]), \
                patch("boxes.codex_runner.runner.POOL_STARTUP_TIMEOUT_SEC", 0.12):
            with self.assertRaises(TimeoutError):
                runner._ensure_pool({"snapshot_root": "new"}, {}, None, ())
        transport.launch.assert_not_called()

    def test_poison_json_rejected_by_pool_receipt_and_models_cache(self):
        request = TurnRequest("/", "/", "Example", output_schema=CUSTOM_SCHEMA)
        with TemporaryDirectory() as tmp:
            self.enterContext(patch.dict(os.environ, HOME=tmp, CODEX_HOME=tmp))
            cache = prepare_home(Path(tmp), {}) / "models_cache.json"
            cache.write_text('{"models":[{"additional_speed_tiers":["fast"]}]}', encoding="utf-8")
            prepare_home(Path(tmp), {})
            self.assertTrue(cache.exists())
            for poison in ('{"x":1,"x":2}', "NaN", "1e999"):
                with self.subTest(poison=poison):
                    raw = '{"models":[{"additional_speed_tiers":["fast"],"extra":' + poison + '}]}'
                    with self.assertRaisesRegex(PoolProtocolError, "^Invalid pool message JSON$"):
                        decode(raw.encode() + b"\n")
                    result = _result(request, {"status": 0, "final": raw})
                    self.assertEqual((result.ok, result.exit_code, result.reason), (False, 70, "receipt_invalid"))
                    cache.write_text(raw, encoding="utf-8")
                    prepare_home(Path(tmp), {})
                    self.assertFalse(cache.exists())

    def test_pool_encode_rejects_nonfinite_numbers(self):
        for value in (float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(PoolProtocolError):
                encode({"value": value})

    def test_live_status_distinguishes_unreachable_from_idle(self):
        with TemporaryDirectory() as tmp:
            runner = CodexRunner(config_dir=Path(tmp))
            idle = PoolLiveSnapshot(running=False)
            unreachable = PoolLiveSnapshot(running=False, reachable=False, error="pool_unreachable")
            self.assertEqual(runner.read_pool_live_status(), idle)
            with os.fdopen(runner._lock_pool(create=True), "rb"):
                self.assertEqual(runner.read_pool_live_status(), unreachable)
                status = dict(running=True, stopping=False, pid=123, snapshot_root=tmp, pool_instance_id="pool",
                              active_turns=0, live_turns=[], recent_tok_per_sec=None, cache_hit_rate=None)
                for invalid in ({"running": True}, dict(status, pid=True), dict(status, pool_instance_id=""),
                                dict(status, live_turns={}),
                                dict(status, active_turns=1), dict(status, cache_hit_rate=2),
                                dict(status, recent_tok_per_sec=float("nan"))):
                    with self.subTest(invalid=invalid), patch("boxes.codex_runner.runner.control", return_value=invalid):
                        self.assertEqual(runner.read_pool_live_status(), unreachable)
            self.assertEqual(runner.read_pool_live_status(), idle)

    def test_turn_dispatch_requires_explicit_frame_types(self):
        runner = CodexRunner()
        req = TurnRequest("/", "/", "Example")
        conn, stream = Mock(), Mock()
        with patch("boxes.codex_runner.runner.exchange") as exchange:
            exchange.return_value.__enter__.return_value = conn, stream
            for invalid in ({"status": 0}, {"frame_type": "unknown", "status": 0}):
                stream.read.return_value = invalid
                with self.assertRaises(PoolProtocolError):
                    runner._run({}, {}, req, _StartReport(), Mock())
            result = {"frame_type": "result", "status": 0, "approval_id": 3}
            stream.read.side_effect = [
                {"frame_type": "approval", "approval_id": 1, "method": APPROVALS[0], "params": {}},
                {"frame_type": "reserve_attempt", "approval_id": 2, "reserve_attempt": "a"},
                result,
            ]
            self.assertEqual(runner._run({}, {}, req, _StartReport(), Mock()), result)
            replies = [json.loads(call.args[0]) for call in conn.sendall.call_args_list]
            self.assertEqual([(r["frame_type"], r["approval_id"]) for r in replies],
                             [("approval", 1), ("reserve_attempt", 2)])

    def test_missing_stop_requires_matching_start_dead_processes_and_released_lock(self):
        with TemporaryDirectory() as tmp:
            runner = CodexRunner(config_dir=Path(tmp))
            binding = PoolBinding("original", "thread", "turn", "lease", 1)
            record_start(Path(tmp), "request", "attempt", binding, 123)
            args = ("request", "attempt", "lease", 1, "original", "thread", "turn")
            unbound = (*args[:4], None, None, None)

            def confirmed(*values):
                return runner.recorded_stop(*values).confirmed

            with patch.object(os, "kill", side_effect=ProcessLookupError):
                self.assertFalse(confirmed(*args))  # Missing lock file.
                self.assertFalse(confirmed(*unbound))
                lock = runner._lock_pool(create=True)
                try:
                    with patch("boxes.codex_runner.runner.control", return_value={"running": False}):
                        self.assertFalse(confirmed(*args))
                    with patch("boxes.codex_runner.runner.control",
                               return_value={"running": True, "pool_instance_id": "original"}):
                        self.assertFalse(confirmed(*unbound))
                finally:
                    os.close(lock)
                self.assertFalse(confirmed(*args))  # Missing app-server lock.
                hold = runner._try_lock("app-hold.lock", create=True)
                try:
                    self.assertFalse(confirmed(*args))
                finally:
                    os.close(hold)
                self.assertTrue(confirmed(*args))
                proof = runner.recorded_stop(*unbound)
                self.assertTrue(proof.confirmed)
                self.assertEqual((proof.reason, proof.pool_instance_id, proof.thread_id, proof.turn_id),
                                 ("pool_exited", "original", "thread", "turn"))
                self.assertFalse(confirmed(*args[:4], None, "wrong", None))
                for index, value in enumerate(args):
                    wrong = list(args)
                    wrong[index] = 2 if index == 3 else "wrong"
                    self.assertFalse(confirmed(*wrong), value)
            for outcome in (PermissionError, None, [ProcessLookupError, None]):
                with patch.object(os, "kill", side_effect=outcome):
                    self.assertFalse(confirmed(*args))
                with patch.object(os, "kill", side_effect=outcome):
                    self.assertFalse(confirmed(*unbound))

    def test_role_models_stay_independent_when_review_delegates_to_codex(self) -> None:
        models = {"review": None, "exec": "exec-model", "worker": "worker-model"}
        defaults = {role: replace(resolve_role_turn_policy(role), model=model)
                    for role, model in models.items()}
        with patch("contracts.policies.model_policy.get_role_policy", side_effect=defaults.__getitem__):
            for role, sandbox in (("review", "cow"), ("exec", "cow"), ("worker", "readonly")):
                with self.subTest(role=role):
                    req = TurnRequest(".", ".", "Example", role=role, sandbox=sandbox)
                    turn = _request(req)
                    self.assertEqual(turn["model"], models[role])
                    self.assertEqual(turn["effort"], defaults[role].effort)
                    self.assertEqual(_request(replace(req, model="explicit"))["model"], "explicit")

    def test_worker_requires_readonly_policy(self) -> None:
        with self.assertRaises(ValueError):
            _request(TurnRequest(".", ".", "Example", sandbox="cow", role="worker"))

    def test_timeout_salvage_requires_explicit_confirmation(self) -> None:
        request = TurnRequest(".", ".", "Example")
        response = {"status": 124, "reason": "turn_timeout"}
        self.assertFalse(_result(request, response).can_retry_salvage)
        self.assertFalse(_result(request, {**response, "can_retry_salvage": False}).can_retry_salvage)
        self.assertTrue(_result(request, {**response, "can_retry_salvage": True}).can_retry_salvage)

    def test_cancellation_before_startup_skips_preflight(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "absent"
            runner = CodexRunner(config_dir=config, proxy_check=lambda *args: self.fail("Unexpected proxy check"))
            request = TurnRequest(temporary, temporary, "Example", session_id="existing", cancel_check=lambda: True)
            result = runner.run_turn(request)
            self.assertEqual((result.ok, result.exit_code, result.session_id, result.reason),
                             (False, 130, "existing", "turn_cancelled"))
            self.assertFalse(config.exists())

    def test_pool_launch_forwards_denied_paths_and_cancellation_to_transport(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "runtime"
            denied = str(Path(temporary) / "private")
            cancelled = Event()
            transport = create_autospec(PoolTransport, instance=True)
            runner = CodexRunner(
                config_dir=config, proxy_check=Mock(), transport=transport,
                seatbelt_denied_paths=lambda _: (denied,), sandbox_resolver=sandbox_policy,
            )
            request = TurnRequest(temporary, temporary, "Example", cancel_check=cancelled.is_set)

            def launch(config_dir, lock, identity, proxy, deadline, denied_paths, *, cancel_check):
                self.assertEqual(config_dir, config)
                self.assertIn(denied, denied_paths)
                self.assertIn(str(config), denied_paths)
                self.assertIn(str(Path(temporary).resolve() / "auth.json"), denied_paths)
                cancelled.set()
                check_cancelled(cancel_check)

            transport.launch.side_effect = launch
            with patch.dict(os.environ, {"CODEX_BIN": sys.executable, "BBX_PROXY_HOST": "127.0.0.1",
                                         "BBX_PROXY_PORT": "18795", "CODEX_HOME": temporary}):
                result = runner.run_turn(request)
            transport.launch.assert_called_once()
            self.assertEqual((result.exit_code, result.reason), (130, "turn_cancelled"))
            self.assertTrue(runner.drain_pool(0))

    def test_invalid_turn_timeouts_fail_before_preflight(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "absent"
            runner = CodexRunner(config_dir=config, proxy_check=lambda *args: self.fail("Unexpected proxy check"))
            for timeout in (0, -1, float("inf"), float("nan"), True, "10"):
                with self.subTest(timeout=timeout):
                    result = runner.run_turn(TurnRequest(temporary, temporary, "Example", timeout_sec=timeout))
                    self.assertEqual((result.exit_code, result.reason), (64, "invalid_codex_request"))
            self.assertFalse(config.exists())

    def test_private_socket_directory_is_stable_and_verified(self):
        self.assertEqual(new_socket_path(Path("/short")), Path("/short/pool.sock"))
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        config = root / ("c" * 110)
        config.mkdir()
        alias = root / ("a" * 110)
        alias.symlink_to(config)
        digest = sha256(os.fsencode(f"{os.getuid()}{config}")).hexdigest()[:16]
        with patch("boxes.codex_runner.transport.SHORT_SOCKET_ROOT", root):
            path = new_socket_path(config)
            self.assertEqual(path, root / f"bbx-runner-{digest}/pool.sock")
            self.assertEqual(path.parent.lstat().st_mode & 0o7777, 0o700)
            self.assertEqual(new_socket_path(alias), path)
            foreign = Mock(st_mode=path.parent.lstat().st_mode, st_uid=os.getuid() + 1)
            with patch.object(Path, "lstat", return_value=foreign), self.assertRaises(PoolProtocolError):
                new_socket_path(config)
            path.parent.chmod(0o755)
            with self.assertRaises(PoolProtocolError):
                new_socket_path(config)
            path.parent.chmod(0o700)
            remove_socket(config, path)
            self.assertFalse(path.parent.exists())
            path.parent.symlink_to(config)
            with self.assertRaises(PoolProtocolError):
                new_socket_path(config)

    def test_turn_scratch_uses_managed_cache_unless_explicit(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        with patch.dict(os.environ, BBX_CACHE_DIR=str(root)):
            self.assertEqual(CodexRunner().turn_tmp_root, root / "bbx-turn-tmp")
            self.assertEqual(CodexRunner(turn_tmp_root=root).turn_tmp_root, root)

    def test_socket_reader_preserves_partial_lines_and_buffered_frames_across_polls(self) -> None:
        polled_partial = Event()
        polls = 0
        reader_socket, writer_socket = socket.socketpair()
        with reader_socket, writer_socket, selectors.DefaultSelector() as selector:
            reader = LineReader(reader_socket, selector)
            writer_socket.sendall(b'{"first":')

            def check_cancel():
                nonlocal polls
                if reader.buffer:
                    polls += 1
                    if polls == 2:
                        polled_partial.set()
                return False

            with ThreadPoolExecutor(max_workers=1) as executor:
                reply = executor.submit(reader.read, 2, check_cancel)
                self.assertTrue(polled_partial.wait(1))
                writer_socket.sendall(b'1}\n{"second":2}\n')
                self.assertEqual(reply.result(2), {"first": 1})
            self.assertEqual(reader.read(1), {"second": 2})
            with patch("boxes.codex_runner.transport.MESSAGE_LIMIT", 16):
                writer_socket.sendall(b" " * 16)
                with self.assertRaisesRegex(PoolProtocolError, "size limit"):
                    reader.read(1)

    def test_offline_queries_and_nonliteral_proxy_leave_config_absent(self) -> None:
        with TemporaryDirectory() as temporary:
            path = Path(temporary)
            config = path / "absent"
            runner = CodexRunner(config_dir=config)
            self.assertEqual(runner.read_pool_live_status(), PoolLiveSnapshot(running=False))
            self.assertTrue(runner.drain_pool())
            for host in ("localhost", "192.0.2.1", "[::1%lo0]"):
                with self.subTest(host=host), patch.dict(os.environ, {"BBX_PROXY_HOST": host}):
                    result = runner.run_turn(TurnRequest(str(path), str(path), "Example"))
                    self.assertEqual((result.ok, result.phase, result.reason), (False, "preflight", "invalid_proxy_config"))
            self.assertFalse(config.exists())

    def test_child_environment_isolates_host_git_and_proxy_settings(self) -> None:
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {
            "BBX_CONFIG_DIR": f" {temporary} ", "BBX_LOG_DIR": temporary, "GIT_DIR": temporary,
            "BBX_PROXY_HOST": "[::1]", "BBX_PROXY_PORT": "8080", "HTTP_PROXY": "private",
        }):
            home = Path(temporary) / "codex-home"
            self.assertEqual(CodexRunner().config_dir, Path(temporary))
            env = child_environment(home, proxy_preflight(Mock()))
            self.assertFalse({"GIT_DIR", "BBX_CONFIG_DIR", "BBX_LOG_DIR"} & env.keys())
            self.assertEqual(env["CODEX_HOME"], str(home))
            self.assertEqual(env["HTTP_PROXY"], "http://[::1]:8080")
            self.assertEqual(os.environ["GIT_DIR"], temporary)

    def test_proxy_callback_runs_only_after_validation_and_fails_closed(self) -> None:
        checks = []

        def unreachable(host, port, timeout):
            checks.append((host, port, timeout))
            raise ConnectionRefusedError("Proxy connection refused")

        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "absent"
            runner = CodexRunner(config_dir=config, proxy_check=unreachable)
            request = TurnRequest(temporary, temporary, "Example")
            for host, port in (("localhost", "18795"), ("127.0.0.1", "65536")):
                with self.subTest(host=host, port=port), patch.dict(os.environ, {
                    "BBX_PROXY_HOST": host, "BBX_PROXY_PORT": port,
                }):
                    self.assertEqual(runner.run_turn(request).reason, "invalid_proxy_config")
            self.assertEqual(checks, [])
            with patch.dict(os.environ, {"BBX_PROXY_HOST": "[::1]", "BBX_PROXY_PORT": "18795"}):
                result = runner.run_turn(request)
                self.assertEqual((result.ok, result.exit_code, result.phase, result.reason),
                                 (False, 75, "preflight", "proxy_port_unreachable"))
                self.assertIn("Proxy connection refused", result.detail)
                self.assertFalse(runner.probe().proxy_ok)
            self.assertEqual(checks, [("::1", 18795, 1)] * 2)
            self.assertFalse(config.exists())

    def test_codex_binary_or_link_target_inside_config_fails_before_copying_auth(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            config = root / "runtime"
            config.mkdir()
            binary = config / "codex"
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o700)
            link = root / "linked-codex"
            link.symlink_to(binary)
            outward = config / "launcher"
            outward.symlink_to(sys.executable)
            alias = root / "alias"
            alias.symlink_to(config, target_is_directory=True)
            resolver = Mock(side_effect=sandbox_policy)
            runner = CodexRunner(config_dir=config, proxy_check=Mock(), sandbox_resolver=resolver)
            for path in (binary, link, outward, alias / outward.name):
                with self.subTest(path=path), patch.dict(
                    os.environ, CODEX_BIN=str(path), BBX_PROXY_HOST="127.0.0.1", BBX_PROXY_PORT="18795",
                ):
                    with self.assertRaisesRegex(ValueError, "config_dir"):
                        prepare_home(config, {}, (str(config),), codex_bin=str(path))
                    result = runner.run_turn(TurnRequest(temporary, temporary, "Example"))
                    self.assertEqual((result.phase, result.exit_code), ("preflight", 64), result)
                    self.assertIn("config_dir", result.detail)
                    self.assertFalse((config / "codex-home").exists())
            resolver.assert_not_called()

    def test_prepare_home_sets_default_permissions_and_never_blocks_codex_binary_target(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / ".codex"
            pkg_bin = source / "packages/standalone/current/bin/codex"
            pkg_bin.parent.mkdir(parents=True)
            pkg_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            pkg_bin.chmod(0o700)
            local_bin = root / ".local/bin/codex"
            local_bin.parent.mkdir(parents=True)
            local_bin.symlink_to(pkg_bin)
            config = root / "runtime"
            skill = root / ".agents/skills/example/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.touch()
            with patch.dict(os.environ, {"CODEX_HOME": str(source), "HOME": str(root)}):
                policy = sandbox_policy(TurnSandboxRequest(
                    "exec", "readonly", str(root), str(root), codex_home=str(source), config_dir=str(config),
                ))
                home = prepare_home(
                    config,
                    {"HTTP_PROXY": "http://127.0.0.1:18795"},
                    denied_paths=(*policy.denied_roots, str(source), str(local_bin.parent), str(root / ".ssh")),
                    codex_bin=str(local_bin),
                )
            settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(settings["default_permissions"], "bbx_readonly")
            self.assertEqual(settings["skills"]["config"], [{"path": str(skill), "enabled": False}])
            self.assertEqual(settings["features"], dict.fromkeys(
                ("system_proxy_fallback", "plugins", "remote_plugin", "apps", "hooks", "daemon_updates",
                 "unbounded_connection_retries", "in_app_updates", "external_agent_memory_import"), False))
            self.assertFalse(settings["check_for_update_on_startup"])
            self.assertFalse(settings["feedback"]["enabled"])
            self.assertEqual(settings["shell_environment_policy"]["set"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(settings["agents"], {"max_threads": 12, "max_depth": 1})
            self.assertIsNone(inherited_effort(home))
            (source / "config.toml").write_text('model_reasoning_effort = "unsupported"\n', encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": str(source)}):
                self.assertIsNone(inherited_effort(prepare_home(config, {})))
            fs_map = settings["permissions"]["bbx_readonly"]["filesystem"]
            self.assertNotIn(str(source), fs_map)
            self.assertNotIn(str(local_bin.parent), fs_map)
            self.assertEqual(fs_map[str(config)], "none")
            self.assertEqual(fs_map.get(str(root / ".ssh")), "none")
            for name in ("auth.json", ".env", "config.toml", "proxy-switcher-backups"):
                self.assertEqual(fs_map.get(str(source / name)), "none")

    def test_native_digest_tracks_disabled_skill_paths(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, CODEX_HOME=tmp):
            config = Path(tmp) / "runtime"
            for root in (Path(tmp) / ".agents", config / "codex-home"):
                digest = native_config_digest(config, ())
                path = root / "skills/example/SKILL.md"
                path.parent.mkdir(parents=True)
                path.touch()
                self.assertNotEqual(native_config_digest(config, ()), digest)

    def test_agent_limits_rotate_native_config(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"CODEX_HOME": tmp}):
            config = Path(tmp) / "runtime"
            digest = native_config_digest(config, ())
            for field in ("max_threads", "max_depth"):
                policy = get_pool_policy()
                changed = replace(policy, **{field: getattr(policy, field) + 1})
                with patch("boxes.codex_runner.home.get_pool_policy", return_value=changed):
                    self.assertNotEqual(native_config_digest(config, ()), digest)


class PoolAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        limits = replace(get_pool_policy(), max_active_turns=2, max_active_worker_turns=1)
        with patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits):
            self.pool = Pool(self.root, {}, {}, pid=os.getpid())
        self.pool.app.reader = asyncio.get_running_loop().create_future()
        self.addCleanup(self.pool.app.reader.cancel)
        self.pool._ensure_model_catalog = AsyncMock()
        self.started = asyncio.Queue()
        self.release = {}

        async def execute(turn):
            name = turn.request["prompt"]
            self.started.put_nowait(name)
            await self.release[name].wait()
            return turn.result(0)

        self.enterContext(patch.object(Turn, "_run_with_tiers", execute))

    async def submit(self, name, *, worker=True, timeout=5, identity=None):
        cwd = str(self.root)
        role = "worker" if worker else "exec"
        request = TurnRequest(cwd, cwd, name, role=role, timeout_sec=timeout)
        if identity:
            request = replace(request, lease_id=identity.lease_id, generation=identity.generation,
                              budget=BudgetEnvelope(attempt_id=identity.attempt_id))
        policy = sandbox_policy(TurnSandboxRequest(
            role, request.sandbox, cwd, cwd, profile_name="bbx_turn_test",
        ))
        self.release[name] = asyncio.Event()
        reader = asyncio.StreamReader()
        connection = TurnConnection(reader, Mock(drain=AsyncMock()))
        connection.send = AsyncMock()
        listening = asyncio.Event()

        async def receive():
            listening.set()
            return await TurnConnection.receive(connection)

        connection.receive = receive

        async def run():
            turn = {**_request(request), "sandbox_policy": policy.to_dict()}
            if identity:
                turn["request_id"] = identity.request_id
            await self.pool.run_turn({"identity": {}, "turn": turn}, connection)
            connection.send.assert_awaited_once()
            return connection.send.await_args.args[0]

        task = asyncio.create_task(run())
        await asyncio.wait_for(listening.wait(), 1)
        return task, reader

    async def assert_started(self, name):
        self.assertEqual(await asyncio.wait_for(self.started.get(), 1), name)

    def test_live_turn_identifiers_are_role_specific(self):
        cwd = str(self.root)
        ids = {"instance_id": "inst_123", "run_id": "repair", "slice_id": "one"}
        prompt = json.dumps({"branch": "feat/demo", **ids})
        for role, sandbox, branch, slice_id in (
            ("worker", "readonly", None, "one"),
            ("review", "cow", "feat/demo", None),
            ("exec", "readonly", None, None),
        ):
            with self.subTest(role=role):
                request = TurnRequest(cwd, cwd, prompt, role=role, sandbox=sandbox)
                policy = sandbox_policy(TurnSandboxRequest(role, sandbox, cwd, cwd, profile_name="bbx_turn_test"))
                turn = Turn(self.pool.app, {**_request(request), "sandbox_policy": policy.to_dict()}, Mock(), Mock())
                snapshot = turn.snapshot()
                self.assertEqual((snapshot["role"], snapshot["sandbox"], snapshot["is_worker"]),
                                 (role, sandbox, role == "worker"))
                self.assertEqual((snapshot["branch"], snapshot["slice_id"], snapshot["repo_name"]),
                                 (branch, slice_id, self.root.name))
                self.assertNotIn("prompt", snapshot)
                if role == "worker":
                    for public in (False, True):
                        with self.subTest(public=public):
                            view = turn.snapshot(public=public)
                            self.assertEqual({key: view[key] for key in ids}, ids)
                            self.assertNotIn("prompt", view)

    def test_observer_write_error_does_not_disable_control(self):
        self.pool.observer_path.mkdir()
        token = self.pool.token
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.pool._set_observer({"socket_path": str(self.root / "pool.sock")})
        self.assertIn("Cannot write pool observer credentials", errors.getvalue())
        self.assertEqual(self.pool.token, token)
        self.assertFalse(self.pool.stopping)

    async def test_stderr_rolls_with_both_edges_and_private_mode(self):
        path = self.root / "app-server.stderr.log"
        stream = asyncio.StreamReader()
        stream.feed_data(b"head" + b"x" * (2 * LOG_LIMIT) + b"tail")
        stream.feed_eof()
        await drain_stderr(stream, path)
        self.assertLessEqual(path.stat().st_size, LOG_LIMIT)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(path.read_bytes().startswith(b"head"))
        self.assertTrue(path.read_bytes().endswith(b"tail"))

    async def test_internal_reaping_admits_waiters_only_to_replacement(self):
        old = self.pool.pool_instance_id
        self.pool.phase = "DRAINING"
        queued, _ = await self.submit("queued")
        self.assertTrue(self.started.empty())
        self.assertTrue(self.pool._waiting)
        opening, release = asyncio.Event(), asyncio.Event()

        async def start():
            opening.set()
            await release.wait()
            self.pool.app.reader = asyncio.get_running_loop().create_future()
            self.addCleanup(self.pool.app.reader.cancel)

        self.pool._start_app = start
        rotate = asyncio.create_task(self.pool.supervise())
        await asyncio.wait_for(opening.wait(), 1)
        self.assertEqual(self.pool.phase, "REAPING")
        later, _ = await self.submit("later", worker=False)
        self.assertFalse(queued.done() or later.done())
        release.set()
        await rotate
        # The replacement fills its reserved non-worker slot first.
        for name, task in (("later", later), ("queued", queued)):
            await self.assert_started(name)
            self.release[name].set()
            result = await asyncio.wait_for(task, 1)
            self.assertNotEqual(result["pool_instance_id"], old)
            self.assertEqual(result["pool_instance_id"], self.pool.pool_instance_id)

    async def test_write_failure_retains_stop_without_resigning_across_generations(self):
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        task, _ = await self.submit("active", identity=identity)
        await self.assert_started("active")
        turn, = self.pool.turns
        turn.sid, turn.turn_id = "thread", "turn"
        turn.route.finished(turn.sid, turn.turn_id)
        old = self.pool.pool_instance_id
        with (patch("boxes.codex_runner._supervisor.record_stop", side_effect=OSError("write failed")),
              self.assertLogs(level="ERROR")):
            self.release["active"].set()
            await task
        self.assertEqual(self.pool.phase, "DRAINING")
        self.assertTrue(turn.final_settled.is_set())
        control = dict(action="confirm_stopped", pool_instance_id=old, lease_id="lease", generation=1,
                       thread_id="thread", turn_id="turn")
        self.assertTrue((await self.pool._turn_control(control)).confirmed)
        child = dict(request_id="req", attempt_id="attempt:ctx1", lease_id="lease", generation=1)
        abort = dict(child, action="interrupt", pool_instance_id=old, allow_unstarted_fence=True)
        self.assertFalse((await self.pool._turn_control(abort)).confirmed)
        connection = Mock(send=AsyncMock())
        request = dict(lease_id="lease", generation=1, request_id="req", budget={"attempt_id": child["attempt_id"]})
        await self.pool.run_turn(dict(identity={}, turn=request), connection)
        self.assertEqual(connection.send.await_args.args[0]["reason"], "lease_busy")
        self.pool.pool_instance_id = "replacement"
        self.pool._forget_persisted_stops()
        self.assertFalse((await self.pool._turn_control(dict(control, pool_instance_id="replacement"))).confirmed)
        self.assertEqual((await self.pool._turn_control(control)).pool_instance_id, old)

    async def test_replacement_failure_withdraws_pending_lease(self):
        self.pool.phase = "DRAINING"
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        queued, _ = await self.submit("queued", identity=identity)
        self.pool._start_app = AsyncMock(side_effect=OSError("cannot start"))
        with self.assertRaises(OSError):
            await self.pool.supervise()
        result = await asyncio.wait_for(queued, 1)
        self.assertEqual(result["reason"], "app_server_error")
        proof = CodexRunner(config_dir=self.root).recorded_stop("req", "attempt", "lease", 1, None, None, None)
        self.assertTrue(proof.proves_unstarted(identity))

    async def test_online_fence_precedes_late_dispatch_and_prepared_is_optional(self):
        for attempt in ("late", "opening"):
            identity = AttemptIdentity("req", attempt, "lease", 1)
            control = dict(action="interrupt", pool_instance_id=None, request_id="req", attempt_id=attempt,
                           lease_id="lease", generation=1)
            if attempt == "opening":
                task, _ = await self.submit("opening", identity=identity)
                await self.assert_started("opening")
                self.assertFalse((await self.pool._turn_control(dict(control, attempt_id="wrong"))).confirmed)
            else:
                self.assertFalse((await self.pool._turn_control(control)).confirmed)
                control["allow_unstarted_fence"] = True
            proof = await self.pool._turn_control(control)
            self.assertTrue(proof.proves_unstarted(identity), proof)
            if attempt == "opening":
                self.assertEqual((await task)["status"], 130)
            else:
                connection = Mock(send=AsyncMock())
                turn = dict(lease_id="lease", generation=1, request_id="req", budget={"attempt_id": "late"})
                await self.pool.run_turn(dict(identity={}, turn=turn), connection)
                self.assertEqual(connection.send.await_args.args[0]["reason"], "lease_busy")

    async def test_rss_pressure_preserves_progress_and_resumes_on_poll(self):
        self.pool._limits = replace(self.pool._limits, max_active_turns=3, max_active_worker_turns=2,
                                    soft_max_rss_mb=1)
        high = 1024**2 + 1
        with patch.object(self.pool, "_app_rss_bytes", return_value=high) as rss:
            self.assertFalse(self.pool.status()["rss_backpressure"])
            first, _ = await self.submit("first")
            await self.assert_started("first")
            second, _ = await self.submit("second")
            other, _ = await self.submit("other", worker=False)
            await self.assert_started("other")
            status = self.pool.status(public=True)
            self.assertEqual(status["app_rss_bytes"], high)
            self.assertTrue(status["rss_backpressure"])
            self.assertEqual((status["active_worker_turns"], status["queued_worker_turns"]), (1, 1))
            self.assertFalse(second.done())
            rss.return_value = 1024**2 - 1
            await self.pool.supervise()
            await self.assert_started("second")
            self.assertFalse(self.pool.status()["rss_backpressure"])
            for name in ("first", "second", "other"):
                self.release[name].set()
            await asyncio.gather(first, second, other)

    async def test_sustained_rss_pressure_grants_one_worker_after_last_release(self):
        self.pool._limits = replace(self.pool._limits, max_active_worker_turns=2)
        high = self.pool._limits.soft_max_rss_mb * 1024**2 + 1
        with patch.object(self.pool, "_app_rss_bytes", return_value=high):
            first, _ = await self.submit("first")
            await self.assert_started("first")
            second, _ = await self.submit("second")
            third, _ = await self.submit("third")
            self.assertEqual(self.pool.status()["queued_worker_turns"], 2)
            self.release["first"].set()
            await self.assert_started("second")
            self.assertEqual(self.pool.status()["queued_worker_turns"], 1)
            self.release["second"].set()
            await self.assert_started("third")
            self.release["third"].set()
            await asyncio.gather(first, second, third)

    def test_pool_rss_counts_distinct_processes_and_reports_missing_samples(self):
        with patch("boxes.codex_runner._admission._rss_bytes", return_value=123) as sample:
            self.pool.app.process = Mock(pid=os.getpid())
            self.assertEqual(self.pool.status()["app_rss_bytes"], 123)
            sample.assert_called_once_with(os.getpid())
            self.pool.app.process.pid += 1
            self.assertEqual(self.pool.status()["app_rss_bytes"], 246)
            sample.return_value = None
            status = self.pool.status()
            self.assertIsNone(status["app_rss_bytes"])
            self.assertFalse(status["rss_backpressure"])

    async def test_worker_limit_allows_non_workers_and_total_limit_preserves_fifo(self):
        first, _ = await self.submit("first")
        await self.assert_started("first")
        second, _ = await self.submit("second")
        third, _ = await self.submit("third")
        read, _ = await self.submit("read", worker=False)
        await self.assert_started("read")
        extra, _ = await self.submit("extra", worker=False)
        status = self.pool.status()
        self.assertEqual((status["max_active_turns"], status["max_active_worker_turns"]), (2, 1))
        self.assertEqual((status["active_worker_turns"], status["active_read_turns"]), (1, 1))
        self.assertEqual((status["queued_worker_turns"], status["queued_read_turns"]), (2, 1))
        self.assertGreaterEqual(status["oldest_worker_queue_ms"], status["oldest_non_worker_queue_ms"])
        self.assertGreater(status["oldest_non_worker_queue_ms"], 0)
        self.release["first"].set()
        await self.assert_started("second")
        self.release["read"].set()
        await self.assert_started("extra")
        self.release["second"].set()
        await self.assert_started("third")
        self.release["third"].set()
        self.release["extra"].set()
        await asyncio.gather(first, second, third, read, extra)
        status = self.pool.status()
        self.assertEqual((status["active_worker_turns"], status["active_read_turns"],
                          status["queued_worker_turns"], status["queued_read_turns"]), (0, 0, 0, 0))
        self.assertEqual((status["oldest_worker_queue_ms"], status["oldest_non_worker_queue_ms"]), (0, 0))

    async def test_worker_slot_held_until_detach_finishes(self):
        detaching = asyncio.Event()
        finish = asyncio.Event()
        detach = self.pool._detach_turn

        async def hold_detach(turn):
            detaching.set()
            await finish.wait()
            return await detach(turn)

        with patch.object(self.pool, "_detach_turn", hold_detach):
            active, _ = await self.submit("active")
            await self.assert_started("active")
            self.release["active"].set()
            await asyncio.wait_for(detaching.wait(), 1)
            queued, _ = await self.submit("queued")
            read, _ = await self.submit("read", worker=False)
            await self.assert_started("read")
            finish.set()
            await self.assert_started("queued")
            self.release["queued"].set()
            self.release["read"].set()
            await asyncio.gather(active, queued, read)

    async def test_cancel_and_disconnect_leave_no_start_or_temporary_directory(self):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        for name in ("cancel", "disconnect"):
            task, reader = await self.submit(name)
            self.assertFalse((self.root / name).exists())
            if name == "cancel":
                reader.feed_data(encode({"action": "cancel"}))
            else:
                reader.feed_eof()
            result = await asyncio.wait_for(task, 1)
            self.assertEqual((result["status"], result["reason"]), (130, "turn_cancelled"))
            self.assertFalse(result["start_unknown"])
            self.assertEqual(result["started_attempt_ids"], [])
            self.assertTrue(self.started.empty())
        self.release["active"].set()
        await active

    async def test_interrupt_can_revoke_a_grant_before_execution_only_for_the_exact_attempt(self):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        identity = AttemptIdentity("request", "attempt", "lease", 1)
        queued, _ = await self.submit("queued", identity=identity)
        control = dict(action="interrupt", pool_instance_id=self.pool.pool_instance_id, lease_id="lease",
                       generation=1, request_id="request", attempt_id="attempt")
        for key, wrong in (("action", "confirm_stopped"), ("pool_instance_id", "old"), ("lease_id", "other"),
                           ("generation", 2), ("generation", True), ("request_id", "wrong"),
                           ("attempt_id", "wrong"), ("thread_id", "thread"), ("turn_id", "turn")):
            self.assertFalse((await self.pool._turn_control({**control, key: wrong})).confirmed, key)
        # Make the grant ready and interrupt in the same event-loop tick.
        self.pool._limits = replace(self.pool._limits, max_active_worker_turns=2)
        self.pool._admit_waiters()
        self.assertEqual(len(self.pool._slots), 2)
        proof = await self.pool._turn_control(control)
        self.assertTrue(proof.proves_unstarted(identity))
        self.assertEqual(len(self.pool._slots), 1)
        result = await asyncio.wait_for(queued, 1)
        self.assertEqual((result["status"], result["reason"]), (130, "turn_cancelled"))
        self.assertFalse(result["start_unknown"] or result["started_attempt_ids"])
        self.assertFalse((self.root / "queued").exists())
        self.assertTrue(self.started.empty())
        self.release["active"].set()
        await active

    async def check_queue_shutdown(self, close_stream):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        queued, _ = await self.submit("queued")
        if close_stream:
            self.pool.app.reader.set_result(None)
        else:
            self.pool.stop()
        result = await asyncio.wait_for(queued, 1)
        self.assertEqual(result["reason"], "app_server_error" if close_stream else "pool_draining")
        self.assertFalse(result["start_unknown"])
        self.assertEqual(result["started_attempt_ids"], [])
        self.assertTrue(self.started.empty())
        self.release["active"].set()
        await active

    async def test_queue_wakes_on_drain(self):
        await self.check_queue_shutdown(False)

    async def test_queue_wakes_on_stream_close(self):
        await self.check_queue_shutdown(True)

    async def test_queue_time_excluded_from_execution_deadline(self):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        queued, _ = await self.submit("queued", timeout=0.05)
        await asyncio.sleep(0.1)
        self.assertFalse(queued.done())
        self.release["queued"].set()
        self.release["active"].set()
        await self.assert_started("queued")
        result = await queued
        self.assertEqual(result["status"], 0)
        self.assertGreaterEqual(result["metrics"]["queue_wait_ms"], 90)
        self.assertIsNone(result["metrics"]["ttft_ms"])
        self.assertIsNone(result["metrics"]["decode_ms"])
        self.assertIsNone(result["metrics"]["decode_tok_per_sec"])
        await active


class RunnerRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_reply_must_match_pending_type(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        connection = TurnConnection(reader, writer)
        await connection.confirm_start("a", None)
        self.assertEqual(json.loads(writer.write.call_args.args[0])["frame_type"], "started_attempt")
        task = asyncio.create_task(connection.reserve_attempt("a"))
        try:
            await asyncio.sleep(0)
            request = json.loads(writer.write.call_args.args[0])
            self.assertEqual(request["frame_type"], "reserve_attempt")
            reader.feed_data(encode({"frame_type": "approval", "approval_id": request["approval_id"],
                                     "result": {"attempt_id": "b"}}))
            reader.feed_eof()
            self.assertFalse(await connection.receive())
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def test_app_server_rejects_retired_and_unknown_approval_methods(self) -> None:
        app = AppServer()
        with patch.object(app, "send") as send:
            methods = ("execCommandApproval", "applyPatchApproval", "item/unknown/requestApproval")
            for request_id, method in enumerate(methods, 1):
                with self.subTest(method=method):
                    app.dispatch({"id": request_id, "method": method, "params": {"command": "pwd"}})
                    send.assert_called_with({
                        "id": request_id, "error": {"code": -32601, "message": "Unsupported app-server request"},
                    })

    def test_thread_parent_and_collab_receivers_route_children(self) -> None:
        app = AppServer()
        route = app.routes["parent"] = TurnRoute()
        other = app.routes["other"] = TurnRoute()
        cases = (
            ("thread/started", {"thread": {
                "id": "camel", "parentThreadId": "parent",
                "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "other"}}},
            }}, "camel"),
            ("thread/started", {"thread": {"id": "snake", "parent_thread_id": "parent"}}, "snake"),
            ("item/completed", {"threadId": "parent", "item": {
                "type": "collabAgentToolCall", "tool": "sendInput",
                "receiverThreadIds": ["receiver", "parent", "other", "", None],
            }}, "receiver"),
        )
        for method, params, child in cases:
            with self.subTest(child=child):
                app.dispatch({"method": method, "params": params})
                self.assertIs(app.routes.get(child), route)
        self.assertEqual(route.children, {"camel", "snake", "receiver"})
        self.assertIs(app.routes["other"], other)
        self.assertEqual(other.children, set())

    async def test_subagent_activity_replay_detaches_before_retryable_timeout_receipt(self) -> None:
        cwd = str(Path(__file__).resolve().parent)
        request = TurnRequest(
            cwd, cwd, "Replay", session_id="parent", multi_agent=True, timeout_sec=0.25,
            output_schema=WORKER_RECEIPT_SCHEMA,
        )
        identity = {}
        pool = Pool(Path(cwd), identity, {})
        app = pool.app
        app.reader = asyncio.get_running_loop().create_future()
        self.addCleanup(app.reader.cancel)
        interrupted = set()
        unsubscribed = set()
        approval_params = {"threadId": "child", "turnId": "child-turn", "command": "pwd"}

        def notice(method, **params):
            app.dispatch({"method": method, "params": params})

        def send_rpc(message):
            method, params, request_id = message.get("method"), message.get("params", {}), message["id"]
            result = {}
            if method == "model/list":
                result = {"data": []}
            elif method == "thread/resume":
                result = thread_response(params, "parent")
            elif method == "turn/start":
                result = {"turn": {"id": "parent-turn"}}
                notice("turn/started", threadId="parent", turn=result["turn"])
                notice("item/started", threadId="parent", turnId="parent-turn",
                       item={"id": "activity", "type": "subAgentActivity", "agentThreadId": "child"})
                notice("turn/started", threadId="child", turn={"id": "child-turn"})
                app.dispatch({"id": "child-approval", "method": APPROVALS[0], "params": approval_params})
            elif request_id == "child-approval":
                notice("item/started", threadId="child", turnId="child-turn",
                       item={"id": "command", "type": "commandExecution", "command": "pwd"})
                return
            elif method == "turn/interrupt":
                interrupted.add((params["threadId"], params["turnId"]))
                notice("turn/completed", threadId=params["threadId"], turn={"id": params["turnId"], "status": "interrupted"})
            elif method == "thread/turns/list":
                result = {"data": []}
            elif method == "thread/unsubscribe":
                unsubscribed.add(params["threadId"])
            app.dispatch({"id": request_id, "result": result})

        async def receive_receipt(response):
            self.assertEqual(interrupted, {("parent", "parent-turn"), ("child", "child-turn")})
            self.assertEqual(unsubscribed, {"parent", "child"})
            self.assertFalse(app.routes)
            self.assertFalse(pool.turns)
            result = _result(request, response)
            self.assertEqual((result.ok, result.exit_code, result.reason), (False, 124, "turn_timeout"))
            self.assertTrue(result.can_retry_salvage)
            self.assertEqual(result.metrics["subagent_spawns"], 1)
            self.assertEqual(result.metrics["approval_green"], 1)
            self.assertEqual(result.metrics["last_tool_kind"], "commandExecution")

        connection = Mock(
            approve=AsyncMock(return_value=({"decision": "accept"}, True, "")),
            receive=AsyncMock(side_effect=asyncio.Event().wait),
            send=AsyncMock(side_effect=receive_receipt),
        )
        with patch.object(app, "send", side_effect=send_rpc), patch.object(app, "drain", new_callable=AsyncMock):
            policy = sandbox_policy(TurnSandboxRequest("exec", "readonly", cwd, cwd, profile_name="bbx_turn_replay"))
            await pool.run_turn({"identity": identity, "turn": {**_request(request), "sandbox_policy": policy.to_dict()}},
                                connection)
        connection.approve.assert_awaited_once_with(APPROVALS[0], approval_params)
        connection.send.assert_awaited_once()


class RunnerPoolTests(LiveRunnerTestBase):
    unix_transport = True

    def test_launcher_forwards_observer_write_error_from_daemon(self):
        if not isinstance(self.runner.transport, UnixPoolTransport):
            self.skipTest("Requires Unix socket access for a separate pool daemon")
        self.config.mkdir(mode=0o700)
        (self.config / "pool-observer.json").mkdir()
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            result = self.runner.run_turn(self.request)
        self.assertTrue(result.ok, result)
        self.assertIn("Cannot write pool observer credentials", errors.getvalue())
        self.assertTrue(self.runner.drain_pool(5))

    def test_interrupt_and_confirm_are_bound_to_the_live_pool_and_lease(self) -> None:
        request = replace(self.request, prompt="Interruptible turn", lease_id="job", generation=1, timeout_sec=8)
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(self.runner.run_turn, request)
            binding = self.wait_binding("job")
            self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)
            self.assertEqual(self.runner.run_turn(request).reason, "lease_busy")
            for field, value in (("pool_instance_id", "old"), ("thread_id", "other"), ("turn_id", "other"),
                                 ("lease_id", "other"), ("generation", 2), ("generation", True)):
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.runner.interrupt_turn(**{**binding, field: value}).confirmed)
            self.assertFalse(self.log("turn/interrupt"))
            self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
            result = task.result(2)
        self.assertEqual(result.reason, "turn_interrupted")
        self.assertEqual((result.pool_instance_id, result.session_id, result.turn_id),
                         (binding["pool_instance_id"], binding["thread_id"], binding["turn_id"]))
        self.assertFalse(result.pool_exited)
        self.assertTrue(self.runner.confirm_turn_stopped(**binding).confirmed)
        self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
        self.assertEqual(len(self.log("turn/interrupt")), 1)
        self.assertTrue(self.runner.drain_pool(5))
        self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)
        self.assertFalse(self.runner.read_pool_live_status().running)
        fresh = self.runner.run_turn(replace(request, prompt="First turn"))
        self.assertTrue(fresh.ok, fresh)
        self.assertNotEqual(fresh.pool_instance_id, result.pool_instance_id)
        self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)
        confirmed = self.runner.confirm_turn_stopped(pool_instance_id=fresh.pool_instance_id, lease_id="job", generation=1)
        self.assertTrue(confirmed.confirmed)
        self.assertEqual((confirmed.thread_id, confirmed.turn_id), (fresh.session_id, fresh.turn_id))

    def test_pool_reuses_app_server_and_bridges_each_callers_approvals(self) -> None:
        probe = self.runner.probe()
        self.assertTrue(probe.ok, probe)
        self.assertFalse(probe.pool.running)
        self.assertFalse(self.config.exists())
        seen = []

        def policy(req):
            seen.append(req)
            return RpcApprovalDecision(not req.readonly or req.method == APPROVALS[0])

        denied = str(self.path / "private")

        def resolve(req):
            frozen = sandbox_policy(req)
            return replace(frozen, denied_roots=(*frozen.denied_roots, denied),
                           filesystem={**frozen.filesystem, denied: "none"})

        runner = self.make_runner(policy)
        runner.sandbox_resolver = self.runner.sandbox_resolver = resolve
        runner.seatbelt_denied_paths = self.runner.seatbelt_denied_paths = lambda _: frozenset({denied})
        readonly = runner.run_turn(replace(self.request, prompt="Bridge approvals"))
        self.assertTrue(readonly.ok, readonly)
        settings = tomllib.loads((self.config / "codex-home/config.toml").read_text(encoding="utf-8"))
        self.assertEqual(settings["permissions"]["bbx_readonly"]["filesystem"][denied], "none")
        self.assertEqual(readonly.raw_text, "Bridge approvals")
        execution = resolve_role_turn_policy("exec")
        preferred = execution.service_tier_preference[0]
        self.assertEqual(readonly.metrics["effort"], execution.effort or self.native_effort)
        self.assertEqual(readonly.metrics["sandbox"], "readonly")
        self.assertTrue(readonly.metrics.get("model"))
        self.assertEqual((readonly.metrics["step_count"], readonly.metrics["last_tool_kind"]), (0, "none"))
        live = runner.read_pool_live_status()
        self.assertTrue(live.running)
        self.assertEqual(live.snapshot_root, "test-snapshot")
        self.assertEqual(live.active_turns, 0)
        self.assertEqual(live.cache_hit_rate, 0.75)
        self.assertGreater(live.recent_tok_per_sec, 0)

        custom = replace(self.request, sandbox="cow", prompt="Custom turn", model="example-model",
                         effort=execution.allowed_efforts[-1],
                         instructions="Follow the custom instructions.", output_schema=CUSTOM_SCHEMA)
        written = runner.run_turn(custom)
        self.assertTrue(written.ok, written)
        self.assertEqual((written.worker_state, written.summary, written.assumptions),
                         ("completed", "Custom turn", ("from Codex",)))
        self.assertEqual(written.metrics["output_tokens"], 20)
        self.assertGreaterEqual(written.metrics["queue_wait_ms"], 0)
        self.assertGreaterEqual(written.metrics["ttft_ms"], 0)
        self.assertGreater(written.metrics["decode_ms"], 0)
        self.assertGreater(written.metrics["decode_tok_per_sec"], 0)
        self.assertEqual(written.metrics["effort"], custom.effort)
        self.assertEqual(written.metrics["sandbox"], "cow")
        self.assertEqual(written.metrics["model"], "example-model")
        resumed = self.runner.run_turn(replace(custom, session_id=written.session_id, prompt="Resumed"))
        self.assertTrue(resumed.ok, resumed)
        self.assertEqual(resumed.session_id, written.session_id)
        self.assertEqual(runner.read_pool_live_status().pid, live.pid)
        for req, method in zip(seen, APPROVALS * 2, strict=True):
            self.assertEqual((req.method, req.cwd, req.repo, req.config_dir),
                             (method, str(self.cwd), str(self.repo), str(self.config)))
        self.assertEqual([req.readonly for req in seen], [True] * len(APPROVALS) + [False] * len(APPROVALS))
        self.assertEqual([req.params["command"] for req in seen], ["pwd"] * len(seen))
        started = self.log("thread/start")
        for entry, approval in zip(started, (seen[0], seen[3]), strict=True):
            self.assertNotIn("permissions", entry)
            self.assertNotIn("sandbox", entry)
            self.assertEqual(entry["approvalsReviewer"], "user")
            config = entry["config"]
            frozen = approval.sandbox_policy
            self.assertEqual(config["default_permissions"], frozen.profile_name)
            self.assertEqual(config["permissions"], {
                frozen.profile_name: {"filesystem": dict(frozen.filesystem), "network": {"enabled": False}},
            })
            self.assertEqual(config["shell_environment_policy"], {"inherit": "core", "set": dict(frozen.env_set)})
        self.assertEqual([entry["approvalPolicy"] for entry in started], ["on-request", "on-request"])
        self.assertEqual(started[0]["developerInstructions"], DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS)
        self.assertEqual(started[0].get("model"), execution.model)
        self.assertEqual(started[0]["serviceTier"], preferred)
        self.assertEqual(started[1]["developerInstructions"], custom.instructions)
        self.assertEqual(started[1]["model"], custom.model)
        self.assertEqual(started[1]["serviceTier"], preferred)
        self.assertEqual(started[1]["config"]["model_reasoning_effort"], custom.effort)
        self.assertEqual(self.log("thread/resume")[0]["threadId"], written.session_id)
        turns_started = self.log("turn/start")
        self.assertEqual(turns_started[0].get("effort"), execution.effort)
        self.assertEqual(turns_started[0]["serviceTier"], preferred)
        self.assertEqual(turns_started[1]["effort"], custom.effort)
        self.assertEqual(turns_started[1]["serviceTier"], preferred)
        self.assertEqual(turns_started[1]["outputSchema"], CUSTOM_SCHEMA)
        self.assertEqual((readonly.metrics["requested_tier"], readonly.metrics["resolved_tier"]), (preferred, preferred))
        readonly_replies = [
            {"decision": "accept"}, {"decision": "decline"}, {"permissions": {}, "scope": "turn"},
        ]
        allowed = [{"decision": "accept"}] * 2 + [
            {"permissions": {"network": {"enabled": True}}, "scope": "turn"},
        ]
        self.assertEqual(
            [event["result"] for event in self.log("approval")], readonly_replies + allowed + [{"decision": "decline"}] * 2,
        )

        start, = self.log("start")
        self.assertIn("app-server", start["argv"])
        self.assertNotIn("--disable", start["argv"])
        home = self.config / "codex-home"
        self.assertEqual((start["home"], start["cwd"]), (str(home), str(home)))
        if self.auth_readable:
            self.assertEqual((home / "auth.json").read_text(), '{"fake": true}')
        settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(settings["default_permissions"], "bbx_readonly")
        self.assertEqual(settings["cli_auth_credentials_store"], "file")
        self.assertEqual(settings["agents"], {"max_threads": 12, "max_depth": 1})
        self.assertIn("bbx_readonly", settings["permissions"])
        self.assertNotIn("bbx_workspace", settings["permissions"])
        ro_fs = settings["permissions"]["bbx_readonly"]["filesystem"]
        self.assertNotIn(str(self.source_home), ro_fs)
        self.assertEqual(ro_fs.get(str(self.source_home / "auth.json")), "none")
        self.assertEqual(ro_fs.get(str(self.source_home / "config.toml")), "none")
        if self.auth_readable:
            self.assertEqual(settings["model"], "native-default-model")
            self.assertEqual(settings["service_tier"], "fast")
            self.assertEqual(settings["model_providers"]["custom"]["name"], "Custom")
        self.assertNotIn("notify", settings)
        self.assertNotIn("mcp_servers", settings)
        self.assertEqual(dict(line.split("=", 1) for line in (home / ".env").read_text().splitlines()), start["proxy"])
        self.assertEqual(start["proxy"]["HTTP_PROXY"], f"http://127.0.0.1:{self.proxy_port}")
        self.assertEqual(len(start["proxy"]), 8)
        self.assertTrue(runner.drain_pool())
        self.assertFalse(runner.read_pool_live_status().running)
        with self.assertRaises(ProcessLookupError):
            os.kill(start["pid"], 0)

    def test_live_status_is_read_only_and_drain_waits_for_active_turn(self) -> None:
        ready, release = Event(), Event()

        def policy(req):
            ready.set()
            release.wait(5)
            return RpcApprovalDecision(False)

        config = self.config / ("long-path-" * 12)
        runner = self.make_runner(policy, config)
        self.addCleanup(lambda: self.assertTrue(runner.drain_pool(5)))

        def fingerprint():
            return {
                entry.relative_to(self.path): (entry.stat().st_mtime_ns, entry.read_bytes() if entry.is_file() else None)
                for entry in (self.path, *self.path.rglob("*"))
                if self.auth_readable or entry.name != "auth.json"
            }

        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(runner.run_turn, self.request)
            try:
                self.assertTrue(ready.wait(5), task.result() if task.done() else "Turn has not asked for approval")
                before = fingerprint()
                state = read_state(config)
                with runner.transport.connect(config, state, 2) as client:
                    client.settimeout(2)
                    client.sendall(encode({"action": "stop", "token": "invalid-token"}))
                    self.assertEqual(client.recv(1), b"")
                observer_path = config / "pool-observer.json"
                self.assertEqual(observer_path.stat().st_mode & 0o777, 0o600)
                observer = decode(observer_path.read_bytes())
                self.assertNotEqual(observer["token"], state["token"])
                self.assertEqual({**observer, "token": state["token"]}, state)
                for action in ("stop", "run", "interrupt", "confirm_stopped", "unknown", "Status", "status"):
                    with self.subTest(action=action), runner.transport.connect(config, observer, 2) as client:
                        client.settimeout(2)
                        client.sendall(encode({"action": action, "token": observer["token"]}))
                        with client.makefile("rb") as stream:
                            reply = stream.readline()
                        if action != "status":
                            self.assertEqual(reply, b"")
                            continue
                        public = decode(reply)
                        self.assertEqual(public["active_turns"], 1)
                        self.assertIn("queued_read_turns", public)
                        self.assertFalse({"pool_instance_id", "pid", "codex", "snapshot_root", "config_digest",
                                          "proxy_digest"}.intersection(public))
                        self.assertNotIn("pool_instance_id", public["live_turns"][0])
                live = self.make_runner(config=config).read_pool_live_status()
                self.assertEqual((live.running, live.active_turns, len(live.live_turns)), (True, 1, 1))
                self.assertFalse(live.stopping)
                self.assertGreater(live.live_turns[0]["tok_per_sec"], 0)
                self.assertEqual(live.live_turns[0]["cache_hit_rate"], 0.75)
                self.assertGreater(live.recent_tok_per_sec, 0)
                self.assertEqual(live.cache_hit_rate, 0.75)
                self.assertEqual(fingerprint(), before)
                self.assertFalse(runner.drain_pool(0.15))
                self.assertTrue(runner.read_pool_live_status().stopping)
            finally:
                release.set()
            result = task.result(timeout=5)
            self.assertTrue(result.ok, result)
        self.assertTrue(runner.drain_pool(5))
        self.assertEqual(runner.read_pool_live_status(), PoolLiveSnapshot(running=False))


class RunnerRotationTests(LiveRunnerTestBase):
    def test_pool_rotates_on_approval_policy_or_guard_denials_change(self) -> None:
        first = self.runner.run_turn(self.request)
        self.assertTrue(first.ok, first)
        (self.config / "approval_policy.json").write_text('{"deny_roots": []}', encoding="utf-8")
        second = self.runner.run_turn(self.request)
        self.assertTrue(second.ok, second)
        self.assertNotEqual(first.pool_instance_id, second.pool_instance_id)
        denied = str(self.path / "protected")

        def resolve(req):
            policy = sandbox_policy(req)
            return replace(policy, denied_roots=(*policy.denied_roots, denied),
                           filesystem={**policy.filesystem, denied: "none"})

        self.runner.sandbox_resolver = resolve
        self.runner.seatbelt_denied_paths = lambda _: frozenset({denied})
        third = self.runner.run_turn(replace(self.request, session_id=second.session_id))
        self.assertTrue(third.ok, third)
        self.assertNotEqual(second.pool_instance_id, third.pool_instance_id)
        settings = tomllib.loads((self.config / "codex-home/config.toml").read_text())
        self.assertEqual(settings["permissions"]["bbx_readonly"]["filesystem"][denied], "none")
        config = self.log("thread/resume")[0]["config"]
        self.assertEqual(config["permissions"][config["default_permissions"]]["filesystem"][denied], "none")

    def test_restarts_when_proxy_changes_and_rejects_invalid_structured_output(self) -> None:
        result = self.runner.run_turn(replace(self.request, output_schema=CUSTOM_SCHEMA, prompt="invalid JSON"))
        self.assertEqual((result.ok, result.reason), (False, "receipt_invalid"), result)
        previous = self.runner.read_pool_live_status().pid
        with self.new_proxy_port() as port:
            with patch.dict(os.environ, {"BBX_PROXY_PORT": str(port)}):
                result = self.runner.run_turn(self.request)
        self.assertTrue(result.ok, result)
        self.assertNotEqual(self.runner.read_pool_live_status().pid, previous)
        self.assertEqual([event["proxy"]["HTTP_PROXY"] for event in self.log("start")],
                         [f"http://127.0.0.1:{self.proxy_port}", f"http://127.0.0.1:{port}"])

    def test_pool_rotates_when_native_config_digest_changes(self) -> None:
        first = self.runner.run_turn(replace(self.request, prompt="Before config change"))
        self.assertTrue(first.ok, first)
        first_start_count = len(self.log("start"))
        codex_cfg = Path(os.environ["CODEX_HOME"]) / "config.toml"
        original = codex_cfg.read_text(encoding="utf-8")
        codex_cfg.write_text(original.replace('model = "native-default-model"', 'model = "rotated-model"'), encoding="utf-8")
        second = self.runner.run_turn(replace(self.request, prompt="After config change"))
        self.assertTrue(second.ok, second)
        self.assertEqual(second.metrics.get("model"), resolve_role_turn_policy("exec").model or "rotated-model")
        self.assertEqual(len(self.log("start")), first_start_count + 1)

    def test_worker_effort_default_and_cap(self) -> None:
        worker = resolve_role_turn_policy("worker")
        native = next(level for level in VALID_REASONING_EFFORTS if level != worker.effort)

        codex_cfg = Path(os.environ["CODEX_HOME"]) / "config.toml"
        codex_cfg.write_text(
            codex_cfg.read_text(encoding="utf-8").replace(
                f'model_reasoning_effort = "{self.native_effort}"', f'model_reasoning_effort = "{native}"'
            ),
            encoding="utf-8",
        )
        worker_req = replace(self.request, role="worker", prompt="Default worker effort")
        result = self.runner.run_turn(worker_req)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.metrics["effort"], worker.effort)
        self.assertEqual(self.log("thread/start")[-1]["config"]["model_reasoning_effort"], worker.effort)
        self.assertEqual(self.log("turn/start")[-1]["effort"], worker.effort)
        self.assertEqual(self.log("thread/start")[-1].get("model"), worker.model)
        for bad in set(VALID_REASONING_EFFORTS) - set(worker.allowed_efforts):
            with self.subTest(bad=bad):
                rejected = self.runner.run_turn(replace(worker_req, effort=bad))
                self.assertEqual((rejected.ok, rejected.exit_code, rejected.phase, rejected.reason),
                                 (False, 64, "preflight", "invalid_codex_request"))


if __name__ == "__main__":
    unittest.main()
