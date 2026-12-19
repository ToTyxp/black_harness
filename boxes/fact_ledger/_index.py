"""Derived daily key snapshots. Only writers holding the ledger lock use these files."""

from dataclasses import dataclass, field
from hashlib import sha256
import os
from uuid import uuid4

from contracts.primitives.json_strict import dumps_bytes_strict, loads_strict
from vocab import EventId

from .storage import daily_files, open_regular, read_records, sync_record_file


@dataclass
class _DailyKeys:
    device: int
    inode: int
    size: int = 0
    modified: int = 0
    changed: int = 0
    offset: int = 0
    anchor: str = ""
    ids: dict[str, EventId] = field(default_factory=dict)


def _load(dir_fd: int, name: str) -> _DailyKeys | None:
    try:
        with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            checksum, _, payload = stream.read().partition(b"\n")
    except FileNotFoundError:
        return None
    if checksum != sha256(payload).hexdigest().encode("ascii"):
        return None
    return _DailyKeys(**loads_strict(payload))


def _save(dir_fd: int, name: str, index: _DailyKeys) -> None:
    payload = dumps_bytes_strict(vars(index), separators=(",", ":"))
    temporary = f".keys-{uuid4().hex}.tmp"
    with open_regular(dir_fd, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(sha256(payload).hexdigest().encode("ascii") + b"\n" + payload)
            os.fsync(fd)
            os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            os.unlink(temporary, dir_fd=dir_fd)
            raise
    os.fsync(dir_fd)


def _anchor(fd: int, offset: int) -> str:
    """Check the last indexed bytes before trusting growth as an append."""
    length = min(offset, 256)
    return sha256(os.pread(fd, length, offset - length)).hexdigest()


def refresh_keys(dir_fd: int, name: str) -> dict[str, EventId]:
    snapshot = f".{name}.keys-v1"
    index = _load(dir_fd, snapshot)
    with open_regular(dir_fd, name) as fd:
        info = os.fstat(fd)
        if not info.st_size:
            if index is not None:
                os.unlink(snapshot, dir_fd=dir_fd)
            return {}
        if index and (index.device, index.inode) == (info.st_dev, info.st_ino):
            if (index.size, index.modified, index.changed) == (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
                return index.ids
            # A repaired partial tail may shrink without losing any indexed lines.
            if info.st_size <= index.offset or _anchor(fd, index.offset) != index.anchor:
                index = None
        else:
            index = None
        if index is None:
            index = _DailyKeys(info.st_dev, info.st_ino)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            stream.seek(index.offset)
            for record in read_records(stream):
                key = record.get("idempotency_key")
                if isinstance(key, str):
                    event_id = record.get("event_id")
                    if not isinstance(event_id, str) or not event_id:
                        raise ValueError("Missing event ID for ledger key")
                    index.ids.setdefault(key, EventId(event_id))
                index.offset = stream.tell()
        index.anchor = _anchor(fd, index.offset)
        index.size, index.modified, index.changed = info.st_size, info.st_mtime_ns, info.st_ctime_ns
    _save(dir_fd, snapshot, index)
    return index.ids


def find_key(dir_fd: int, key: str) -> EventId | None:
    for name in daily_files(dir_fd):
        if existing := refresh_keys(dir_fd, name).get(key):
            sync_record_file(dir_fd, name)
            return existing
    return None
