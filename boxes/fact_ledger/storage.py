"""Private daily JSONL files, serialized by a lock on the ledger directory."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import date
import fcntl
import json
import os
from pathlib import Path
import stat
from typing import BinaryIO


@contextmanager
def _private_directory(path: Path | str, *, dir_fd: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_regular(dir_fd: int, name: str, flags: int = os.O_RDONLY) -> Iterator[int]:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Expected a regular ledger file with one link: {name}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)


def _enter_lock_file(stack: ExitStack, root_fd: int) -> int:
    name = ".events.lock"
    try:
        return stack.enter_context(open_regular(root_fd, name, os.O_RDWR))
    except FileNotFoundError:
        try:
            return stack.enter_context(open_regular(root_fd, name, os.O_CREAT | os.O_EXCL | os.O_RDWR))
        except FileExistsError:
            return stack.enter_context(open_regular(root_fd, name, os.O_RDWR))


@contextmanager
def locked_events(log_dir: Path, *, write: bool = False, create: bool = False) -> Iterator[int | None]:
    if create:
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            root_fd = stack.enter_context(_private_directory(log_dir))
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        lock_fd = _enter_lock_file(stack, root_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        if create:
            try:
                os.mkdir("events", mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            os.fsync(root_fd)
        try:
            events_fd = stack.enter_context(_private_directory("events", dir_fd=root_fd))
        except FileNotFoundError:
            if create:
                raise
            events_fd = None
        yield events_fd


def event_file_date(name: str) -> date | None:
    if not name.endswith(".jsonl"):
        return None
    stem = name.removesuffix(".jsonl")
    try:
        day = date.fromisoformat(stem)
    except ValueError:
        return None
    return day if day.isoformat() == stem else None


def daily_files(dir_fd: int) -> Iterator[tuple[str, date]]:
    for name in sorted(os.listdir(dir_fd)):
        day = event_file_date(name)
        if day is None:
            continue
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            yield name, day


def seek_record_boundary(stream: BinaryIO, offset: int) -> int:
    fd = stream.fileno()
    if offset > os.fstat(fd).st_size or (offset and os.pread(fd, 1, offset - 1) != b"\n"):
        offset = 0
    stream.seek(offset)
    return offset


def read_records(stream: BinaryIO) -> Iterator[tuple[int, dict | None]]:
    offset = stream.tell()
    for line in stream:
        if not line.endswith(b"\n"):
            break
        offset += len(line)
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            record = None
        yield offset, record if isinstance(record, dict) else None


def _truncate_tail(fd: int) -> None:
    size = end = os.fstat(fd).st_size
    while end:
        start = max(0, end - 64 * 1024)
        newline = os.pread(fd, end - start, start).rfind(b"\n")
        if newline >= 0:
            end = start + newline + 1
            break
        end = start
    if end != size:
        os.ftruncate(fd, end)


def append_record(dir_fd: int, name: str, record: dict) -> None:
    payload = json.dumps(record, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
    with open_regular(dir_fd, name, os.O_CREAT | os.O_RDWR | os.O_APPEND) as fd:
        _truncate_tail(fd)
        remaining = memoryview(payload)
        while remaining:
            written = os.write(fd, remaining)
            if written == 0:
                raise OSError("Ledger write made no progress")
            remaining = remaining[written:]
        os.fsync(fd)
    os.fsync(dir_fd)
