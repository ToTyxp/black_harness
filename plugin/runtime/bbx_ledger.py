#!/usr/bin/env python3
"""BBX V9.0 append-only event JSONL ledger and pure run-state projection.

Frozen interface contract shared by bbx.py, bbx_git.py, and downstream readers.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import threading
from typing import Any, Dict, Iterable, Iterator, List

for source_dir in (Path(__file__).resolve().parents[1], Path(__file__).resolve().parents[1] / "scripts"):
    if str(source_dir) not in sys.path:
        sys.path.insert(0, str(source_dir))

import bbx_schema as schema
from guards.git_fence import normalize_rel_repo_path, validate_scope
from guards.policy import BBX_CONFIG_ROOT

EVENT_TYPES = frozenset({
    "run_created",
    "slice_created",
    "spec_updated",
    "round_started",
    "round_finished",
    "slice_staged",
    "slice_recast",
    "batch_landing_prepared",
    "batch_landed",
    "run_abandoned",
})

LEDGER_SCHEMA_VERSION = "bbx.run.v9"
INSTANCE_ID_RE = re.compile(r"^inst_[0-9a-f]{16}$")
_INTENT_SOURCE_SCHEMA = "bbx.intent_source.v1"
_REVIEW_REF_SCHEMA = "bbx.review_ref.v1"
_RECEIPT_FIELDS = {"worker_state": "state", "summary": "summary", "assumptions": "assumptions"}


class LedgerError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def bbx_dir(repo_dir: str | Path) -> Path:
    common = schema._repo_common_git(str(Path(repo_dir).resolve()))
    if not common:
        raise LedgerError("NOT_GIT_REPO", f"No common Git directory for {repo_dir}")
    return Path(common) / "bbx"


def runs_dir(repo_dir: str | Path) -> Path:
    return bbx_dir(repo_dir) / "runs"


def merges_dir(repo_dir: str | Path) -> Path:
    return bbx_dir(repo_dir) / "merges"


def instances_dir(repo_dir: str | Path) -> Path:
    return bbx_dir(repo_dir) / "instances"


def reviews_dir(repo_dir: str | Path) -> Path:
    return bbx_dir(repo_dir) / "reviews"


def instance_key(target_ref: str) -> str:
    return hashlib.sha256(os.fsencode(target_ref)).hexdigest()[:16]


def instance_path(repo_dir: str | Path, target_ref: str) -> Path:
    return instances_dir(repo_dir) / instance_key(target_ref)


def intent_source_path(repo_dir: str | Path, target_ref: str) -> Path:
    return instance_path(repo_dir, target_ref).with_suffix(".intent.json")


def _metadata_directory(directory: Path, *, create: bool = False, strict: bool = False) -> bool:
    for path in (directory.parent, directory):
        if create:
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                pass
        try:
            if stat.S_ISDIR(path.lstat().st_mode):
                continue
        except FileNotFoundError:
            if not create:
                return False
            raise
        if not create and not strict:
            return False
        raise LedgerError("BAD_LEDGER_PATH", f"Expected a metadata directory at {path}")
    return True


def _require_regular_or_missing(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise LedgerError("BAD_LEDGER_PATH", f"Expected a regular file at {path}")


def _read_metadata(path: Path, *, limit: int = -1) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise
    with os.fdopen(fd, "rb") as stream:
        if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return stream.read(limit)
    return None


def _read_json_record(path: Path) -> dict | None:
    data = _read_metadata(path)
    if data is None:
        return None
    record = json.loads(data)
    if not isinstance(record, dict):
        raise LedgerError("LEDGER_CORRUPT", f"Expected an object in {path}")
    return record


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not schema.MODULE_ID_RE.fullmatch(value) or value in (".", ".."):
        raise LedgerError("BAD_ID", f"Invalid ledger identifier: {value!r}")
    return value


def run_log_path(repo_dir: str | Path, run_id: str) -> Path:
    return runs_dir(repo_dir) / f"{_identifier(run_id)}.jsonl"


@contextmanager
def _file_lock(
    path: Path, *, blocking: bool = True, create: bool = True, dir_fd: int | None = None,
) -> Iterator[None]:
    flags = os.O_CREAT if create else 0
    name = path.name if dir_fd is not None else path
    fd = os.open(name, flags | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f"Lock must be a regular file: {path}")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        if not os.path.samestat(opened, os.stat(name, dir_fd=dir_fd, follow_symlinks=False)):
            raise OSError(f"Lock changed while waiting: {path}")
        yield
    finally:
        os.close(fd)


def _read_instance(path: Path) -> str | None:
    data = _read_metadata(path, limit=len("inst_") + 16 + 2)
    if data is not None:
        value = data.decode("ascii", errors="replace").removesuffix("\n")
        if INSTANCE_ID_RE.fullmatch(value):
            return value
    return None


def read_branch_instance(repo_dir: str | Path, target_ref: str) -> str | None:
    path = instance_path(repo_dir, target_ref)
    return _read_instance(path) if _metadata_directory(path.parent) else None


def ensure_branch_instance(
    repo_dir: str | Path, target_ref: str, *, create_if_missing: bool = True,
) -> str | None:
    path = instance_path(repo_dir, target_ref)
    if not _metadata_directory(path.parent, create=create_if_missing):
        return None
    with _file_lock(path.with_suffix(".lock")):
        current = _read_instance(path)
        if current or not create_if_missing:
            return current
        if os.path.lexists(path):
            raise LedgerError("BAD_LEDGER_PATH", f"Invalid branch instance file at {path}")
        current = f"inst_{secrets.token_hex(8)}"
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(f"{current}\n".encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return current


def _check_instance(target_ref: str, current: str | None, expected: str | None) -> str | None:
    if expected and current != expected:
        raise LedgerError(
            "BRANCH_INSTANCE_MISMATCH", f"{target_ref} has instance {current!r}, expected {expected!r}",
        )
    return current


def verify_branch_instance(
    repo_dir: str | Path, target_ref: str, expected_instance_id: str | None,
) -> str | None:
    return _check_instance(target_ref, read_branch_instance(repo_dir, target_ref), expected_instance_id)


def remove_branch_instance(
    repo_dir: str | Path, target_ref: str, *, expected_instance_id: str | None = None,
) -> bool:
    path = instance_path(repo_dir, target_ref)
    if not _metadata_directory(path.parent):
        return False
    with _file_lock(path.with_suffix(".lock")):
        current = _read_instance(path)
        if current is None or (expected_instance_id is not None and current != expected_instance_id):
            return False
        path.with_suffix(".intent.json").unlink(missing_ok=True)
        path.unlink()
        return True


def _intent_record(path: Path, target_ref: str, instance_id: str) -> dict | None:
    record = _read_json_record(path)
    if (record and record.get("schema") == _INTENT_SOURCE_SCHEMA
            and record.get("target_ref") == target_ref and record.get("instance_id") == instance_id):
        return record
    return None


def write_intent_source(repo_dir: str | Path, target_ref: str, instance_id: str, entry: dict) -> Path:
    instance = instance_path(repo_dir, target_ref)
    path = instance.with_suffix(".intent.json")
    _metadata_directory(path.parent, create=True)
    with _file_lock(instance.with_suffix(".lock")):
        current = _read_instance(instance)
        if current is None or current != instance_id:
            raise LedgerError("BRANCH_INSTANCE_MISMATCH", f"{target_ref} has no matching instance {instance_id!r}")
        _require_regular_or_missing(path)
        previous = _intent_record(path, target_ref, instance_id) or {}
        revision = {key: entry.get(key) for key in ("kind", "ref", "digest", "excerpt")}
        if previous and all(previous.get(key) == revision[key] for key in ("digest", "excerpt")):
            return path
        revision["updated_at"] = entry.get("updated_at") or _utc_now()
        schema._atomic_write_json(str(path), {
            "schema": _INTENT_SOURCE_SCHEMA, "target_ref": target_ref, "instance_id": instance_id,
            **revision, "revisions": [*previous.get("revisions", []), revision],
        })
    return path


def read_intent_source(
    repo_dir: str | Path, target_ref: str, *, expected_instance_id: str | None = None,
) -> dict | None:
    instance = instance_path(repo_dir, target_ref)
    if not _metadata_directory(instance.parent):
        return None
    current = _read_instance(instance)
    if current is None or (expected_instance_id is not None and expected_instance_id != current):
        return None
    return _intent_record(instance.with_suffix(".intent.json"), target_ref, current)


def _slice_lock_path(repo_dir: str | Path, run_id: str, slice_id: str, *, create_config: bool = True) -> Path:
    identity = (bbx_dir(repo_dir), _identifier(run_id), _identifier(slice_id))
    key = hashlib.sha256(b"\0".join(map(os.fsencode, identity))).hexdigest()
    config = schema.get_config_dir() if create_config else (
        os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip() or BBX_CONFIG_ROOT
    )
    return Path(config).expanduser().resolve() / "wt-locks" / f"{key}.lock"


@contextmanager
def slice_lock(repo_dir: str | Path, run_id: str, slice_id: str, *, blocking: bool = False) -> Iterator[None]:
    """Per-slice execution lock (non-blocking by default; raises LedgerError('SLICE_LOCK_BUSY', ...))."""
    path = _slice_lock_path(repo_dir, run_id, slice_id)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink():
        raise LedgerError("BAD_LOCK_PATH", f"Slice lock directory is a symlink: {path.parent}")
    with ExitStack() as stack:
        try:
            stack.enter_context(_file_lock(path, blocking=blocking))
        except BlockingIOError as exc:
            raise LedgerError("SLICE_LOCK_BUSY", f"Slice {slice_id} in run {run_id} is busy") from exc
        yield


_RUN_LOCK_GUARD = threading.Lock()
_HELD_RUN_LOCKS: set[tuple[int, int, int, str]] = set()


@contextmanager
def _run_directory(directory: Path, *, create: bool = False) -> Iterator[int | None]:
    exists = _metadata_directory(directory, strict=True)
    if not exists:
        if not create:
            yield None
            return
        try:
            directory.parent.mkdir(mode=0o700)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent_fd = os.open(directory.parent, flags)
        stack.callback(os.close, parent_fd)
        if not exists:
            try:
                os.mkdir(directory.name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        dir_fd = os.open(directory.name, flags, dir_fd=parent_fd)
        stack.callback(os.close, dir_fd)
        yield dir_fd


@contextmanager
def run_lock(repo_dir: str | Path, run_id: str) -> Iterator[None]:
    """Short-lived, thread-reentrant flock guarding read/repair/append on a run ledger."""
    path = run_log_path(repo_dir, run_id)
    with _run_directory(path.parent, create=True) as dir_fd, _run_lock(path, dir_fd):
        yield


@contextmanager
def _run_lock(path: Path, dir_fd: int) -> Iterator[None]:
    # Serialize first publication of case aliases on case-sensitive volumes, too.
    lock = path.with_name(f"{path.stem.casefold()}.lock")
    directory = os.fstat(dir_fd)
    key = (threading.get_ident(), directory.st_dev, directory.st_ino, lock.name)
    with _RUN_LOCK_GUARD:
        held = key in _HELD_RUN_LOCKS
    if held:
        yield
        return
    with _file_lock(lock, dir_fd=dir_fd):
        with _RUN_LOCK_GUARD:
            _HELD_RUN_LOCKS.add(key)
        try:
            yield
        finally:
            with _RUN_LOCK_GUARD:
                _HELD_RUN_LOCKS.remove(key)


def _event_type(event: Any) -> str:
    kind = event.get("type") if isinstance(event, dict) else None
    if not isinstance(kind, str) or kind not in EVENT_TYPES:
        raise LedgerError("BAD_EVENT", f"Unknown ledger event type: {kind!r}")
    return kind


def _decode_event(line: bytes, line_number: int) -> dict:
    try:
        record = json.loads(line.decode("utf-8"))
        _event_type(record)
    except (ValueError, LedgerError) as exc:
        raise LedgerError("LEDGER_CORRUPT", f"Invalid ledger event on line {line_number}") from exc
    return record


def _validate_run_start(event: dict, run_id: str) -> None:
    if event.get("run_id") != run_id:
        raise LedgerError("RUN_ID_CASE_CONFLICT", f"Run {run_id!r} contains ledger for {event.get('run_id')!r}")
    _apply_event({}, event)


def _read_lines(stream, *, run_id: str | None = None) -> tuple[List[Dict[str, Any]], int]:
    events = []
    end = 0
    for line_number, line in enumerate(stream, start=1):
        if not line.endswith(b"\n"):
            break
        record = _decode_event(line, line_number)
        if line_number == 1 and run_id is not None:
            _validate_run_start(record, run_id)
        end += len(line)
        events.append(record)
    return events, end


@contextmanager
def _open_log(path: Path, *, append: bool = False, create: bool = False, dir_fd: int | None = None):
    flags = os.O_APPEND | os.O_RDWR if append else os.O_RDONLY
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    directory = _run_directory(path.parent, create=create) if dir_fd is None else nullcontext(dir_fd)
    with directory as opened_dir:
        if opened_dir is None:
            raise FileNotFoundError(path)
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=opened_dir)
        with os.fdopen(fd, "a+b" if append else "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise LedgerError("LEDGER_CORRUPT", f"Not a regular run ledger: {path}")
            yield stream


def _serialize_event(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _check_run_log_alias(path: Path, dir_fd: int) -> None:
    expected = path.name.casefold()
    for name in os.listdir(dir_fd):
        if name != path.name and name.casefold() == expected:
            raise LedgerError("RUN_ID_CASE_CONFLICT", f"Run {path.stem!r} conflicts with {name!r}")


def _read_log(path: Path, dir_fd: int) -> tuple[List[Dict[str, Any]], int]:
    try:
        with _open_log(path, dir_fd=dir_fd) as stream:
            events, end = _read_lines(stream, run_id=path.stem)
    except FileNotFoundError:
        events, end = [], 0
    if not events:
        _check_run_log_alias(path, dir_fd)
    return events, end


def append_event(repo_dir: str | Path, run_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """Repair any torn trailing line under run_lock, append one JSONL event with fsync, and return it."""
    kind = _event_type(event)
    if event.get("run_id", run_id) != run_id:
        raise LedgerError("BAD_EVENT", "Event run_id does not match its ledger")
    record = {**event, "run_id": run_id}
    if kind == "run_created" and "ts" not in record:
        record["ts"] = _utc_now()
    serialized = _serialize_event(record)
    path = run_log_path(repo_dir, run_id)
    with _run_directory(path.parent, create=True) as dir_fd, _run_lock(path, dir_fd), ExitStack() as stack:
        try:
            stream = stack.enter_context(_open_log(path, append=True, dir_fd=dir_fd))
        except FileNotFoundError:
            stream, events, end = None, [], 0
        else:
            stream.seek(0)
            events, end = _read_lines(stream, run_id=run_id)
        if not events:
            _check_run_log_alias(path, dir_fd)
        if kind == "run_created" and events:
            raise LedgerError("RUN_ALREADY_CREATED", f"Run {run_id} already exists")
        _apply_event(_project_events(events), record)
        if stream is None:
            stream = stack.enter_context(_open_log(path, append=True, create=True, dir_fd=dir_fd))
        if stream.seek(0, os.SEEK_END) != end:
            stream.truncate(end)
            os.fsync(stream.fileno())
        stream.write(serialized)
        stream.flush()
        os.fsync(stream.fileno())
        if not events:
            os.fsync(dir_fd)
    return record


def read_events(repo_dir: str | Path, run_id: str) -> List[Dict[str, Any]]:
    """Read complete JSONL lines; raise LedgerError('LEDGER_CORRUPT', ...) on mid-file corruption."""
    return _read_run_log(repo_dir, run_id)[0]


def run_log_complete_offset(repo_dir: str | Path, run_id: str) -> int:
    """Return the byte offset after the last complete JSONL event."""
    return _read_run_log(repo_dir, run_id)[1]


def _read_run_log(
    repo_dir: str | Path, run_id: str, *, readonly: bool = False,
) -> tuple[List[Dict[str, Any]], int]:
    path = run_log_path(repo_dir, run_id)
    with _run_directory(path.parent) as dir_fd:
        if dir_fd is None:
            return [], 0
        if readonly:
            return _read_log(path, dir_fd)
        with _run_lock(path, dir_fd):
            return _read_log(path, dir_fd)


def list_run_ids(repo_dir: str | Path) -> List[str]:
    """List runs whose ledger begins with a complete, valid run_created event."""
    directory = runs_dir(repo_dir)
    run_ids = []
    with _run_directory(directory) as dir_fd:
        if dir_fd is None:
            return []
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                if not (entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False)):
                    continue
                path = directory / entry.name
                try:
                    with _open_log(path, dir_fd=dir_fd) as stream:
                        line = stream.readline()
                    if not line.endswith(b"\n"):
                        continue
                    _validate_run_start(_decode_event(line, 1), path.stem)
                except (FileNotFoundError, LedgerError):
                    continue
                run_ids.append(path.stem)
    return sorted(run_ids)


def _created_run(event: dict) -> dict:
    planned = event.get("planned_slices")
    if not isinstance(planned, list) or any(not isinstance(item, str) for item in planned):
        raise LedgerError("BAD_EVENT", "run_created requires a list of planned slice IDs")
    if len(set(map(_identifier, planned))) != len(planned):
        raise LedgerError("BAD_EVENT", "Planned slice IDs must be unique")
    return {
        "schema": LEDGER_SCHEMA_VERSION, "run_id": _identifier(event.get("run_id")),
        "target_ref": event["target_ref"], "base_sha": event["base_sha"], "goal": event.get("goal", ""),
        "ts": event.get("ts"), "instance_id": event.get("instance_id"),
        "planned_slices": planned, "abandoned": False, "pending_landing": None,
        "landed": None, "slices": {},
    }


def _clear_staged(slice_state: dict) -> None:
    slice_state.update(staged_oid=None, staged_round_id=None, touched_paths=[])


def _decoded_receipt(receipt):
    if isinstance(receipt, str):
        try:
            return json.loads(receipt)
        except ValueError:
            pass
    return receipt


def _receipt_fields(receipt):
    payload = _decoded_receipt(receipt)
    if not isinstance(payload, dict):
        return {}
    return {field: payload[key] for field, key in _RECEIPT_FIELDS.items() if key in payload}


def _merge_round_finish(started, finished):
    started.update((key, value) for key, value in finished.items() if key != "type")
    turn = started.get("turn")
    derived = _receipt_fields(started.get("worker_receipt"))
    if isinstance(turn, dict):
        turn = turn.copy()
        started["turn"] = turn
        derived.update((key, turn[key]) for key in _RECEIPT_FIELDS if key in turn)
    for key, value in derived.items():
        if key not in started:
            started[key] = value.copy() if isinstance(value, list) else value
    if isinstance(turn, dict):
        for key in (_RECEIPT_FIELDS.keys() & started.keys()) - turn.keys():
            value = started[key]
            turn[key] = value.copy() if isinstance(value, list) else value


def _apply_slice_event(run: dict, kind: str, event: dict) -> None:
    slice_id = _identifier(event.get("slice_id"))
    slices = run["slices"]
    if kind == "slice_created":
        if slice_id in slices or slice_id not in run["planned_slices"]:
            raise LedgerError("BAD_EVENT", f"Unexpected or duplicate slice creation: {slice_id}")
        slices[slice_id] = {
            "slice_id": slice_id, "wt_real": event["wt_real"], "backend": event.get("backend", "codex"),
            "spec_version": event.get("spec_version", 1), "spec": event.get("spec", {}),
            "session_id": event.get("session_id"), "head_sha": event.get("head_sha", run["base_sha"]),
            "staged_oid": None, "staged_round_id": None, "touched_paths": [], "active_round_id": None,
            "compaction_extensions": 0, "rounds": [],
        }
        return
    if slice_id not in slices:
        raise LedgerError("BAD_EVENT", f"Slice {slice_id} has not been created")
    state = slices[slice_id]
    if kind == "spec_updated":
        state.update(spec=event["spec"], spec_version=event.get("spec_version", state["spec_version"] + 1))
        _clear_staged(state)
    elif kind == "round_started":
        round_id = _identifier(event.get("round_id"))
        if state["active_round_id"] is not None or any(row["round_id"] == round_id for row in state["rounds"]):
            raise LedgerError("BAD_EVENT", f"Cannot start round {round_id} for slice {slice_id}")
        state["rounds"].append(event.copy())
        state["active_round_id"] = round_id
        backend = event.get("backend")
        if backend is None:
            backend = state["backend"]
        if backend != state["backend"] or "session_id" in event or event.get("continuation") is False:
            state.update(backend=backend, session_id=event.get("session_id"))
    elif kind == "round_finished":
        round_id = _identifier(event.get("round_id"))
        if state["active_round_id"] != round_id:
            raise LedgerError("BAD_EVENT", f"Round {round_id} is not active for slice {slice_id}")
        _merge_round_finish(state["rounds"][-1], event)
        state["active_round_id"] = None
        head = event.get("head_sha")
        if isinstance(head, str) and head and head != state["head_sha"]:
            _clear_staged(state)
            state["head_sha"] = head
        state.update((key, event[key]) for key in ("backend", "session_id", "compaction_extensions")
                     if event.get(key) is not None)
    elif kind == "slice_staged":
        state.update(
            staged_oid=event["staged_oid"] if "staged_oid" in event else event["pinned_oid"],
            staged_round_id=event.get("staged_round_id", event.get("round_id")),
            touched_paths=event["touched_paths"],
        )
    elif kind == "slice_recast":
        _clear_staged(state)
        state.update(head_sha=event.get("head_sha", run["base_sha"]), session_id=None,
                     active_round_id=None, compaction_extensions=0)
        if "wt_real" in event:
            state["wt_real"] = event["wt_real"]


def _apply_event(run: dict, event: dict) -> Dict[str, Any]:
    kind = _event_type(event)
    try:
        if kind == "run_created" and not run:
            return _created_run(event)
        if not run or kind == "run_created" or event.get("run_id", run["run_id"]) != run["run_id"]:
            raise LedgerError("BAD_EVENT", "Events must follow exactly one matching run_created")
        if kind == "run_abandoned":
            run["abandoned"] = True
        elif kind == "batch_landing_prepared":
            run["pending_landing"] = event
        elif kind == "batch_landed":
            run["landed"] = event
            run["pending_landing"] = None
        else:
            _apply_slice_event(run, kind, event)
    except KeyError as exc:
        raise LedgerError("BAD_EVENT", f"{kind} is missing field {exc.args[0]}") from exc
    return run


def _project_events(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Keep event payloads shared during validation. Only projection-owned containers are mutated.
    run: Dict[str, Any] = {}
    for event in events:
        run = _apply_event(run, event)
    return run


def project_run(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pure fold of ordered run events into current run + slices state.

    Returned shape:
    {
      "schema": "bbx.run.v9",
      "run_id": str,
      "target_ref": str,
      "base_sha": str,
      "goal": str,
      "ts": str | None,
      "instance_id": str | None,
      "planned_slices": [str, ...],
      "abandoned": bool,
      "pending_landing": dict | None,
      "landed": dict | None,
      "slices": {
        slice_id: {
          "slice_id": str,
          "wt_real": str,
          "backend": str,
          "spec_version": int,
          "spec": dict,
          "session_id": str | None,
          "head_sha": str,
          "staged_oid": str | None,
          "staged_round_id": str | None,
          "touched_paths": [str, ...],
          "active_round_id": str | None,
          "compaction_extensions": int,
          "rounds": [dict, ...],
        }
      }
    }
    """
    return deepcopy(_project_events(events))


