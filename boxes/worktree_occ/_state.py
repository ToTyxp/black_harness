"""Atomic OCC snapshots and kernel locks shared by linked Git worktrees."""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
from heapq import nlargest
import os
from pathlib import Path
import stat
import threading

from contracts.primitives import atomic_io
from contracts.primitives.atomic_io import sync_directory, write_bytes_atomic
from contracts.primitives.json_strict import load_strict
from contracts.primitives.runtime_env import resolve_canonical_path
from vocab import REQUESTS_SUBDIR, POLICY_LOCK_FILE, RUN_LOCKS_SUBDIR, SLICE_LOCKS_SUBDIR, BbxError
from vocab.protocol import ARCHIVE_SUBDIR, JJ_LOCKS_SUBDIR, LOCKS_SUBDIR, RUN_NAMES_SUBDIR


_held = threading.local()
_POLICY, _RUN, _SLICE, _GRAPH = range(4)


def directory(path: Path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.exists() and not path.is_dir():
        raise BbxError("state", "BAD_STATE_PATH", str(path))
    return path


@contextmanager
def file_lock(path, *, blocking=True):
    with ExitStack() as stack:
        try:
            stack.enter_context(atomic_io.file_lock(path, blocking=blocking))
        except BlockingIOError as exc:
            raise BbxError("lock", "SLICE_LOCK_BUSY", str(path)) from exc
        except ValueError as exc:
            raise BbxError("lock", "BAD_LOCK_PATH", str(path)) from exc
        yield


def write_json(path, data):
    atomic_io.write_json_atomic(path, data)


def read_json(path):
    snapshot = read_json_with_mtime(path)
    return snapshot[1] if snapshot is not None else None


def read_json_with_mtime(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BbxError("state", "BAD_STATE_RECORD", f"{path}: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError("Expected a regular file")
            data = load_strict(stream)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return opened.st_mtime_ns, data
    except (OSError, ValueError) as exc:
        raise BbxError("state", "BAD_STATE_RECORD", f"{path}: {exc}") from exc


def pending_landing(run):
    """A run has at most one publication journal, regardless of its writer."""
    legacy = run.get("pending_landing")
    pending = run.get("pending_f3_landing")
    if legacy is not None and pending is not None:
        raise BbxError("state", "BAD_STATE_RECORD", f"Conflicting landing journals: {run['run_id']}")
    return legacy if legacy is not None else pending


def _read_run_with_mtime(path, run_id, *, required=True):
    snapshot = read_json_with_mtime(path)
    if snapshot is not None and snapshot[1].get("run_id") != run_id:
        raise BbxError("state", "RUN_ID_CASE_CONFLICT", run_id)
    if required and snapshot is None:
        raise BbxError("state", "RUN_NOT_FOUND", run_id)
    if snapshot is not None:
        pending_landing(snapshot[1])
    return snapshot


def scan(root, pattern="*", *, recursive=False):
    """Enumerate authoritative records without treating read errors as absence."""
    try:
        try:
            entries = os.scandir(root)
        except FileNotFoundError:
            return
        children = []
        with entries:
            for entry in entries:
                path = Path(entry.path)
                if recursive and entry.is_dir(follow_symlinks=False):
                    children.append(path)
                if path.match(pattern):
                    yield path
        for child in children:
            yield from scan(child, pattern, recursive=True)
    except OSError as exc:
        raise BbxError("state", "BAD_STATE_RECORD", f"{root}: {exc}") from exc


@contextmanager
def _ordered_lock(path, rank, *, blocking=True):
    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = {}
    key = (os.getpid(), resolve_canonical_path(path.parent) / path.name)
    if any(pid == key[0] and level > rank for (pid, _), level in held.items()):
        raise BbxError("lock", "LOCK_ORDER_VIOLATION", str(path))
    if key in held:
        if rank == _SLICE:
            raise BbxError("lock", "SLICE_LOCK_BUSY", str(path))
        yield
        return
    with file_lock(path, blocking=blocking):
        held[key] = rank
        try:
            yield
        finally:
            del held[key]


class State:
    def __init__(self, common, workspace_root):
        self.common = common
        self.root = common / "bbx"
        self.workspace_root = workspace_root

    def subdir(self, name, *, create=False):
        return directory(directory(self.root, create=create) / name, create=create)

    def policy_lock(self):
        return _ordered_lock(directory(self.root, create=True) / POLICY_LOCK_FILE, _POLICY)

    def lock_path(self, run_id, slice_id=None, *, create=False):
        if slice_id is None:
            kind, key, width, stem = RUN_LOCKS_SUBDIR, run_id, 2, run_id
        else:
            kind, key, width = SLICE_LOCKS_SUBDIR, f"{run_id}\0{slice_id}", 16
            stem = f"{run_id}__{slice_id}"
        root = directory(self.subdir(LOCKS_SUBDIR, create=create) / kind, create=create)
        shard = sha256(key.encode()).hexdigest()[:width]
        return directory(root / shard, create=create) / f"{stem}.lock"

    def run_lock(self, run_id):
        path = self.lock_path(run_id, create=True)
        return _ordered_lock(path, _RUN)

    def slice_lock(self, run_id, slice_id, *, blocking=False):
        path = self.lock_path(run_id, slice_id, create=True)
        return _ordered_lock(path, _SLICE, blocking=blocking)

    def instance_jj_lock(self, instance_id):
        if (not isinstance(instance_id, str) or Path(instance_id).name != instance_id
                or instance_id in ("", ".", "..") or "\0" in instance_id):
            raise BbxError("state", "BAD_BRANCH_SNAPSHOT", instance_id)
        path = self.subdir(JJ_LOCKS_SUBDIR, create=True) / f"{instance_id}.lock"
        return _ordered_lock(path, _GRAPH)

    @contextmanager
    def slice_transaction(self, run_id, slice_id, *, blocking=False):
        with self.policy_lock(), self.run_lock(run_id), self.slice_lock(run_id, slice_id, blocking=blocking):
            yield

    def archive(self, name, *, create=False):
        return directory(self.subdir(ARCHIVE_SUBDIR, create=create) / name, create=create)

    def hot_runs(self):
        for path in sorted(scan(self.subdir(RUN_LOCKS_SUBDIR), "*.json")):
            snapshot = _read_run_with_mtime(path, path.stem, required=False)
            if snapshot is not None:
                yield snapshot[1]

    def effective_keys(self, name):
        """Resolve each key through record_path so a hot transition wins regardless of mtime."""
        roots = self.subdir(name), self.archive(name)
        return sorted({path.stem for root in roots for path in scan(root, "*.json")})

    def record_path(self, name, key):
        hot = self.subdir(name) / f"{key}.json"
        try:
            hot.lstat()
        except FileNotFoundError:
            return self.archive(name) / hot.name
        except OSError as exc:
            raise BbxError("state", "BAD_STATE_RECORD", str(hot)) from exc
        return hot

    def run_name_taken(self, run_id):
        key = run_id.casefold()
        if any(row["run_id"].casefold() == key for row in self.records(RUN_LOCKS_SUBDIR)):
            return True
        if read_json(self.archive(RUN_NAMES_SUBDIR) / f"{key}.json") is not None:
            return True
        return any(path.stem.casefold() == key for path in scan(self.archive(RUN_LOCKS_SUBDIR), "*.json"))

    def _run_snapshot(self, run_id, *, required=True):
        path = self.record_path(RUN_LOCKS_SUBDIR, run_id)
        if path.parent == self.root / RUN_LOCKS_SUBDIR:
            snapshot = _read_run_with_mtime(path, run_id, required=False)
            if snapshot is not None:
                return snapshot
            # GC can rename a hot run between lstat and open. Only ENOENT
            # warrants one more lookup, still preferring a newly written hot run.
            path = self.record_path(RUN_LOCKS_SUBDIR, run_id)
        return _read_run_with_mtime(path, run_id, required=required)

    def run(self, run_id, *, required=True):
        snapshot = self._run_snapshot(run_id, required=required)
        return snapshot[1] if snapshot is not None else None

    def iter_runs_with_mtime(self):
        for run_id in self.effective_keys(RUN_LOCKS_SUBDIR):
            yield self._run_snapshot(run_id)

    def runs_by_target(self):
        """Enumerate hot and archived runs once inside an already-held lock window."""
        hot = {path.stem: path for path in scan(self.subdir(RUN_LOCKS_SUBDIR), "*.json")}
        cold = {path.stem: path for path in scan(self.archive(RUN_LOCKS_SUBDIR), "*.json")}
        all_runs, hot_runs = {}, {}
        for run_id in sorted(hot | cold):
            if run_id in hot and (snapshot := _read_run_with_mtime(hot[run_id], run_id, required=False)) is not None:
                run = snapshot[1]
                hot_runs.setdefault(run["target_ref"], {})[run_id] = run
            elif run_id in cold:
                run = _read_run_with_mtime(cold[run_id], run_id, required=True)[1]
            else:
                continue
            all_runs.setdefault(run["target_ref"], {})[run_id] = run
        return all_runs, hot_runs

    def refresh_runs_by_target(self, all_runs, hot_runs, run_ids):
        """Refresh only specific runs mutated inside an already-held lock window."""
        hot_dir = self.subdir(RUN_LOCKS_SUBDIR)
        for run_id in sorted(run_ids):
            hot_path = hot_dir / f"{run_id}.json"
            if (snapshot := _read_run_with_mtime(hot_path, run_id, required=False)) is not None:
                run = snapshot[1]
                target = run["target_ref"]
                all_runs.setdefault(target, {})[run_id] = run
                hot_runs.setdefault(target, {})[run_id] = run
            elif (snapshot := self._run_snapshot(run_id, required=False)) is not None:
                run = snapshot[1]
                target = run["target_ref"]
                all_runs.setdefault(target, {})[run_id] = run
                if target in hot_runs:
                    hot_runs[target].pop(run_id, None)

    def recent_runs(self, limit):
        hot = {path.stem: path for path in scan(self.subdir(RUN_LOCKS_SUBDIR), "*.json")}
        cold = [path for path in scan(self.archive(RUN_LOCKS_SUBDIR), "*.json") if path.stem not in hot]
        total = len(hot) + len(cold)
        paths = list(hot.values())
        if len(paths) < limit:
            paths.extend(nlargest(limit - len(paths), cold, key=lambda p: (p.lstat().st_mtime_ns, p.stem)))
        return total, (self._run_snapshot(p.stem) for p in paths)

    def iter_archived_runs(self):
        """Skip archived copies superseded by a hot transition under the policy lock."""
        for path in sorted(scan(self.archive(RUN_LOCKS_SUBDIR), "*.json")):
            if self.record_path(RUN_LOCKS_SUBDIR, path.stem) == path:
                yield _read_run_with_mtime(path, path.stem)[1]

    def request_path(self, request_id, *, create=False):
        key = sha256(request_id.encode()).hexdigest()
        return self.subdir(REQUESTS_SUBDIR, create=create) / f"{key}.json"

    def index_request(self, request):
        path = self.request_path(request["request_id"], create=True)
        existing = read_json(path)
        if existing is None:
            write_json(path, request)
        elif existing != request:
            raise BbxError("lease", "REQUEST_CONFLICT", request["request_id"])

    def save_run(self, run) -> None:
        write_json(self.subdir(RUN_LOCKS_SUBDIR, create=True) / f"{run['run_id']}.json", run)

    def records(self, name):
        return [record for path in sorted(scan(self.subdir(name), "*.json"))
                if (record := read_json(path)) is not None]

    def iter_records_with_mtime(self, name):
        for path in scan(self.subdir(name), "*.json"):
            if (snapshot := read_json_with_mtime(path)) is not None:
                yield snapshot
