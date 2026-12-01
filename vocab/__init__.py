"""Minimal shared pure-value vocabulary (Branded IDs and domain errors, zero I/O)."""

from .errors import BbxError
from .ids import (
    COMMIT_OID_RE,
    RUN_ID_RE,
    SLICE_ID_RE,
    UUID_RE,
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
    "COMMIT_OID_RE",
    "CommitOid",
    "EventId",
    "RUN_ID_RE",
    "RunId",
    "SLICE_ID_RE",
    "SessionId",
    "SliceId",
    "UUID_RE",
    "parse_branch_ref",
    "parse_commit_oid",
    "parse_run_id",
    "parse_session_id",
    "parse_slice_id",
]