def load_run_state(repo_dir: str | Path, run_id: str, *, readonly: bool = False) -> Dict[str, Any]:
    """Fold complete events, optionally without taking a lock or creating metadata."""
    events, _ = _read_run_log(repo_dir, run_id, readonly=readonly)
    if not events:
        raise LedgerError("RUN_NOT_FOUND", f"No run ledger for {run_id}")
    return _project_events(events)


def matches_locked_slice(repo_dir: str | Path, run_id: str, slice_id: str, wt_real: str) -> bool:
    """Check a worktree binding from complete events without locks or metadata writes."""
    try:
        state = load_run_state(repo_dir, run_id, readonly=True)
        return state["run_id"] == run_id and state["slices"][slice_id]["wt_real"] == wt_real
    except (OSError, RuntimeError, KeyError, LedgerError):
        return False


def validate_slice_spec(spec: Any, *, require_runnable: bool = False) -> tuple[Dict[str, Any], List[str]]:
    """Validate and project allowlisted semantic spec keys.

    Keys: intent, objective (optional), scope, verify_cmd, context_refs,
          disambiguation, tradeoff_bias, acceptance (optional list[str]).
    Returns (normalized_spec, missing_fields).
    """
    if not isinstance(spec, dict):
        raise LedgerError("BAD_SLICE_SPEC", "Slice spec must be a JSON object")
    required = ("intent", "scope", "verify_cmd")
    optional = ("objective", "context_refs", "disambiguation", "tradeoff_bias", "acceptance")
    normalized = {key: deepcopy(spec[key]) for key in required if key in spec}
    normalized.update((key, deepcopy(spec[key])) for key in optional if spec.get(key) is not None)
    for key in ("intent", "objective", "verify_cmd", "disambiguation", "tradeoff_bias"):
        if key in normalized:
            if not isinstance(normalized[key], str):
                raise LedgerError("BAD_SLICE_SPEC", f"{key} must be a string")
            normalized[key] = normalized[key].strip()
    for key in ("context_refs", "acceptance"):
        if key in normalized and (
            not isinstance(normalized[key], list)
            or any(not isinstance(item, str) or not item.strip() for item in normalized[key])
        ):
            raise LedgerError("BAD_SLICE_SPEC", f"{key} must be a list of non-empty strings")
    if "scope" in normalized and not isinstance(normalized["scope"], dict):
        raise LedgerError("BAD_SLICE_SPEC", "scope must be a JSON object")
    if normalized.get("scope") == {}:
        del normalized["scope"]
    try:
        if "context_refs" in normalized:
            normalized["context_refs"] = [normalize_rel_repo_path(path) for path in normalized["context_refs"]]
        if "scope" in normalized:
            validate_scope(normalized["scope"])
    except schema.SchemaError as exc:
        raise LedgerError("BAD_SLICE_SPEC", exc.message) from exc
    missing = [key for key in required if not normalized.get(key)]
    if require_runnable and missing:
        raise LedgerError("SLICE_SPEC_INCOMPLETE", f"Missing slice spec fields: {', '.join(missing)}")
    return normalized, missing


