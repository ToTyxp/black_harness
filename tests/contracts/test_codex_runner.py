"""Offline runner preflight, local Unix transport, and pool control contracts."""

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
from unittest.mock import Mock, call, create_autospec, patch

from boxes.codex_runner import CodexRunner, PoolTransport
from boxes.codex_runner._app_hold import publish, reap
from boxes.codex_runner._diagnostics import DAEMON_LOG, LOG_LIMIT, open_log
from boxes.codex_runner._stops import record_start, record_stop, record_unstarted
from boxes.codex_runner.home import (
    child_environment, inherited_effort, native_config_digest, prepare_home,
    proxy_preflight,
)
from boxes.codex_runner.runner import _StartReport, _request, _result
from boxes.codex_runner.transport import LineReader, UnixPoolTransport, check_cancelled, new_socket_path, remove_socket
from boxes.codex_runner.wire import PoolProtocolError, decode, encode
from contracts.ports.guard_contract import TurnSandboxRequest
from contracts.policies.model_policy import VALID_REASONING_EFFORTS, get_pool_policy, resolve_role_turn_policy
from contracts.ports.runner_contract import (
    CODEX_HOME_MAX_LOG_DB_BYTES, AttemptIdentity, PoolBinding, PoolLiveSnapshot, TurnRequest,
)
from contracts.primitives.atomic_io import file_lock
from contracts.primitives.text_budget import HeadTailBytesBuffer
from contracts.primitives.runtime_env import resolve_canonical_path, sandbox_prefix
from tests.contracts._codex_runner_test_base import APPROVALS, CUSTOM_SCHEMA, sandbox_policy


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


if __name__ == "__main__":
    unittest.main()
