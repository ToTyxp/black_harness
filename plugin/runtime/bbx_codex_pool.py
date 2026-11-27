#!/usr/bin/env python3
"""On-demand local broker for one Codex app-server process."""

import argparse
import asyncio
from contextlib import suppress
from contextvars import ContextVar
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

from bbx_pool_home import HOME_LOCK, get_config_dir, lock_file, read_json, serialize_proxy_env, update_text, write_json
from bbx_pool_policy import COMPACTION_ESCALATION, CompactionEscalation
from bbx_pool_rpc import AppServer, MESSAGE_LIMIT, RpcError, STDERR_LOG, error_summary, spawn_parent, write_stderr_log
from bbx_pool_turn import ITEM_EVENTS, Turn, event_params, role_settings, watchdog_limits
from guards.defaults import DEFAULT_POOL_IDLE_SEC

STATE = "pool_state.json"
LAUNCH_LOCK = ".pool-launch.lock"
SNAPSHOT_ROOT = str(Path(__file__).resolve().parents[1])
SOCKET_NAME = "pool.sock"
SOCKET_LIMIT = 90
STARTUP_SEC = 22
HANDSHAKE_SEC = 2
RUN_TIMEOUT_GRACE_SEC = 45
STARTUP_DETAIL_LIMIT = 2048
_startup_error = ContextVar("pool_startup_error", default="")


def socket_location(config):
    path = config / SOCKET_NAME
    if len(os.fsencode(path)) <= SOCKET_LIMIT:
        return path
    directory = Path(tempfile.mkdtemp(prefix="bbx-pool-", dir="/tmp"))
    return directory / SOCKET_NAME


def remove_socket(path, config):
    if path == config / SOCKET_NAME:
        path.unlink(missing_ok=True)
    elif (path.name == SOCKET_NAME and path.parent.name.startswith("bbx-pool-")
          and path.parent.parent.resolve() == Path("/tmp").resolve()):
        if path.parent.is_dir() and not path.parent.is_symlink():
            path.unlink(missing_ok=True)
            path.parent.rmdir()


class PoolUnavailable(ConnectionError):
    reason = "app_server_disconnect"


class PoolSnapshotStale(PoolUnavailable):
    reason = "pool_snapshot_stale"


class PoolDraining(PoolUnavailable):
    reason = "pool_draining"


def _retry_response(error):
    result = {"status": 75, "fallback": False, "anomaly_reason": error.reason}
    if detail := str(error):
        result["anomaly_detail"] = detail
    return result


def _read_state(path):
    state = read_json(path)
    return state if isinstance(state, dict) else {}


def socket_exchange(config, request, timeout, connect_timeout=HANDSHAKE_SEC):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(connect_timeout)
        try:
            state = _read_state(config / STATE)
            if request.get("action") == "run" and state.get("snapshot_root", SNAPSHOT_ROOT) != SNAPSHOT_ROOT:
                raise PoolSnapshotStale("The Codex pool belongs to a different plugin snapshot")
            path = Path(state["socket_path"])
            metadata = path.lstat()
            if (metadata.st_uid != os.getuid() or not stat.S_ISSOCK(metadata.st_mode)
                    or stat.S_IMODE(metadata.st_mode) != 0o600):
                raise PoolUnavailable("Invalid Codex pool socket")
            client.connect(str(path))
        except PoolUnavailable:
            raise
        except (OSError, KeyError, TypeError) as exc:
            raise PoolUnavailable("Codex pool is offline") from exc
        if request.get("action") == "run":
            request = {**request, "snapshot_root": SNAPSHOT_ROOT}
        client.sendall((json.dumps({**request, "token": state["token"]}, ensure_ascii=False) + "\n").encode())
        if timeout != connect_timeout:
            client.settimeout(timeout)
        with client.makefile("rb") as stream:
            return json.loads(stream.readline(MESSAGE_LIMIT))


def control(config, action, timeout=HANDSHAKE_SEC):
    try:
        return socket_exchange(config, {"action": action}, timeout, connect_timeout=min(HANDSHAKE_SEC, timeout))
    except (OSError, KeyError, ValueError):
        return {"running": False}


def _log_identity(metadata):
    return metadata.st_ino, metadata.st_mtime_ns


