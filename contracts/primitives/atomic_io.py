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


def _remove_directory(parent: int, name: str) -> None:
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        if opened.st_uid != os.getuid():
            raise PermissionError(f"Directory belongs to another user: {name}")
        mode = stat.S_IMODE(opened.st_mode)
        if mode & 0o700 != 0o700:
            os.fchmod(fd, mode | 0o700)
        for child in os.listdir(fd):
            entry = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode):
                _remove_directory(fd, child)
            else:
                os.unlink(child, dir_fd=fd)
        if not os.path.samestat(opened, os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise OSError(f"Directory replaced during cleanup: {name}")
        os.rmdir(name, dir_fd=parent)
    finally:
        os.close(fd)


def rmtree_owned(root: Path) -> None:
    """Remove an owned tree below a trusted parent, including read-only module caches."""
    if not root.name or root.name == "..":
        raise ValueError("Expected a named directory")
    parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _remove_directory(parent, root.name)
    finally:
        os.close(parent)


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
