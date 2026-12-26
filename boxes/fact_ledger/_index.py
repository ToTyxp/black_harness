"""Disposable daily snapshots derived from complete ledger records."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from hashlib import sha256
import os
import re
from uuid import uuid4

from contracts.primitives.json_strict import dumps_bytes_strict, loads_strict
from vocab import EventId

from .storage import daily_files, is_daily_file, open_regular, read_records, reverse_daily_files, sync_record_file


SYNTHETIC_REF_PREFIXES = ("merge_cli_", "merge_sess_", "sess_ptr_", "plan_sess_", "post_error_")


def _reference_key(ref: str) -> str:
    """Keep the session case-sensitive and fold only the merge commit prefix."""
    if ref.startswith("merge_sess_") and re.fullmatch(r"merge_sess_.+_[0-9a-fA-F]{12}", ref):
        return ref[:-12] + ref[-12:].lower()
    return ref


@dataclass
class _DailyKeys:
    device: int
    inode: int
    version: int = 2
    size: int = 0
    modified: int = 0
    changed: int = 0
    offset: int = 0
    anchor: str = ""
    keys: dict[str, EventId] = field(default_factory=dict)
    refs: dict[str, EventId] = field(default_factory=dict)

    def _remember(self, token: str, event_id: EventId, *, keyed: bool = False) -> None:
        domain, other = (self.keys, self.refs) if keyed else (self.refs, self.keys)
        # Both synthetic domains retain the first receipt seen in journal order.
        if token.startswith(SYNTHETIC_REF_PREFIXES) and token in other:
            event_id = other[token]
        domain.setdefault(token, event_id)

    def reference(self, ref: str) -> EventId | None:
        if ref.startswith(SYNTHETIC_REF_PREFIXES) and ref in self.keys:
            return self.keys[ref]
        return self.refs.get(ref)

    def include(self, record: dict) -> None:
        key = record.get("idempotency_key")
        event_id = record.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            if isinstance(key, str):
                raise ValueError("Missing event ID for ledger key")
            return
        if isinstance(key, str):
            self._remember(_reference_key(key), EventId(event_id), keyed=True)
        self._remember(event_id, EventId(event_id))
        ref = record.get("preflight_event_id")
        if isinstance(ref, str):
            self._remember(_reference_key(ref), EventId(event_id))


def _load(dir_fd: int, name: str) -> _DailyKeys | None:
    try:
        with open_regular(dir_fd, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            checksum, _, payload = stream.read().partition(b"\n")
        if checksum != sha256(payload).hexdigest().encode("ascii"):
            return None
        data = loads_strict(payload)
        index = _DailyKeys(**data)
        if data.keys() != vars(index).keys() or index.version != 2:
            return None
        if any(type(value) is not int for value in (
            index.version, index.device, index.inode, index.size, index.modified, index.changed, index.offset,
        )) or not 0 <= index.offset <= index.size or not isinstance(index.anchor, str):
            return None
        for domain in (index.keys, index.refs):
            if not isinstance(domain, dict) or not all(isinstance(v, str) and v for v in domain.values()):
                return None
            # Rebuild older snapshots in journal order to preserve the earliest receipt.
            if any(ref != _reference_key(ref) for ref in domain):
                return None
        # A split receipt carries no ordering information. Rebuild it from JSONL.
        if any(key.startswith(SYNTHETIC_REF_PREFIXES) and key in index.refs and index.refs[key] != receipt
               for key, receipt in index.keys.items()):
            return None
        return index
    except (OSError, ValueError, TypeError, KeyError):
        # Atomic replacement can unlink a reader's descriptor before fstat.
        return None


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


def _refresh(dir_fd: int, name: str, index: _DailyKeys | None = None) -> tuple[_DailyKeys, bool]:
    """Return the current view and whether the snapshot needs publishing."""
    if index is None:
        index = _load(dir_fd, f".{name}.keys-v2")
    with open_regular(dir_fd, name) as fd:
        info = os.fstat(fd)
        stamp = info.st_size, info.st_mtime_ns, info.st_ctime_ns
        if not index or (index.device, index.inode) != (info.st_dev, info.st_ino):
            index = _DailyKeys(info.st_dev, info.st_ino)
        elif (index.size, index.modified, index.changed) == stamp:
            return index, False
        elif info.st_size <= index.offset or _anchor(fd, index.offset) != index.anchor:
            index = _DailyKeys(info.st_dev, info.st_ino)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            stream.seek(index.offset)
            for record in read_records(stream, end=info.st_size):
                index.include(record)
                index.offset = stream.tell()
        index.anchor = _anchor(fd, index.offset)
        index.size, index.modified, index.changed = stamp
        return index, True


def has_reference(dir_fd: int, ref: str) -> bool:
    ref = _reference_key(ref)
    target = None
    match = re.fullmatch(r"evt_(\d{4})(\d{2})(\d{2})_[0-9a-f]{12}", ref)
    if match:
        target = "-".join(match.groups()) + ".jsonl"
        if is_daily_file(dir_fd, target) and ref in _refresh(dir_fd, target)[0].refs:
            return True
    for name in reverse_daily_files(dir_fd):
        if name != target:
            day, _ = _refresh(dir_fd, name)
            if day.reference(ref):
                return True
    return False


class WriteIndex:
    """Cache each day for one locked append and publish only after the journal sync."""

    def __init__(self, dir_fd: int, *, single: bool) -> None:
        self.dir_fd = dir_fd
        self.single = single
        self.days: dict[str, _DailyKeys] = {}
        self.dirty: set[str] = set()
        self.replayed: set[str] = set()
        self.pending = _DailyKeys(0, 0)
        self.names: tuple[str, ...] | None = None

    def _day(self, name: str) -> _DailyKeys:
        if name not in self.days:
            index, changed = _refresh(self.dir_fd, name)
            self.days[name] = index
            if changed:
                self.dirty.add(name)
        return self.days[name]

    def _names(self, *, reverse: bool) -> Iterator[str]:
        if self.single:
            return reverse_daily_files(self.dir_fd) if reverse else daily_files(self.dir_fd)
        if self.names is None:
            self.names = tuple(daily_files(self.dir_fd))
        return reversed(self.names) if reverse else iter(self.names)

    def find_key(self, key: str) -> EventId | None:
        if key.startswith(SYNTHETIC_REF_PREFIXES):
            return self.find_reference(key, reservation=True)
        if key in self.pending.keys:
            return self.pending.keys[key]
        for name in self._names(reverse=True):
            if existing := self._day(name).keys.get(key):
                self.replayed.add(name)
                return existing
        return None

    def find_reference(self, ref: str, *, reservation: bool) -> EventId | None:
        for name in self._names(reverse=False):
            day = self._day(name)
            if existing := day.reference(ref):
                if not self.single or reservation or ref not in day.refs:
                    self.replayed.add(name)
                return existing
        return self.pending.reference(ref)

    def stage(self, name: str, record: dict) -> None:
        self.pending.include(record)
        if "idempotency_key" in record or "preflight_event_id" in record or record["action"] == "turn_preflight":
            self.dirty.add(name)

    def publish(self) -> None:
        # A complete line can outlive a failed journal sync, even with a clean index.
        for name in self.replayed:
            sync_record_file(self.dir_fd, name)
        for name in self.dirty:
            index, _ = _refresh(self.dir_fd, name, self.days.get(name))
            _save(self.dir_fd, f".{name}.keys-v2", index)
