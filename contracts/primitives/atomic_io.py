"""Durable same-directory replacement and independent POSIX lock files."""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Literal

from .json_strict import dumps_bytes_strict


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_bytes_atomic(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Publish only fully synced bytes. The caller owns the parent directory."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    sync_directory(path.parent)


def write_json_atomic(path: Path, obj: Any, *, mode: int = 0o600, sort_keys: bool = True,
                      ensure_ascii: bool = True, indent: int | str | None = None) -> None:
    data = dumps_bytes_strict(obj, sort_keys=sort_keys, ensure_ascii=ensure_ascii, indent=indent)
    write_bytes_atomic(path, data + b"\n", mode=mode)


def _lock_regular(fd: int, path: Path, *, blocking: bool) -> None:
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode):
        raise ValueError(f"Expected a regular lock file: {path}")
    fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    if not os.path.samestat(opened, path.lstat()):
        raise ValueError(f"Lock file replaced: {path}")


@contextmanager
def file_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Lock a dedicated sidecar that stays in place across data file replacements."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _lock_regular(fd, path, blocking=blocking)
        yield
    finally:
        os.close(fd)


@contextmanager
def try_lock_existing(path: Path) -> Iterator[Literal["missing", "acquired", "busy"]]:
    """Probe without creating a file and hold an acquired lock until context exit."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        yield "missing"
        return
    try:
        try:
            _lock_regular(fd, path, blocking=False)
        except BlockingIOError:
            yield "busy"
        else:
            yield "acquired"
    finally:
        os.close(fd)
