"""Pool process startup and private stream connections."""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import selectors
import signal
import socket
import stat
import subprocess
import sys
from threading import Thread
import time
from typing import Callable, Protocol

from contracts.ports.runner_contract import CancelCheck
from contracts.primitives.runtime_env import resolve_pool_socket_path
from contracts.primitives.text_budget import clip_utf8_edges

from ._defaults import CANCEL_POLL_SEC, CONTROL_TIMEOUT, POOL_LOCK_POLL_SEC, PROCESS_SHUTDOWN_TIMEOUT_SEC
from .wire import MESSAGE_LIMIT, PoolProtocolError, decode, encode, read_state


LOCK = "pool.lock"
LAUNCH_LOCK = ".pool-launch.lock"
SOCKET_NAME = "pool.sock"
SOCKET_PREFIX = "bbx-runner-"
SHORT_SOCKET_ROOT = Path("/tmp")
PACKAGE_ROOT = Path(__file__).resolve().parents[2]


class PoolTransport(Protocol):
    """Start a pool and connect to the endpoint advertised in its private state."""

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float,
               denied_paths: tuple[str, ...] = (), *, cancel_check: CancelCheck | None = None) -> None:
        """Wait for readiness within the deadline and abort startup if cancelled.

        The ready pool holds its own reference to the borrowed lock.
        """
        ...

    def connect(self, config: Path, state: dict, timeout: float) -> socket.socket:
        """Return a connected stream owned by the caller."""
        ...


class TurnCancelled(Exception):
    pass


def check_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None and cancel_check():
        raise TurnCancelled


class LineReader:
    def __init__(self, conn: socket.socket, selector: selectors.BaseSelector) -> None:
        self.conn = conn
        self.selector = selector
        self.buffer = bytearray()
        selector.register(conn, selectors.EVENT_READ)

    def read(self, timeout: float | None = None, cancel_check: CancelCheck | None = None) -> dict:
        deadline = time.monotonic() + timeout if timeout is not None else None
        offset = 0
        while True:
            check_cancelled(cancel_check)
            end = self.buffer.find(b"\n", offset) + 1
            if end:
                if end > MESSAGE_LIMIT:
                    raise PoolProtocolError("Pool message exceeds the size limit")
                message = decode(self.buffer[:end])
                del self.buffer[:end]
                return message
            offset = len(self.buffer)
            if offset >= MESSAGE_LIMIT:
                raise PoolProtocolError("Pool message exceeds the size limit")
            wait = None if deadline is None else deadline - time.monotonic()
            if wait is not None and wait <= 0:
                raise TimeoutError("Pool response timed out")
            if cancel_check is not None:
                wait = CANCEL_POLL_SEC if wait is None else min(wait, CANCEL_POLL_SEC)
            if self.selector.select(wait):
                data = self.conn.recv(65536)
                if not data:
                    raise PoolProtocolError("Pool stream closed or returned an incomplete message")
                self.buffer.extend(data)


@contextmanager
def exchange(transport: PoolTransport, config: Path, request: dict, timeout: float = CONTROL_TIMEOUT,
             cancel_check: CancelCheck | None = None, *, before_send: Callable[[], None] | None = None):
    check_cancelled(cancel_check)
    deadline = time.monotonic() + timeout
    state = read_state(config)
    with transport.connect(config, state, max(0, deadline - time.monotonic())) as conn:
        check_cancelled(cancel_check)
        conn.settimeout(max(0, deadline - time.monotonic()))
        with selectors.DefaultSelector() as selector:
            stream = LineReader(conn, selector)
            frame = encode({**request, "token": state["token"]})
            # A failed sendall may already have delivered the request.
            if before_send is not None:
                before_send()
            conn.sendall(frame)
            yield conn, stream


def control(transport: PoolTransport, config: Path, action: str, timeout: float = CONTROL_TIMEOUT) -> dict:
    try:
        timeout = min(CONTROL_TIMEOUT, timeout)
        deadline = time.monotonic() + timeout
        with exchange(transport, config, {"action": action}, timeout) as (_, stream):
            return stream.read(deadline - time.monotonic())
    except (OSError, ValueError, TypeError, KeyError):
        return {"running": False}


