#!/usr/bin/env python3
"""BBX V9.0 append-only event JSONL ledger and pure run-state projection.

Frozen interface contract shared by bbx.py, bbx_git.py, and downstream readers.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
from typing import Any, Dict, Iterator, List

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
_ROUND_START_FIELDS = ("spec", "spec_version", "expected_head_sha")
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


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not schema.MODULE_ID_RE.fullmatch(value) or value in (".", ".."):
        raise LedgerError("BAD_ID", f"Invalid ledger identifier: {value!r}")
    return value


def run_log_path(repo_dir: str | Path, run_id: str) -> Path:
    return runs_dir(repo_dir) / f"{_identifier(run_id)}.jsonl"


@contextmanager
def _file_lock(path: Path, *, blocking: bool = True, create: bool = True) -> Iterator[None]:
    flags = os.O_CREAT if create else 0
    fd = os.open(path, flags | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f"Lock must be a regular file: {path}")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        if not os.path.samestat(opened, path.lstat()):
            raise OSError(f"Lock changed while waiting: {path}")
        yield
    finally:
        os.close(fd)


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
_HELD_RUN_LOCKS: Dict[tuple[int, str], int] = {}


@contextmanager
def run_lock(repo_dir: str | Path, run_id: str) -> Iterator[None]:
    """Short-lived exclusive flock guarding read/repair/append on <run_id>.jsonl (thread-reentrant)."""
    path = run_log_path(repo_dir, run_id).with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = (threading.get_ident(), str(path.resolve()))
    with _RUN_LOCK_GUARD:
        depth = _HELD_RUN_LOCKS.get(key, 0)
        if depth > 0:
            _HELD_RUN_LOCKS[key] = depth + 1
    if depth > 0:
        try:
            yield
        finally:
            with _RUN_LOCK_GUARD:
                _HELD_RUN_LOCKS[key] -= 1
                if _HELD_RUN_LOCKS[key] <= 0:
                    _HELD_RUN_LOCKS.pop(key, None)
        return
    with _file_lock(path):
        with _RUN_LOCK_GUARD:
            _HELD_RUN_LOCKS[key] = 1
        try:
            yield
        finally:
            with _RUN_LOCK_GUARD:
                _HELD_RUN_LOCKS.pop(key, None)


def _event_type(event: Any) -> str:
    kind = event.get("type") if isinstance(event, dict) else None
    if not isinstance(kind, str) or kind not in EVENT_TYPES:
        raise LedgerError("BAD_EVENT", f"Unknown ledger event type: {kind!r}")
    return kind


def _read_lines(stream) -> tuple[List[Dict[str, Any]], int]:
    events = []
    end = 0
    for line_number, line in enumerate(stream, start=1):
        if not line.endswith(b"\n"):
            break
        try:
            record = json.loads(line.decode("utf-8"))
            _event_type(record)
        except (ValueError, LedgerError) as exc:
            raise LedgerError("LEDGER_CORRUPT", f"Invalid ledger event on line {line_number}") from exc
        end += len(line)
        events.append(record)
    return events, end


@contextmanager
def _open_log(path: Path, *, append: bool = False):
    flags = os.O_CREAT | os.O_APPEND | os.O_RDWR if append else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a+b" if append else "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise LedgerError("LEDGER_CORRUPT", f"Not a regular run ledger: {path}")
        yield stream


def _serialize_event(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def append_event(repo_dir: str | Path, run_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """Repair any torn trailing line under run_lock, append one JSONL event with fsync, and return it."""
    kind = _event_type(event)
    if event.get("run_id", run_id) != run_id:
        raise LedgerError("BAD_EVENT", "Event run_id does not match its ledger")
    record = {**event, "run_id": run_id}
    serialized = None if kind == "round_finished" else _serialize_event(record)
    path = run_log_path(repo_dir, run_id)
    with run_lock(repo_dir, run_id):
        created = not path.exists()
        with _open_log(path, append=True) as stream:
            stream.seek(0)
            events, end = _read_lines(stream)
            if kind == "run_created" and events:
                raise LedgerError("RUN_ALREADY_CREATED", f"Run {run_id} already exists")
            _apply_event(_project_events(events), record, compact_finish=True)
            if serialized is None:
                serialized = _serialize_event(record)
            if stream.seek(0, os.SEEK_END) != end:
                stream.truncate(end)
                os.fsync(stream.fileno())
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        if created:
            dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    return record


def read_events(repo_dir: str | Path, run_id: str) -> List[Dict[str, Any]]:
    """Read complete JSONL lines; raise LedgerError('LEDGER_CORRUPT', ...) on mid-file corruption."""
    path = run_log_path(repo_dir, run_id)
    with run_lock(repo_dir, run_id):
        try:
            with _open_log(path) as stream:
                return _read_lines(stream)[0]
        except FileNotFoundError:
            return []


def list_run_ids(repo_dir: str | Path) -> List[str]:
    return sorted(path.stem for path in runs_dir(repo_dir).glob("*.jsonl") if path.is_file() and not path.is_symlink())


def _created_run(event: dict) -> dict:
    planned = event.get("planned_slices")
    if not isinstance(planned, list) or any(not isinstance(item, str) for item in planned):
        raise LedgerError("BAD_EVENT", "run_created requires a list of planned slice IDs")
    if len(set(map(_identifier, planned))) != len(planned):
        raise LedgerError("BAD_EVENT", "Planned slice IDs must be unique")
    return {
        "schema": LEDGER_SCHEMA_VERSION, "run_id": _identifier(event.get("run_id")),
        "target_ref": event["target_ref"], "base_sha": event["base_sha"], "goal": event.get("goal", ""),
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


def _compact_round_finish(record, started):
    for key in _ROUND_START_FIELDS:
        if key in record and key in started and record[key] == started[key]:
            del record[key]
    expanded = [record]
    if isinstance(record.get("turn"), dict):
        record["turn"] = record["turn"].copy()
        expanded.append(record["turn"])
    for fields in expanded:
        raw = fields.get("raw_text")
        if isinstance(raw, str):
            if raw and record.get("worker_receipt") is None:
                record["worker_receipt"] = raw
            if not raw or _decoded_receipt(raw) == _decoded_receipt(record.get("worker_receipt")):
                del fields["raw_text"]
    for key, value in _receipt_fields(record.get("worker_receipt")).items():
        if all(fields.get(key, value) == value for fields in expanded):
            for fields in expanded:
                fields.pop(key, None)


def _merge_round_finish(started, finished):
    started.update((key, value) for key, value in finished.items() if key != "type")
    turn = started.get("turn")
    derived = _receipt_fields(started.get("worker_receipt"))
    if isinstance(turn, dict):
        turn = turn.copy()
        started["turn"] = turn
        derived.update((key, turn[key]) for key in _RECEIPT_FIELDS if key in turn)
    for key, value in derived.items():
        started.setdefault(key, value)
    if isinstance(turn, dict):
        for key in _RECEIPT_FIELDS.keys() & started.keys():
            turn.setdefault(key, started[key])


def _apply_slice_event(run: dict, kind: str, event: dict, *, compact_finish: bool) -> None:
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
        if event.get("backend") is not None:
            state["backend"] = event["backend"]
    elif kind == "round_finished":
        round_id = _identifier(event.get("round_id"))
        if state["active_round_id"] != round_id:
            raise LedgerError("BAD_EVENT", f"Round {round_id} is not active for slice {slice_id}")
        started = state["rounds"][-1]
        if compact_finish:
            _compact_round_finish(event, started)
        _merge_round_finish(started, event)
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


def _apply_event(run: dict, event: dict, *, compact_finish: bool = False) -> Dict[str, Any]:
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
            _apply_slice_event(run, kind, event, compact_finish=compact_finish)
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


def load_run_state(repo_dir: str | Path, run_id: str) -> Dict[str, Any]:
    """Read and fold current run state under short run_lock."""
    with run_lock(repo_dir, run_id):
        try:
            with _open_log(run_log_path(repo_dir, run_id)) as stream:
                events = _read_lines(stream)[0]
        except FileNotFoundError:
            events = []
        if not events:
            raise LedgerError("RUN_NOT_FOUND", f"No run ledger for {run_id}")
        return _project_events(events)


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


def write_merge_record(
    repo_dir: str | Path,
    *,
    verified_sha: str,
    target_ref: str,
    main_before: str,
    main_after: str,
    run_ids: List[str],
) -> Path:
    """Atomically record one child-to-main merge keyed by verified_sha."""
    if not schema.HEX40_RE.fullmatch(verified_sha):
        raise LedgerError("BAD_SHA", f"Invalid verified SHA: {verified_sha!r}")
    path = merges_dir(repo_dir) / f"{verified_sha}.json"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _file_lock(path.with_suffix(".lock")):
        existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if existing and (existing["target_ref"], existing["main_after"]) != (target_ref, main_after):
            raise LedgerError("MERGE_RECORD_CONFLICT", f"Conflicting merge record for {verified_sha}")
        schema._atomic_write_json(str(path), {
            "verified_sha": verified_sha, "target_ref": target_ref,
            "main_before": existing.get("main_before", main_before), "main_after": main_after,
            "runs": list(dict.fromkeys([*existing.get("runs", []), *map(_identifier, run_ids)])),
        })
    return path


def read_merge_records(repo_dir: str | Path) -> List[Dict[str, Any]]:
    return [json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(merges_dir(repo_dir).glob("*.json")) if not path.is_symlink()]