def _startup_log_detail(path, previous):
    with suppress(OSError):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if stat.S_ISREG(metadata.st_mode) and _log_identity(metadata) != previous:
                header = stream.readline(STARTUP_DETAIL_LIMIT).decode("utf-8", "replace").strip()
                stream.seek(max(stream.tell(), metadata.st_size - STARTUP_DETAIL_LIMIT // 2))
                tail = " ".join(stream.read(STARTUP_DETAIL_LIMIT // 2).decode("utf-8", "replace").split())
                return " | ".join(part for part in (header, tail) if part)
    return ""


def start_pool(config, executable, home, *, expected_proxy_digest=None, proxy_env=None):
    _startup_error.set("")
    try:
        with lock_file(config / LAUNCH_LOCK):
            return _start_locked(
                config, executable, home, expected_proxy_digest=expected_proxy_digest, proxy_env=proxy_env,
            )
    except PoolUnavailable:
        raise
    except (OSError, RpcError) as exc:
        _startup_error.set(error_summary(exc))
        return None


def _snapshot_changed():
    entry = Path(sys.argv[0]).absolute()
    return (entry.name in {"bbx.py", "bbx_codex_pool.py", "bbx_pool_bridge.py"}
            and entry.parent.resolve() != entry.parent and str(entry.resolve().parent.parent) != SNAPSHOT_ROOT)


def _pool_transition(config):
    if _snapshot_changed():
        return PoolSnapshotStale("The active plugin snapshot changed before connecting to the pool")
    if _read_state(config / STATE).get("snapshot_root", SNAPSHOT_ROOT) != SNAPSHOT_ROOT:
        return PoolSnapshotStale("The Codex pool belongs to a different plugin snapshot")
    try:
        with lock_file(config / LAUNCH_LOCK, nonblocking=True):
            pass
    except BlockingIOError:
        return PoolDraining("The Codex pool launch lock is held")
    except OSError:
        pass
    status = control(config, "status")
    if status.get("snapshot_root", SNAPSHOT_ROOT) != SNAPSHOT_ROOT:
        return PoolSnapshotStale("The Codex pool belongs to a different plugin snapshot")
    if status.get("stopping"):
        return PoolDraining("The Codex pool is draining")
    return None


def _canonical_executable(executable):
    executable = os.path.expanduser(executable)
    return os.path.realpath(shutil.which(executable) or executable)


def _start_locked(config, executable, home, *, expected_proxy_digest=None, proxy_env=None):
    if _snapshot_changed():
        raise PoolSnapshotStale("The active plugin snapshot changed while starting the pool")
    executable = _canonical_executable(executable)
    target_digest = expected_proxy_digest if expected_proxy_digest is not None else proxy_digest(home)
    status = control(config, "status")
    if status["running"]:
        stale = status.get("snapshot_root") != SNAPSHOT_ROOT
        if status["stopping"]:
            if stale:
                raise PoolSnapshotStale("The previous plugin snapshot is still draining its Codex pool")
            raise PoolDraining("The Codex pool is draining")
        previous_executable = status.get("codex")
        if previous_executable is None and not stale:
            # Older brokers only recorded this identity in the state file. Keep the
            # stored path as written in case a symlink now points to a different binary.
            previous_executable = _read_state(config / STATE).get("codex")
        if not stale and previous_executable in (None, executable):
            if status.get("proxy_digest") not in (None, target_digest):
                if status["active_turns"]:
                    raise PoolDraining("The Codex pool proxy endpoint changed while turns are active")
            elif status["config_revision"] == config_revision(home) or status["active_turns"]:
                return True
        control(config, "stop")
        if not wait_for_exit(config, STARTUP_SEC):
            if stale:
                raise PoolSnapshotStale("The previous plugin snapshot is still draining its Codex pool")
            raise PoolDraining("The previous Codex pool is still draining")
    if expected_proxy_digest is not None and proxy_digest(home) != expected_proxy_digest:
        if isinstance(proxy_env, dict):
            with lock_file(config / HOME_LOCK):
                update_text(home / ".env", serialize_proxy_env(proxy_env))
        else:
            raise PoolDraining("The shared Codex proxy configuration changed before pool startup")
    log_path = config / STDERR_LOG
    previous = None
    with suppress(OSError):
        previous = _log_identity(log_path.lstat())
    env = dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(config))
    process = subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), "serve", "--codex", executable, "--home", str(home)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=config, start_new_session=True, env=env,
    )
    deadline = time.monotonic() + STARTUP_SEC
    rc = None
    while time.monotonic() < deadline:
        status = control(config, "status")
        if (status["running"] and not status["stopping"] and status.get("snapshot_root") == SNAPSHOT_ROOT
                and status.get("codex", executable) == executable):
            if expected_proxy_digest is not None and status.get("proxy_digest") not in (None, expected_proxy_digest):
                raise PoolDraining("The Codex pool started with a different proxy endpoint")
            return False
        rc = process.poll()
        if rc is not None:
            break
        time.sleep(0.02)
    reason = f"Pool daemon exited with code {rc}" if rc is not None else "Pool daemon startup timed out"
    detail = _startup_log_detail(log_path, previous)
    _startup_error.set(f"{reason} | {detail}"[:STARTUP_DETAIL_LIMIT] if detail else reason)
    return None


def config_revision(home):
    return [(home / name).stat().st_mtime_ns for name in (".env", "config.toml", "catalog_sanitized.json")]


def proxy_digest(home):
    try:
        return sha256((home / ".env").read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def wait_for_exit(config, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with lock_file(config / ".pool-daemon.lock", nonblocking=True):
                return True
        except BlockingIOError:
            time.sleep(0.05)
    return False


class _PoolAppServer(AppServer):
    """Check notification shapes before the shared RPC router reads them."""

    def dispatch(self, message):
        if not isinstance(message, dict):
            return
        method = message.get("method")
        if method is None:
            if isinstance(message.get("id"), int):
                super().dispatch(message)
            return
        params = event_params(message)
        parent = spawn_parent(params) if params is not None and method == "thread/started" else None
        if (params is None
                or (method in ITEM_EVENTS and not isinstance(params.get("item"), dict))
                or (parent is not None and not isinstance(parent, str))):
            if isinstance(method, str) and "id" in message:
                self.respond(message)
            return
        super().dispatch(message)


class Broker:
    def __init__(self, config, executable, home):
        self.config = config
        self.executable = _canonical_executable(executable)
        self.home = home
        self.rpc = _PoolAppServer()
        self.token = secrets.token_urlsafe(32)
        self.idle = float(os.environ.get("BBX_POOL_IDLE_SEC", DEFAULT_POOL_IDLE_SEC))
        self.revision = config_revision(home)
        self.proxy_digest = ""
        self.last_activity = time.monotonic()
        self.active = 0
        self.turns = set()
        self.stopping = False
        self.changed = asyncio.Event()

    async def session(self, reader, writer):
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if not hmac.compare_digest(str(request.get("token", "")).encode(), self.token.encode()):
                return
            action = request.get("action")
            if action in ("status", "stop"):
                if action == "stop":
                    self.request_stop()
                response = {"running": True, "active_turns": self.active, "stopping": self.stopping,
                            "pid": os.getpid(), "config_revision": self.revision, "snapshot_root": SNAPSHOT_ROOT,
                            "codex": self.executable, "proxy_digest": self.proxy_digest,
                            "live_turns": [turn.snapshot() for turn in list(self.turns)]}
            elif action == "run" and request.get("snapshot_root", SNAPSHOT_ROOT) != SNAPSHOT_ROOT:
                response = _retry_response(PoolSnapshotStale("The request belongs to a different plugin snapshot"))
            elif action == "run":
                if self.stopping:
                    response = _retry_response(PoolDraining("The Codex pool is draining"))
                elif request.get("codex") is not None and request["codex"] != self.executable:
                    response = _retry_response(PoolDraining("The Codex pool executable changed before dispatch"))
                elif request.get("proxy_digest") and self.proxy_digest and request["proxy_digest"] != self.proxy_digest:
                    response = _retry_response(PoolDraining("The Codex pool proxy endpoint changed before dispatch"))
                else:
                    response = await self.run_turn(request, reader)
            else:
                response = {"status": 69, "fallback": True, "anomaly_reason": "app_server_unavailable"}
            writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode())
            await writer.drain()
        except (OSError, ValueError, TimeoutError, KeyError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def run_turn(self, request, reader):
        self.active += 1
        self.changed.set()
        turn = task = disconnect = None
        try:
            turn = Turn(self.rpc, self.config, request)
            self.turns.add(turn)
            task = asyncio.create_task(turn.run())
            disconnect = asyncio.create_task(reader.read(1))
            await asyncio.wait((task, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            return {"status": 75, "anomaly_reason": "client_disconnect"}
        except CompactionEscalation:
            return {"status": COMPACTION_ESCALATION, "anomaly_reason": "compaction_escalation"}
        except (OSError, TypeError, ValueError, KeyError):
            return {"status": 64, "anomaly_reason": "turn_failed"}
        finally:
            if turn is not None:
                self.turns.discard(turn)
            if disconnect:
                disconnect.cancel()
            self.active -= 1
            self.last_activity = time.monotonic()
            self.changed.set()

    def request_stop(self):
        self.stopping = True
        self.changed.set()

    async def run(self):
        try:
            lock = lock_file(self.config / ".pool-daemon.lock", nonblocking=True)
        except BlockingIOError:
            return 69
        except OSError as exc:
            with suppress(OSError):
                write_stderr_log(self.config, exc, self.rpc.stderr_tail())
            return 69
        with lock:
            try:
                await self.serve()
            except (OSError, RpcError) as exc:
                with suppress(OSError):
                    write_stderr_log(self.config, exc, self.rpc.stderr_tail())
                return 69
        return 0

    async def serve(self):
        state_path = self.config / STATE
        previous = _read_state(state_path)
        if previous.get("socket_path"):
            with suppress(OSError):
                remove_socket(Path(previous["socket_path"]), self.config)
        state_path.unlink(missing_ok=True)
        path = socket_location(self.config)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.request_stop)
        try:
            # Keep the digest tied to the environment read by the app-server startup.
            with lock_file(self.config / HOME_LOCK):
                self.proxy_digest = proxy_digest(self.home)
                await self.rpc.start(self.executable, self.home)
            async with await asyncio.start_unix_server(self.session, path, limit=MESSAGE_LIMIT):
                path.chmod(0o600)
                write_json(state_path, {"socket_path": str(path), "pid": os.getpid(),
                                        "token": self.token, "codex": self.executable, "snapshot_root": SNAPSHOT_ROOT})
                while self.active or not self.stopping:
                    self.changed.clear()
                    remaining = self.idle - (time.monotonic() - self.last_activity)
                    if not self.active and remaining <= 0:
                        break
                    if not self.active and self.rpc.reader.done():
                        rc = self.rpc.process.returncode
                        raise RpcError(f"Codex app-server exited with code {rc}" if rc is not None
                                       else "Codex app-server closed its stream unexpectedly")
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), min(remaining, 1) if not self.active else 1)
        finally:
            try:
                await self.rpc.close()
            finally:
                with suppress(OSError):
                    state_path.unlink(missing_ok=True)
                with suppress(OSError):
                    remove_socket(path, self.config)


def run_request(config, executable, home, request):
    limits = watchdog_limits(request)
    if "role" in request:
        try:
            model, _, tier, _ = role_settings(
                request["role"], request.get("effort"), request.get("model"), request.get("readonly"),
                service_tier=request.get("service_tier"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            return {"status": 64, "fallback": False, "anomaly_reason": "turn_failed",
                    "anomaly_detail": error_summary(exc)}
        request = {**request, "model": model, "service_tier": tier}
    executable = _canonical_executable(executable)
    proxy_env = request.get("proxy_env")
    expected_proxy_digest = request.get("proxy_digest")
    rpc_request = {key: value for key, value in request.items() if key != "proxy_env"}
    token = _startup_error.set("")
    try:
        hit = start_pool(
            config, executable, home, expected_proxy_digest=expected_proxy_digest, proxy_env=proxy_env,
        )
        detail = _startup_error.get()
    except PoolUnavailable as exc:
        return _retry_response(exc)
    finally:
        _startup_error.reset(token)
    if hit is None:
        result = {"status": 69, "fallback": True, "anomaly_reason": "app_server_unavailable"}
        if detail:
            result.update(pool_error_detail=detail, anomaly_detail=detail)
        return result
    try:
        wall = limits["max_wall_sec"]
        timeout = wall + RUN_TIMEOUT_GRACE_SEC if wall else None
        result = socket_exchange(config, {**rpc_request, **limits, "action": "run", "codex": executable}, timeout)
    except (PoolSnapshotStale, PoolDraining) as exc:
        result = _retry_response(exc)
    except PoolUnavailable as exc:
        result = _retry_response(_pool_transition(config) or exc)
    except TimeoutError:
        result = {"status": 75, "fallback": False, "anomaly_reason": "pool_response_timeout"}
    except (OSError, ValueError, KeyError):
        result = {"status": 75, "fallback": False, "anomaly_reason": "app_server_disconnect"}
    result.setdefault("metrics", {})["pool_hit"] = hit
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "stop", "restart", "serve", "run"))
    parser.add_argument("--codex")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--wait", type=float, default=0)
    args = parser.parse_args()
    config = Path(get_config_dir())
    home = (args.home or config / "codex-home").resolve()
    state = _read_state(config / STATE)
    requested_codex = os.environ.get("CODEX_BIN") if args.action == "run" else None
    executable = args.codex or requested_codex or state.get("codex") or "codex"
    if args.action == "serve":
        os.umask(0o077)
        try:
            return asyncio.run(Broker(config, executable, home).run())
        except (OSError, RpcError) as exc:
            with suppress(OSError):
                write_stderr_log(config, exc)
            return 69
    if args.action == "run":
        result = run_request(config, executable, home, json.load(sys.stdin))
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.action in ("stop", "restart"):
        status = control(config, "stop")
        if args.action == "restart" or args.wait:
            if not wait_for_exit(config, args.wait or STARTUP_SEC):
                print(json.dumps(status))
                return 75
        if args.action == "restart":
            try:
                start_pool(config, executable, home)
            except PoolUnavailable as exc:
                print(json.dumps(_retry_response(exc)))
                return 75
        else:
            print(json.dumps(status))
            return 0
    status = control(config, "status")
    print(json.dumps(status))
    return 69 if args.action == "restart" and not status["running"] else 0


if __name__ == "__main__":
    sys.exit(main())
