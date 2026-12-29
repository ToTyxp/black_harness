"""Authenticate host transcripts and parse branch lock headers."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat

from contracts.ports.guard_contract import HostToolRequest, SessionIdentity, SubagentLock
from contracts.primitives.json_strict import loads_strict
from vocab import BbxError
from vocab.ids import (
    DELEGATION_BRANCH_SEP, is_ordinary_branch, parse_branch_ref, parse_ordinary_branch_ref, short_branch_name,
)

from .defaults import TRANSCRIPT_MAX_LINES, TRANSCRIPT_MAX_RECORD_BYTES
from .policy import normalize_protected_globs, path_forms


_QUOTED = re.compile(r"""(?:"[^"\r\n]+"|'[^'\r\n]+')""")
_LOCK_PATH = rf"""(?:{_QUOTED.pattern}|[^\s\]"']+)"""
_LOCK_PREFIX = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>squad_lead|deputy)"
    rf"\s+branch=(?P<branch>{_LOCK_PATH})"
    rf"(?:\s+parent=(?P<parent>{_LOCK_PATH})\s+delegation=(?P<delegation>[^\s\]]+)\s+gen=(?P<gen>[1-9][0-9]*))?"
    rf"\s+repo=(?P<repo>{_LOCK_PATH})"
    r"(?P<protect>\s+protect=)?"
)
_LOCK_END = re.compile(r"\](?=\s|<|$)")
_HOST_SYSTEM_PREAMBLE = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to."
)
_ENVELOPE = re.compile(
    rf"(?:{re.escape(_HOST_SYSTEM_PREAMBLE)}\s*)?<SYSTEM_MESSAGE>\s*\[Message\][^\r\n]*?\bsender=\S+"
)
_ENVELOPE_CONTENT = re.compile(r"[^\r\n]*?\bcontent=")


def _lock_path(value: str) -> str:
    return value[1:-1] if value.startswith(("'", '"')) else value


def _unquoted_protect_end(text: str, start: int) -> int:
    depth = 0
    for pos in range(start, len(text)):
        char = text[pos]
        if char.isspace() or char in "\"'":
            break
        if char == "[":
            depth += 1
        elif char == "]":
            if depth == 0:
                return pos
            depth -= 1
    raise ValueError("Unterminated protection pattern")


def _lock_protect(match: re.Match[str]) -> tuple[str, ...]:
    text, pos = match.string, match.end()
    value = None
    if match["protect"]:
        if quoted := _QUOTED.match(text, pos):
            value = _lock_path(quoted[0])
            pos = quoted.end()
        else:
            start = pos
            pos = _unquoted_protect_end(text, start)
            value = text[start:pos]
    if not _LOCK_END.match(text, pos):
        raise ValueError("Invalid lock terminator")
    return () if value is None else normalize_protected_globs(value.split(","))


def _parse_lock(match: re.Match[str]) -> SubagentLock:
    protect = _lock_protect(match)
    branch = short_branch_name(parse_branch_ref(_lock_path(match["branch"])))
    repo = _lock_path(match["repo"])
    if (
        not branch.startswith("feat/") or not os.path.isabs(repo)
        or "\x00" in repo or any(path == path.parent for path in map(Path, path_forms(repo)))
    ):
        raise ValueError("Invalid branch lock")
    if match["role"] == "squad_lead":
        if match["parent"] or not is_ordinary_branch(branch):
            raise ValueError("Squad leads cannot hold delegation locks")
        return SubagentLock("squad_lead", repo=repo, branch=branch, protect=protect)
    if not match["parent"] or "\x00" in match["delegation"]:
        raise ValueError("Missing delegation binding")
    parent = short_branch_name(parse_ordinary_branch_ref(_lock_path(match["parent"])))
    prefix = parent + DELEGATION_BRANCH_SEP
    deputy = branch.removeprefix(prefix)
    if not branch.startswith(prefix) or not is_ordinary_branch(deputy) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", deputy):
        raise ValueError("Invalid delegation branch")
    return SubagentLock(
        "deputy", repo=repo, branch=branch, protect=protect, parent_branch=parent,
        delegation_id=match["delegation"], generation=int(match["gen"]),
    )


