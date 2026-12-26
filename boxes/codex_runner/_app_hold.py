"""Process group ownership under the daemon's pool lock."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import signal
import stat
import time

from ._defaults import POOL_LOCK_POLL_SEC, PROCESS_SHUTDOWN_TIMEOUT_SEC
from ._stops import _read
from .home import write_private
from .wire import encode


def _acquire(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def released(config: Path) -> bool:
    fd = os.open(config / "app-hold.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and _acquire(fd))
    finally:
        os.close(fd)


def _signal(config, fd, sig, instance):
    data = _read(config / "app-server.json")
    if not isinstance(data, dict) or set(data) != {"pool_instance_id", "pool_pid", "app_pid", "app_pgid"}:
        raise ValueError("Invalid app-server record")
    pid = data["app_pid"]
    if (type(pid) is not int or pid <= 1 or type(data["app_pgid"]) is not int or pid != data["app_pgid"] or pid == os.getpgrp()
            or type(data["pool_pid"]) is not int or data["pool_pid"] <= 0
            or not isinstance(data["pool_instance_id"], str) or not data["pool_instance_id"]
            or instance is not None and instance != data["pool_instance_id"]):
        raise ValueError("Invalid app-server ownership")
    try:
        group = os.getpgid(pid)
    except ProcessLookupError:
        # Descendants can retain the inherited lock after the leader exits.
        group = pid
    if group == pid and not _acquire(fd):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return


@contextmanager
def hold(config: Path, deadline: float, instance: str | None = None):
    fd = os.open(config / "app-hold.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("Invalid app-server lock")
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if _acquire(fd):
                break
            _signal(config, fd, sig, instance)
            until = min(deadline, time.monotonic() + PROCESS_SHUTDOWN_TIMEOUT_SEC)
            while time.monotonic() < until and not _acquire(fd):
                time.sleep(min(POOL_LOCK_POLL_SEC, max(0, until - time.monotonic())))
        if not _acquire(fd):
            raise TimeoutError("App-server still holds its lock")
        yield fd
    finally:
        os.close(fd)


def reap(config: Path, deadline: float, instance: str | None = None) -> bool:
    try:
        with hold(config, deadline, instance):
            return True
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def publish(config: Path, instance: str, pid: int) -> None:
    write_private(config / "app-server.json", encode({
        "pool_instance_id": instance, "pool_pid": os.getpid(), "app_pid": pid, "app_pgid": pid,
    }))
