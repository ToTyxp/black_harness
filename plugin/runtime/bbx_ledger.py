#!/usr/bin/env python3
"""BBX V9.0 append-only event JSONL ledger and pure run-state projection.

Frozen interface contract shared by bbx.py, bbx_git.py, and downstream readers.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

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


class LedgerError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def bbx_dir(repo_dir: str | Path) -> Path:
    raise NotImplementedError


def runs_dir(repo_dir: str | Path) -> Path:
    raise NotImplementedError


def merges_dir(repo_dir: str | Path) -> Path:
    raise NotImplementedError


def run_log_path(repo_dir: str | Path, run_id: str) -> Path:
    raise NotImplementedError


@contextmanager
def slice_lock(repo_dir: str | Path, run_id: str, slice_id: str, *, blocking: bool = False) -> Iterator[None]:
    """Per-slice execution lock (non-blocking by default; raises LedgerError('SLICE_LOCK_BUSY', ...))."""
    raise NotImplementedError
    yield


@contextmanager
def run_lock(repo_dir: str | Path, run_id: str) -> Iterator[None]:
    """Short-lived exclusive flock guarding read/repair/append on <run_id>.jsonl."""
    raise NotImplementedError
    yield


def append_event(repo_dir: str | Path, run_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """Repair any torn trailing line under run_lock, append one JSONL event with fsync, and return it."""
    raise NotImplementedError


def read_events(repo_dir: str | Path, run_id: str) -> List[Dict[str, Any]]:
    """Read complete JSONL lines; raise LedgerError('LEDGER_CORRUPT', ...) on mid-file corruption."""
    raise NotImplementedError


def list_run_ids(repo_dir: str | Path) -> List[str]:
    raise NotImplementedError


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
    raise NotImplementedError


def load_run_state(repo_dir: str | Path, run_id: str) -> Dict[str, Any]:
    """Read and fold current run state under short run_lock."""
    raise NotImplementedError


def validate_slice_spec(spec: Any, *, require_runnable: bool = False) -> tuple[Dict[str, Any], List[str]]:
    """Validate and project allowlisted semantic spec keys.

    Keys: intent, objective (optional), scope, verify_cmd, context_refs,
          disambiguation, tradeoff_bias, acceptance (optional list[str]).
    Returns (normalized_spec, missing_fields).
    """
    raise NotImplementedError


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
    raise NotImplementedError


def read_merge_records(repo_dir: str | Path) -> List[Dict[str, Any]]:
    raise NotImplementedError
