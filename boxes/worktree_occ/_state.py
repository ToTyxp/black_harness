"""Atomic OCC snapshots and kernel locks shared by linked Git worktrees."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
import threading

from contracts.worktree_contract import LEASES_SUBDIR, POLICY_LOCK_FILE, RUN_LOCKS_SUBDIR, SLICE_LOCKS_SUBDIR
from vocab import BbxError, parse_run_id, parse_slice_id

from ._lease_state import open_in_run

_held = threading.local()


def directory(path: Path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.exists() and not path.is_dir():
        raise BbxError("state", "BAD_STATE_PATH", str(path))
    return path


@contextmanager
def file_lock(path, *, blocking=True):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise BbxError("lock", "BAD_LOCK_PATH", str(path))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise BbxError("lock", "SLICE_LOCK_BUSY", str(path)) from exc
        if not os.path.samestat(opened, path.lstat()):
            raise BbxError("lock", "BAD_LOCK_PATH", str(path))
        yield
    finally:
        os.close(fd)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_bytes_atomic(path, data, *, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def write_json(path, data):
    write_bytes_atomic(path, (json.dumps(data, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8"))


def read_json(path):
    snapshot = read_json_with_mtime(path)
    return snapshot[1] if snapshot is not None else None


def read_json_with_mtime(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError("Expected a regular file")
            data = json.load(stream)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return opened.st_mtime_ns, data
    except (OSError, ValueError) as exc:
        raise BbxError("state", "BAD_STATE_RECORD", f"{path}: {exc}") from exc


@contextmanager
def _reentrant_file_lock(path):
    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = set()
    key = (os.getpid(), path)
    if key in held:
        yield
        return
    with file_lock(path):
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)


class State:
    def __init__(self, common, workspace_root):
        self.common = common
        self.root = common / "bbx"
        self.workspace_root = workspace_root

    def subdir(self, name, *, create=False):
        return directory(directory(self.root, create=create) / name, create=create)

    def policy_lock(self):
        return _reentrant_file_lock(directory(self.root, create=True) / POLICY_LOCK_FILE)

    def run_lock(self, run_id):
        path = self.subdir(RUN_LOCKS_SUBDIR, create=True) / f"{run_id}.lock"
        return _reentrant_file_lock(path)

    def slice_lock(self, run_id, slice_id, *, blocking=False):
        path = self.subdir(SLICE_LOCKS_SUBDIR, create=True) / f"{run_id}__{slice_id}.lock"
        return file_lock(path, blocking=blocking)

    @contextmanager
    def slice_transaction(self, run_id, slice_id, *, blocking=False):
        with self.policy_lock(), self.run_lock(run_id), self.slice_lock(run_id, slice_id, blocking=blocking):
            yield

    def run(self, run_id, *, required=True):
        result = read_json(self.subdir(RUN_LOCKS_SUBDIR) / f"{run_id}.json")
        if result is not None and result.get("run_id") != run_id:
            raise BbxError("state", "RUN_ID_CASE_CONFLICT", run_id)
        if required and result is None:
            raise BbxError("state", "RUN_NOT_FOUND", run_id)
        return result

    def save_run(self, run) -> str | None:
        write_json(self.subdir(RUN_LOCKS_SUBDIR, create=True) / f"{run['run_id']}.json", run)
        return self.project_leases(run)

    def project_leases(self, run) -> str | None:
        """A disposable index failure cannot invalidate a committed run or its tickets."""
        try:
            self._write_lease_index(run)
        except BbxError as exc:
            return exc.code
        except OSError as exc:
            return type(exc).__name__
        return None

    def _write_lease_index(self, run):
        active = {lease.slice_id: lease for lease in open_in_run(run)}
        root = self.subdir(LEASES_SUBDIR, create=bool(active))
        run_id = parse_run_id(run["run_id"])
        for sid in run["slices"]:
            path = root / f"{run_id}+{parse_slice_id(sid)}.json"
            if sid in active:
                row = active[sid]
                data = {key: getattr(row, key) for key in (
                    "lease_id", "state", "branch", "run_id", "slice_id", "generation",
                )}
                try:
                    if read_json(path) == data:
                        continue
                except BbxError:
                    # A malformed projection has no authority over the lease.
                    pass
                write_json(path, data)
            elif path.exists():
                path.unlink()
                sync_directory(root)

    def records(self, name):
        return [record for path in sorted(self.subdir(name).glob("*.json"))
                if (record := read_json(path)) is not None]

    def iter_records_with_mtime(self, name):
        try:
            entries = os.scandir(self.subdir(name))
        except FileNotFoundError:
            return
        with entries:
            for entry in entries:
                if entry.name.endswith(".json") and (snapshot := read_json_with_mtime(entry.path)) is not None:
                    yield snapshot
