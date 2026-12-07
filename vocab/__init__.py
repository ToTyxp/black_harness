"""Minimal shared pure-value vocabulary (Branded IDs and domain errors, zero I/O)."""

from .errors import BbxError
from .ids import (
    CHILD_WORKTREES_DIR,
    COMMIT_OID_RE,
    RUN_ID_RE,
    SLICE_ID_RE,
    UUID_RE,
    WORKTREE_ROOT_PREFIX,
    BranchRef,
    CommitOid,
    EventId,
    RunId,
    SessionId,
    SliceId,
    parse_branch_ref,
    parse_commit_oid,
    parse_run_id,
    parse_session_id,
    parse_slice_id,
)

__all__ = [
    "BbxError",
    "BranchRef",
    "CHILD_WORKTREES_DIR",
    "COMMIT_OID_RE",
    "CommitOid",
    "EventId",
    "RUN_ID_RE",
    "RunId",
    "SLICE_ID_RE",
    "SessionId",
    "SliceId",
    "UUID_RE",
    "WORKTREE_ROOT_PREFIX",
    "parse_branch_ref",
    "parse_commit_oid",
    "parse_run_id",
    "parse_session_id",
    "parse_slice_id",
]
