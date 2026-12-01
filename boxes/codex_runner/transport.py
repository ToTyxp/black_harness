"""Pool process startup and private stream connections."""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import time
from typing import Protocol

from .wire import MESSAGE_LIMIT, PoolProtocolError, decode, encode, read_state


CONTROL_TIMEOUT = 2.0
LOCK = "pool.lock"
LAUNCH_LOCK = ".pool-launch.lock"
SOCKET_NAME = "pool.sock"
SOCKET_PREFIX = "bbx-runner-"
SHORT_SOCKET_ROOT = Path("/tmp")
PACKAGE_ROOT = Path(__file__).resolve().parents[2]


class PoolTransport(Protocol):
    """Start a pool and connect to the endpoint advertised in its private state."""

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float, denied_paths: tuple[str, ...] = ()) -> None:
        """Return with a ready pool that holds its own reference to the borrowed lock."""
        ...

    def connect(self, config: Path, state: dict, timeout: float) -> socket.socket:
        """Return a connected stream owned by the caller."""
        ...


@contextmanager
def exchange(transport: PoolTransport, config: Path, request: dict, timeout: float = CONTROL_TIMEOUT):
    state = read_state(config)
    with transport.connect(config, state, timeout) as conn:
        conn.settimeout(timeout)
        conn.sendall(encode({**request, "token": state["token"]}))
        with conn.makefile("rb") as stream:
            yield conn, stream


def control(transport: PoolTransport, config: Path, action: str, timeout: float = CONTROL_TIMEOUT) -> dict:
    try:
        with exchange(transport, config, {"action": action}, min(CONTROL_TIMEOUT, timeout)) as (_, stream):
            return decode(stream.readline(MESSAGE_LIMIT + 1))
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
    path = config / SOCKET_NAME
    if len(os.fsencode(path)) <= 100:
        return path
    return Path(tempfile.mkdtemp(prefix=SOCKET_PREFIX, dir=SHORT_SOCKET_ROOT)) / SOCKET_NAME


def remove_socket(config: Path, path: Path) -> None:
    with suppress(FileNotFoundError):
        if _socket_path(config, path):
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
    if path.parent != config:
        with suppress(FileNotFoundError):
            if _socket_path(config, path):
                path.parent.rmdir()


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

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float, denied_paths: tuple[str, ...] = ()) -> None:
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "boxes.codex_runner.daemon", str(config),
             identity["codex"], identity["snapshot_root"], str(lock)],
            cwd=PACKAGE_ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            start_new_session=True, pass_fds=(lock,),
        )
        assert process.stdin is not None and process.stderr is not None
        try:
            with process.stdin:
                with suppress(BrokenPipeError):
                    process.stdin.write(encode({"proxy": proxy, "denied_paths": list(denied_paths)} if denied_paths else proxy))
            while time.monotonic() < deadline:
                if (code := process.poll()) is not None:
                    detail = process.stderr.read(2048).decode(errors="replace").strip()
                    raise OSError(detail or f"Codex pool startup exited with code {code}")
                status = control(self, config, "status")
                if status.get("pid") == process.pid:
                    Thread(target=process.wait, daemon=True).start()
                    return
                time.sleep(0.05)
            raise TimeoutError("Codex pool startup timed out")
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
        finally:
            process.stderr.close()