def write_review_record(repo_dir: str | Path, record: dict) -> Path:
    review_id = _identifier(record.get("review_id"))
    path = reviews_dir(repo_dir) / f"{review_id}.json"
    _metadata_directory(path.parent, create=True)
    _require_regular_or_missing(path)
    schema._atomic_write_json(str(path), {**record, "schema": _REVIEW_REF_SCHEMA})
    return path


def _read_records(directory: Path) -> Iterator[dict]:
    if _metadata_directory(directory):
        for path in sorted(directory.glob("*.json")):
            record = _read_json_record(path)
            if record is not None:
                yield record


def read_review_records(
    repo_dir: str | Path, *, target_ref: str | None = None, instance_id: str | None = None,
) -> List[Dict[str, Any]]:
    return [
        record for record in _read_records(reviews_dir(repo_dir))
        if record.get("schema") == _REVIEW_REF_SCHEMA
        and (target_ref is None or record.get("target_ref") == target_ref)
        and (instance_id is None or record.get("instance_id") == instance_id)
    ]


def _run_entry_order(entry: dict) -> tuple:
    value = str(entry["created_at"] or "")
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return (1, value, entry["run_id"])
    return (0, timestamp.replace(tzinfo=timestamp.tzinfo or timezone.utc), entry["run_id"])