def _socket_path(config: Path, path: Path) -> bool:
    if path == config / SOCKET_NAME:
        return True
    if not (path.name == SOCKET_NAME and path.parent.name.startswith(SOCKET_PREFIX)
            and path.parent.parent == SHORT_SOCKET_ROOT):
        return False
    info = path.parent.lstat()
    return info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700


def new_socket_path(config: Path) -> Path:
    path = resolve_pool_socket_path(config, SHORT_SOCKET_ROOT)
    if path.parent == config:
        return path
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not _socket_path(config, path):
        raise PoolProtocolError("Invalid pool socket directory")
    return path


def remove_socket(config: Path, path: Path) -> None:
    with suppress(FileNotFoundError):
        if _socket_path(config, path):
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
    if path.parent != config:
        with suppress(FileNotFoundError):
            if _socket_path(config, path):
                path.parent.rmdir()


class HeadTailBytesBuffer:
    """Drain a startup pipe without retaining an unbounded diagnostic."""

    def __init__(self, limit: int):
        self.limit = limit
        self.head = bytearray()
        self.tail = bytearray()
        self.size = self.lines = 0

    def drain(self, stream, deadline):
        os.set_blocking(stream.fileno(), False)
        while time.monotonic() < deadline and (chunk := stream.read(65536)):
            self.size += len(chunk)
            self.lines += chunk.count(b"\n")
            self.head.extend(chunk[:self.limit - len(self.head)])
            self.tail.extend(chunk)
            del self.tail[:-self.limit]

    def text(self):
        return clip_utf8_edges(bytes(self.head), bytes(self.tail), self.size, self.lines, self.limit)


class UnixPoolTransport:
    def connect(self, config: Path, state: dict, timeout: float) -> socket.socket:
        path = Path(state["socket_path"])
        if not _socket_path(config, path):
            raise PoolProtocolError("Invalid pool socket path")
        info = path.lstat()
        if info.st_uid != os.getuid() or not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise PoolProtocolError("Invalid pool socket permissions")
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(timeout)
            conn.connect(str(path))
        except BaseException:
            conn.close()
            raise
        return conn

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float,
               denied_paths: tuple[str, ...] = (), *, cancel_check: CancelCheck | None = None) -> None:
        check_cancelled(cancel_check)
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "boxes.codex_runner.daemon", str(config),
             identity["codex"], identity["snapshot_root"], str(lock)],
            cwd=PACKAGE_ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            start_new_session=True, pass_fds=(lock,),
        )
        diagnostics = HeadTailBytesBuffer(2048)
        assert process.stdin is not None and process.stderr is not None
        try:
            with process.stdin:
                with suppress(BrokenPipeError):
                    process.stdin.write(encode({"proxy": proxy, "denied_paths": list(denied_paths)}))
            while time.monotonic() < deadline:
                check_cancelled(cancel_check)
                code = process.poll()
                diagnostics.drain(process.stderr, min(deadline, time.monotonic() + CANCEL_POLL_SEC))
                if code is not None:
                    detail = diagnostics.text().strip()
                    raise OSError(detail or f"Codex pool startup exited with code {code}")
                interval = CANCEL_POLL_SEC if cancel_check is not None else CONTROL_TIMEOUT
                status = control(self, config, "status", min(interval, deadline - time.monotonic()))
                if status.get("pid") == process.pid:
                    # The daemon flushes startup diagnostics before readiness and keeps stderr open.
                    diagnostics.drain(process.stderr, deadline)
                    if detail := diagnostics.text():
                        print(detail, end="", file=sys.stderr, flush=True)
                    Thread(target=process.wait, daemon=True).start()
                    return
                time.sleep(min(POOL_LOCK_POLL_SEC, max(0, deadline - time.monotonic())))
            raise TimeoutError("Codex pool startup timed out")
        except BaseException:
            # The bootstrap child can outlive the group leader.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=PROCESS_SHUTDOWN_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=PROCESS_SHUTDOWN_TIMEOUT_SEC)
            else:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            raise
        finally:
            process.stderr.close()
