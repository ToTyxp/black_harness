"""Private test roots and parent-owned cleanup for detached Python sessions."""

from contextlib import ExitStack, contextmanager, suppress
import fcntl
import os
from pathlib import Path
import signal
import stat
import struct
import sys
from tempfile import TemporaryDirectory
import time

from contracts.primitives.runtime_env import clean_git_env, resolve_pool_socket_path


_REGISTRY = ".bbx-test-sessions"
_SESSION_SITE = Path(__file__).resolve().with_name("session")


def sandbox_env(root: Path) -> dict[str, str]:
    """Build the same isolated environment for a task and for an individual case."""
    env = {key: value for key, value in clean_git_env().items()
           if not key.startswith(("BBX_", "CODEX_"))}
    home = root / "home"
    cache = home / ".cache"
    tmp = root / "tmp"
    # The guard reserves the entire smoke tree. Cases also allocate private turns under TMPDIR.
    smoke = root / "smoke"
    for directory in (home, cache, tmp, smoke, root / "cfg", root / "logs"):
        directory.mkdir(mode=0o700)
    registry = root / _REGISTRY
    registry.touch(mode=0o600)
    env.update({
        "HOME": str(home), "TMPDIR": str(tmp), "CODEX_HOME": str(home / ".codex"),
        "XDG_CACHE_HOME": str(cache), "BBX_CACHE_DIR": str(cache),
        "BBX_CONFIG_DIR": str(root / "cfg"), "BBX_LOG_DIR": str(root / "logs"),
        "BBX_SMOKE_TMPDIR": str(smoke), "BBX_TEST_SESSION_FILE": str(registry),
        "CODEX_BIN": str(Path(__file__).with_name("fake_codex_server.py")),
        "PYTHONPATH": str(_SESSION_SITE), "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _session_owner(fd):
    # F_GETLK returns the kernel's PID, independent of any PID written in a checkout.
    # Darwin orders struct flock as start,len,pid,type,whence. Linux puts type first.
    if sys.platform == "darwin":
        query = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        start, length, pid, kind, _ = struct.unpack("qqihh", fcntl.fcntl(fd, fcntl.F_GETLK, query))
    else:
        query = struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
        kind, _, start, length, pid = struct.unpack("hhqqi4x", fcntl.fcntl(fd, fcntl.F_GETLK, query))
    if kind == fcntl.F_UNLCK:
        return None
    if kind != fcntl.F_WRLCK or length != 1 or start != pid or pid <= 1 or pid == os.getsid(0):
        raise RuntimeError("Invalid test session registration")
    return pid


def _reap_sessions(path):
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "r+b") as stream:
        fd = stream.fileno()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RuntimeError("Invalid test session file")
        # Keep the file discoverable if the task dies halfway through case cleanup.
        os.write(fd, b"closed")
        deadline = time.monotonic() + 5
        while (pid := _session_owner(fd)) is not None:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Test session {pid} still holds its registration")
            with suppress(ProcessLookupError):
                if os.getsid(pid) == pid:
                    os.killpg(pid, signal.SIGKILL)
            time.sleep(0.01)
        path.unlink()


def _remove_short_socket(config: Path):
    path = resolve_pool_socket_path(config)
    if path.parent == config:
        return
    with suppress(FileNotFoundError):
        info = path.parent.lstat()
        if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
            raise RuntimeError("Invalid test socket directory")
        with suppress(FileNotFoundError):
            endpoint = path.lstat()
            if endpoint.st_uid != os.getuid() or not stat.S_ISSOCK(endpoint.st_mode):
                raise RuntimeError("Invalid test socket")
            path.unlink()
        path.parent.rmdir()


def _cleanup_pool(lock: Path):
    if not stat.S_ISREG(lock.lstat().st_mode):
        return
    # Never remove a live endpoint if a launcher escaped registration.
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _remove_short_socket(lock.parent)


def reap_sandbox(root: Path):
    # A killed unittest can leave a nested case registry as well as the task registry.
    # Run all cleanups even when another registration or endpoint is malformed.
    try:
        with ExitStack() as sessions:
            for registry in root.rglob(_REGISTRY):
                sessions.callback(_reap_sessions, registry)
    finally:
        with ExitStack() as pools:
            for lock in root.rglob("pool.lock"):
                pools.callback(_cleanup_pool, lock)


@contextmanager
def scratch_directory(*, prefix, parent=None):
    scratch = TemporaryDirectory(prefix=prefix, dir=parent)
    root = Path(scratch.name).resolve()
    try:
        yield root
    finally:
        # Read-only releases belong to this root. Never follow a link to the suite snapshot.
        for directory, _, _ in os.walk(root):
            os.chmod(directory, 0o700)
        scratch.cleanup()