def _merge_run_entries(entries: Iterable[dict]) -> List[dict]:
    by_id: Dict[str, dict] = {}
    for entry in entries:
        run_id = _identifier(entry["run_id"])
        previous = by_id.get(run_id, {})
        by_id[run_id] = {
            "run_id": run_id,
            "created_at": previous.get("created_at") or entry.get("created_at"),
            "ledger_offset": max(previous.get("ledger_offset", 0), entry.get("ledger_offset") or 0),
            "has_merged_evidence": bool(previous.get("has_merged_evidence") or entry.get("has_merged_evidence")),
        }
    return sorted(by_id.values(), key=_run_entry_order)


def _ordered_merge_runs(entries: Iterable[dict], run_ids: Iterable[str]) -> List[str]:
    return list(dict.fromkeys([*(entry["run_id"] for entry in entries), *run_ids]))


def write_merge_record(
    repo_dir: str | Path,
    *,
    verified_sha: str,
    target_ref: str,
    main_before: str,
    main_after: str,
    run_ids: Iterable[str] = (),
    run_entries: Iterable[dict] | None = None,
    instance_id: str | None = None,
    merged_at: str | None = None,
    intent_source: dict | None = None,
    reviews: Iterable[Any] | None = None,
    canonical_order: bool = False,
) -> Path:
    """Atomically upsert a merge, optionally ordering runs by entry and reviews by snapshot."""
    if not schema.HEX40_RE.fullmatch(verified_sha):
        raise LedgerError("BAD_SHA", f"Invalid verified SHA: {verified_sha!r}")
    path = merges_dir(repo_dir) / f"{verified_sha}.json"
    _metadata_directory(path.parent, create=True)
    with _file_lock(path.with_suffix(".lock")):
        _require_regular_or_missing(path)
        existing = _read_json_record(path) or {}
        previous_instance = existing.get("instance_id")
        if existing and (
            (existing["target_ref"], existing["main_after"]) != (target_ref, main_after)
            or (previous_instance is not None and instance_id is not None and previous_instance != instance_id)
        ):
            raise LedgerError("MERGE_RECORD_CONFLICT", f"Conflicting merge record for {verified_sha}")
        entries = _merge_run_entries([*existing.get("run_entries", []), *(run_entries or ())])
        runs = list(dict.fromkeys([
            *existing.get("runs", existing.get("run_ids", [])), *map(_identifier, run_ids),
        ]))
        previous_reviews = existing.get("reviews", [])
        snapshot_reviews = list(reviews or ())
        if canonical_order:
            runs = _ordered_merge_runs(entries, runs)
            review_order = [*snapshot_reviews, *previous_reviews]
        else:
            review_order = [*previous_reviews, *snapshot_reviews]
        all_reviews = []
        for review in review_order:
            if review not in all_reviews:
                all_reviews.append(review)
        schema._atomic_write_json(str(path), {
            "schema": "bbx.merge.v2",
            "verified_sha": verified_sha, "target_ref": target_ref,
            "main_before": existing.get("main_before", main_before), "main_after": main_after,
            "instance_id": previous_instance if instance_id is None else instance_id,
            "merged_at": existing.get("merged_at") or merged_at or _utc_now(),
            "intent_source": existing.get("intent_source") if intent_source is None else intent_source,
            "runs": runs, "run_entries": entries, "reviews": all_reviews,
        })
    return path


def read_merge_records(repo_dir: str | Path) -> List[Dict[str, Any]]:
    return list(_read_records(merges_dir(repo_dir)))