def _parse_lock_identity(text: str) -> SessionIdentity:
    match = _LOCK_PREFIX.match(text)
    if match:
        try:
            return SessionIdentity("locked", _parse_lock(match))
        except (BbxError, OSError, RuntimeError, ValueError):
            return SessionIdentity("untrusted", reason="Invalid subagent lock binding.")
    return SessionIdentity("untrusted", reason="Subagent message lacks a valid lock.")


def _identity_from_input(text: str, *, user_input: bool, subagent: bool = False) -> SessionIdentity | None:
    text = text.lstrip()
    if text.startswith("[SUBAGENT_LOCK"):
        return _parse_lock_identity(text)
    if env := _ENVELOPE.match(text):
        content = _ENVELOPE_CONTENT.match(text, env.end())
        if content is None:
            return SessionIdentity("untrusted", reason="Unrecognized system message.")
        body = text[content.end():].lstrip()
        if body.startswith("[SUBAGENT_LOCK"):
            return _parse_lock_identity(body)
        if not user_input:
            if body.strip().removesuffix("</SYSTEM_MESSAGE>").strip():
                return SessionIdentity("subagent")
            return SessionIdentity("untrusted", reason="Subagent message lacks content.")
        return SessionIdentity("untrusted", reason="Subagent message lacks a valid lock.")
    if (
        text.startswith("<SYSTEM_MESSAGE>") and (user_input or "[Message]" in text)
        or _ENVELOPE.search(text)
        or not user_input and "[SUBAGENT_LOCK" in text
    ):
        return SessionIdentity("untrusted", reason="Unrecognized system message.")
    if user_input and text:
        return SessionIdentity("subagent" if subagent else "coordinator")
    return None


def _authenticate_transcript(
    path: str, *, subagent: bool = False, last_user_input: str = "",
) -> SessionIdentity:
    ordinary_input = None
    system_identity = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Transcript must be a regular file")
            for _ in range(TRANSCRIPT_MAX_LINES):
                line = stream.readline(TRANSCRIPT_MAX_RECORD_BYTES + 1)
                if not line:
                    break
                if len(line) > TRANSCRIPT_MAX_RECORD_BYTES:
                    raise ValueError("Transcript entry exceeds its size limit")
                record = loads_strict(line)
                if not isinstance(record, dict):
                    raise ValueError("Invalid transcript entry")
                kind = record.get("type")
                if kind == "PLANNER_RESPONSE":
                    break
                if kind not in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    continue
                content = record.get("content")
                if not isinstance(content, str):
                    raise ValueError("Invalid transcript content")
                identity = _identity_from_input(content, user_input=kind == "USER_INPUT", subagent=subagent)
                if identity is None:
                    continue
                if identity.kind in ("locked", "untrusted"):
                    return identity
                # Ordinary child input and a host envelope can both identify a subagent.
                if kind == "SYSTEM_MESSAGE":
                    system_identity = identity
                else:
                    ordinary_input = identity
    except (OSError, ValueError, RecursionError):
        return SessionIdentity("untrusted", reason="Session transcript is unreadable or malformed.")
    if system_identity is not None:
        return system_identity
    if ordinary_input is None:
        return SessionIdentity("untrusted", reason="Session transcript lacks positive authentication.")
    return _identity_from_input(last_user_input, user_input=True, subagent=subagent) or ordinary_input


def authenticate(req: HostToolRequest) -> SessionIdentity:
    """Read the initial identity before the host verifies instance-dependent locks."""
    if req.transcript_path:
        return _authenticate_transcript(
            req.transcript_path, subagent=req.subagent, last_user_input=req.last_user_input,
        )
    direct = _identity_from_input(req.last_user_input, user_input=True, subagent=req.subagent)
    return direct or SessionIdentity("untrusted", reason="Session identity is missing.")
