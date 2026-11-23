#!/usr/bin/env python3
"""BBX V9.0 Git isolation, APFS CoW clones, Seatbelt sandboxed verification, and linear replay.

Frozen interface contract shared by bbx.py, bbx_ledger.py, and V9 tests.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

STAGED_REF_PREFIX = "refs/bbx/v9/staged"
IMPORTED_REF_PREFIX = "refs/bbx/v9/imported"
RECAST_REF_PREFIX = "refs/bbx/v9/recast"


def staged_ref(run_id: str, slice_id: str) -> str:
    return f"{STAGED_REF_PREFIX}/{run_id}/{slice_id}"


def imported_ref(run_id: str, slice_id: str) -> str:
    return f"{IMPORTED_REF_PREFIX}/{run_id}/{slice_id}"


def branch_ref(repo: Path, branch: str) -> str:
    raise NotImplementedError


def child_create(repo: Path, branch: str) -> Dict[str, Any]:
    """Create or reuse isolated child worktree on feat/*; returns {child_wt, branch, target_ref, base_sha}."""
    raise NotImplementedError


def create_slice_clone(
    repo: Path,
    *,
    run_id: str,
    slice_id: str,
    base_sha: str,
    target_ref: str,
    scope: Optional[Dict[str, Any]] = None,
) -> Path:
    """Create isolated slice clone with APFS CoW step-repo.git and hooks; returns wt_real Path."""
    raise NotImplementedError


def update_step_round_config(
    wt: Path,
    *,
    run_id: str,
    slice_id: str,
    round_id: str,
    scope: Dict[str, Any],
) -> None:
    """Write active round metadata into step-repo.git/config and atomically sync .task-tmp/scope.json."""
    raise NotImplementedError


@contextmanager
def locked_step_repo(wt: Path, *, blocking: bool = True) -> Iterator[Path]:
    """Short-lived exclusive flock over <wt>/.task-tmp/step-repo.git."""
    raise NotImplementedError
    yield Path()


def step_tip(step_git: Path) -> str:
    raise NotImplementedError


def check_clean_against_step_tip(wt: Path, step_git: Path) -> List[str]:
    """Verify no uncommitted tracked or untracked source changes exist relative to step_tip."""
    raise NotImplementedError


def import_and_audit_round(
    repo: Path,
    wt: Path,
    *,
    run_id: str,
    slice_id: str,
    round_id: str,
    base_sha: str,
    expected_head_sha: str,
    scope: Dict[str, Any],
    allow_zero_delta: bool = False,
) -> Dict[str, Any]:
    """Import step commits, verify trailers on expected_head..tip, full-chain git_fence (incl. 2 MiB), and clean tree.

    Returns {ok, pinned_oid, delta_commits, full_commits, touched_paths, violations, dirty_paths, smell_warnings}.
    """
    raise NotImplementedError


def salvage_step_commits(
    repo: Path,
    wt: Path,
    *,
    run_id: str,
    slice_id: str,
    round_id: str,
    base_sha: str,
    expected_head_sha: str,
    scope: Dict[str, Any],
) -> Dict[str, Any]:
    """Safely audit and import valid committed progress after turn interruption.

    Returns {salvaged_count, previous_head_sha, salvaged_head_sha, rejected_reason}.
    """
    raise NotImplementedError


def run_verified_sandbox_cmd(
    repo: Path,
    *,
    pinned_oid: str,
    verify_cmd: str,
    timeout_sec: int = 600,
) -> Dict[str, Any]:
    """Check out pinned_oid cleanly read-only and execute verify_cmd inside macOS sandbox-exec Seatbelt.

    Denies host credentials & BBX internal roots, denies network, mounts checkout read-only with private writable TMPDIR,
    and detects vacuous 0-test runs (e.g. unittest collecting 0 tests with rc=0).
    Returns {ok, exit_code, vacuous, command, output_tail, reason}.
    """
    raise NotImplementedError


def pin_staged_ref(repo: Path, run_id: str, slice_id: str, pinned_oid: str) -> str:
    """Update refs/bbx/v9/staged/<run_id>/<slice_id> to pinned_oid and delete obsolete imported ref."""
    raise NotImplementedError


def remove_clone(repo: Path, wt: Path) -> None:
    """Safely remove managed worker clone directory."""
    raise NotImplementedError


def recast_slice_clone(repo: Path, wt: Path, *, slice_id: str, base_sha: str) -> str:
    """Archive old step tip, reset clone cleanly to base_sha while preserving recast-notes.md & scope.json."""
    raise NotImplementedError


def prepare_and_replay_batch(
    repo: Path,
    *,
    run_id: str,
    target_ref: str,
    base_sha: str,
    slices: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Check cross-slice path/case-fold/dir-file conflicts and replay commits onto target_ref.

    Each slice item provides {slice_id, staged_oid, commits, touched_paths}.
    Returns {current_tip, landed_oid, commit_map: [{slice_id, source_oid, landed_oid}], slice_heads: {slice_id: oid}}.
    """
    raise NotImplementedError


def advance_target_branch(repo: Path, target_ref: str, expected_old: str, new_tip: str) -> None:
    """CAS-advance target_ref and fast-forward its checked-out child worktree cleanly."""
    raise NotImplementedError


def merge_child_to_main(repo: Path, branch: str, verified_sha: str, *, cleanup: bool = False) -> Dict[str, Any]:
    """Pure fast-forward merge of verified_sha on feat/* into main; returns {main_before, main_after, target_ref}."""
    raise NotImplementedError


def review_tracked_snapshot(repo: Path) -> Tuple[str, str]:
    """Return lightweight (git status --porcelain --untracked-files=normal, git diff --stat) snapshot."""
    raise NotImplementedError


def gc_repo(repo: Path, *, apply: bool = False) -> Dict[str, Any]:
    """Inventory (and optionally prune with --apply) idle, clean, safely reachable V9 clones and refs."""
    raise NotImplementedError
