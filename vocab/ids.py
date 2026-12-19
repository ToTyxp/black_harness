"""Cross-box branded identifiers and pure syntactic validators (stdlib only, zero I/O)."""

from __future__ import annotations

import re
from typing import NewType

from .errors import BbxError

RunId = NewType("RunId", str)
SliceId = NewType("SliceId", str)
CommitOid = NewType("CommitOid", str)
EventId = NewType("EventId", str)
BranchRef = NewType("BranchRef", str)

HEADS_PREFIX = "refs/heads/"
MAIN_REF = BranchRef(HEADS_PREFIX + "main")
DELEGATION_BRANCH_SEP = "--dep-"

WORKTREE_ROOT_PREFIX = ".bbx-worktrees-"
CHILD_WORKTREES_DIR = "children"

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SLICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
COMMIT_OID_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_SAFE_REF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def _check_identifier(raw: object, *, kind: str, pattern: re.Pattern[str], phase: str = "vocab") -> str:
    if not isinstance(raw, str) or not pattern.fullmatch(raw) or ".." in raw or raw.endswith(".lock"):
        raise BbxError(phase, f"BAD_{kind.upper()}", f"Invalid {kind}: {raw!r}")
    return raw


def parse_run_id(raw: object, *, phase: str = "vocab") -> RunId:
    value = _check_identifier(raw, kind="run_id", pattern=RUN_ID_RE, phase=phase)
    if value.casefold() == CHILD_WORKTREES_DIR:
        raise BbxError(phase, "BAD_RUN_ID", "Run ID collides with the managed children directory")
    return RunId(value)


def parse_slice_id(raw: object, *, phase: str = "vocab") -> SliceId:
    return SliceId(_check_identifier(raw, kind="slice_id", pattern=SLICE_ID_RE, phase=phase))


def parse_commit_oid(raw: object, *, phase: str = "vocab") -> CommitOid:
    if not isinstance(raw, str) or not COMMIT_OID_RE.fullmatch(raw):
        raise BbxError(phase, "BAD_COMMIT_OID", f"Invalid commit OID: {raw!r}")
    return CommitOid(raw.lower())


def short_branch_name(ref: str) -> str:
    return ref.removeprefix(HEADS_PREFIX)


def is_ordinary_branch(ref: str) -> bool:
    """Syntactic reservation, independent of branch existence."""
    return DELEGATION_BRANCH_SEP not in short_branch_name(ref).casefold()


def parse_ordinary_branch_ref(raw: object, *, phase: str = "vocab") -> BranchRef:
    ref = parse_branch_ref(raw, phase=phase)
    if not is_ordinary_branch(ref):
        raise BbxError(phase, "BAD_BRANCH", f"Reserved delegation branch: {raw!r}")
    return ref


def parse_branch_ref(raw: object, *, forbid_main: bool = True, phase: str = "vocab") -> BranchRef:
    if not isinstance(raw, str) or not raw.strip():
        raise BbxError(phase, "BAD_BRANCH", f"Invalid branch name: {raw!r}")
    short = short_branch_name(raw)
    if forbid_main and short.casefold() == "main":
        raise BbxError(phase, "MAIN_BRANCH_DENY", "Target branch must not be main")
    if (
        not short
        or short == "HEAD"
        or short.startswith(("-", "/", "refs/"))
        or short.endswith(("/", ".lock", "."))
        or ".." in short
        or "//" in short
        or "@{" in short
        or any(not _SAFE_REF_SEGMENT_RE.fullmatch(part) or part.endswith(".lock") for part in short.split("/"))
    ):
        raise BbxError(phase, "BAD_BRANCH", f"Invalid branch name: {raw!r}")
    return BranchRef(HEADS_PREFIX + short)
