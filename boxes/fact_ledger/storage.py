"""Private daily JSONL files, serialized by a lock on the ledger directory."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from datetime import date
import fcntl
import os
from pathlib import Path
import re
import stat
from typing import BinaryIO
from uuid import uuid4

from contracts.primitives.json_strict import StrictJsonError, dumps_bytes_strict, loads_strict

_LEGACY_PATH_FIELDS = ("workspace", "repo", "transcript_path")
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_JSON_ESCAPE = re.compile(r'\\(?:u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)')
_LEGACY_SURROGATE = re.compile(r'^\\u[dD][cC]([89a-fA-F][0-9a-fA-F])$')
_LEGACY_BYTE_HEX = re.compile(r'[89a-f][0-9a-f]')


def encode_local_path(value: str | None) -> str | dict[str, str] | None:
    """Tag filesystem bytes separately so no literal UTF-8 path can alias them."""
    if value is None:
        return None
    try:
        str.encode(value, "utf-8")
    except UnicodeEncodeError:
        return {"fs_bytes_hex": os.fsencode(value).hex()}
    return value


@contextmanager
def _directory(path: Path | str, *, write: bool, dir_fd: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if write and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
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
        if flags & os.O_ACCMODE != os.O_RDONLY and stat.S_IMODE(info.st_mode) != 0o600:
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
def events_directory(log_dir: Path, *, write: bool = False) -> Iterator[int | None]:
    if write:
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            root_fd = stack.enter_context(_directory(log_dir, write=write))
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        if write:
            lock_fd = _enter_lock_file(stack, root_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                os.mkdir("events", mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            else:
                os.fsync(root_fd)
        try:
            events_fd = stack.enter_context(_directory("events", write=write, dir_fd=root_fd))
        except FileNotFoundError:
            if write:
                raise
            events_fd = None
        yield events_fd


def is_daily_file(dir_fd: int, name: str) -> bool:
    if not name.endswith(".jsonl"):
        return False
    stem = name.removesuffix(".jsonl")
    try:
        day = date.fromisoformat(stem)
    except ValueError:
        return False
    if day.isoformat() != stem:
        return False
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def daily_files(dir_fd: int) -> Iterator[str]:
    return _daily_files(dir_fd, reverse=False)


def reverse_daily_files(dir_fd: int) -> Iterator[str]:
    return _daily_files(dir_fd, reverse=True)


def _daily_files(dir_fd: int, *, reverse: bool) -> Iterator[str]:
    for name in sorted(os.listdir(dir_fd), reverse=reverse):
        if is_daily_file(dir_fd, name):
            yield name


def _rewrite_legacy_surrogates(text: str, marker: str) -> tuple[str, int]:
    count = 0

    def rewrite_string(str_match: re.Match[str]) -> str:
        def rewrite_escape(esc_match: re.Match[str]) -> str:
            nonlocal count
            token = esc_match.group(0)
            hit = _LEGACY_SURROGATE.match(token)
            if hit is None:
                return token
            count += 1
            return marker + hit.group(1).lower()

        return _JSON_ESCAPE.sub(rewrite_escape, str_match.group(0))

    return _JSON_STRING.sub(rewrite_string, text), count


def _decode_marked_fs_bytes(value: str, marker: str) -> tuple[str, int] | None:
    parts = value.split(marker)
    raw = bytearray(parts[0].encode("utf-8"))
    for part in parts[1:]:
        byte_hex = part[:2]
        if len(byte_hex) != 2 or not _LEGACY_BYTE_HEX.fullmatch(byte_hex):
            return None
        raw.append(int(byte_hex, 16))
        raw.extend(part[2:].encode("utf-8"))
    return raw.hex(), len(parts) - 1


def _contains_marker(value: object, marker: str) -> bool:
    if isinstance(value, str):
        return marker in value
    if isinstance(value, dict):
        return any(marker in key or _contains_marker(child, marker) for key, child in value.items())
    if isinstance(value, list):
        return any(_contains_marker(child, marker) for child in value)
    return False


def _load_legacy_record(line: bytes) -> dict | None:
    """Decode pre-upgrade surrogateescape path entries without loosening general strict JSON."""
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\\u" not in text:
        return None
    marker = f"__bbx_fs_{uuid4().hex}__"
    while marker in text:
        marker = f"__bbx_fs_{uuid4().hex}__"
    rewritten, count = _rewrite_legacy_surrogates(text, marker)
    if not count:
        return None
    try:
        record = loads_strict(rewritten)
    except StrictJsonError:
        return None
    if not isinstance(record, dict):
        return None
    local = record.get("local_only")
    if not isinstance(local, dict):
        return None
    converted = 0
    for field in _LEGACY_PATH_FIELDS:
        value = local.get(field)
        if isinstance(value, str) and marker in value:
            decoded = _decode_marked_fs_bytes(value, marker)
            if decoded is None:
                return None
            fs_hex, used = decoded
            local[field] = {"fs_bytes_hex": fs_hex}
            converted += used
    if converted != count or _contains_marker(record, marker):
        return None
    return record


def read_records(
    stream: BinaryIO, *, on_corrupt: Callable[[int], None] | None = None, end: int | None = None,
) -> Iterator[dict]:
    """Report malformed complete records once per scan, excluding an unfinished tail."""
    corrupt = 0
    while end is None or stream.tell() < end:
        line = stream.readline(-1 if end is None else end - stream.tell())
        if not line.endswith(b"\n"):
            break
        try:
            record = loads_strict(line)
        except StrictJsonError:
            record = _load_legacy_record(line)
        if isinstance(record, dict):
            yield record
        else:
            corrupt += 1
    if corrupt and on_corrupt is not None:
        on_corrupt(corrupt)


def _truncate_tail(fd: int) -> None:
    size = end = os.fstat(fd).st_size
    if end and os.pread(fd, 1, end - 1) == b"\n":
        return
    while end:
        start = max(0, end - 64 * 1024)
        newline = os.pread(fd, end - start, start).rfind(b"\n")
        if newline >= 0:
            end = start + newline + 1
            break
        end = start
    if end != size:
        os.ftruncate(fd, end)


def sync_record_file(dir_fd: int, name: str) -> None:
    """A replay can see a complete line even when the previous fsync failed."""
    with open_regular(dir_fd, name, os.O_RDWR) as fd:
        os.fsync(fd)
    os.fsync(dir_fd)


def append_record(dir_fd: int, name: str, record: dict) -> None:
    append_records(dir_fd, name, (record,))


def append_records(dir_fd: int, name: str, records: Sequence[dict]) -> None:
    payload = b"".join(dumps_bytes_strict(record, separators=(",", ":")) + b"\n" for record in records)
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
