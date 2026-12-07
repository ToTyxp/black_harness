"""Session authentication and shared host path boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from errno import ELOOP
from fnmatch import fnmatchcase
from glob import has_magic, iglob
import json
import os
from pathlib import Path
import re
import stat
from typing import cast

from contracts.guard_contract import HostToolRequest, SessionIdentity, SubagentLock, SubagentRole
from vocab.errors import BbxError
from vocab.ids import CHILD_WORKTREES_DIR, WORKTREE_ROOT_PREFIX, parse_slice_id

CREDENTIAL_ROOTS = ("~/.ssh", "~/.aws", "~/.netrc")
CODEX_SENSITIVE_PATHS = ("~/.codex/.env", "~/.codex/config.toml", "~/.codex/proxy-switcher-backups")
WORKER_READONLY_ROOTS = ("~/.gemini/antigravity/brain",)
SLICE_WORKTREE_WRITE_DENY = (
    "BBX slice worktrees are read-only for the coordinator. "
    "Use bbx run, bbx recast, or bbx gc, and edit only child_wt (children/)."
)

_CREDENTIAL_NAMES = frozenset({"auth.json", ".netrc"})
RUNS_ROOT = "~/.gemini-codex-runs"
_WORKER_ROOTS = (
    "~/.codex/auth.json",
    "~/.gemini/antigravity/daemon",
    "~/.gemini/antigravity/persistent_terminals",
    "~/.gemini/antigravity/conversations",
    "~/.gemini/antigravity/plugin_data",
    "~/.gemini/antigravity/sidecar_data",
    "~/.gemini/antigravity/antigravity_state.pbtxt",
    "~/.gemini/antigravity/jetski_state.pbtxt",
    "~/.gemini/antigravity/conversation_summaries.db",
    "~/.gemini/antigravity/conversation_summaries.db-shm",
    "~/.gemini/antigravity/conversation_summaries.db-wal",
    "~/.gemini/antigravity/agyhub_summaries_proto.pb",
    "~/.gemini/antigravity/jetbox_summaries_proto.pb",
    "~/.gemini/antigravity/installation_id",
    "~/.config/bbx-runtime",
    "~/.local/state/bbx",
    RUNS_ROOT + "/logs",
)

_LOCK_PATH = r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s\]"']+)"""
_LOCK = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer|squad_lead)"
    r"\s+task=(?P<task>[A-Za-z0-9_.-]+)"
    rf"\s+wt=(?P<wt>{_LOCK_PATH})"
    rf"(?:\s+repo=(?P<repo>{_LOCK_PATH}))?\]"
)
_HOST_SYSTEM_PREAMBLE = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to."
)
_ENVELOPE = re.compile(
    rf"(?:{re.escape(_HOST_SYSTEM_PREAMBLE)}\s*)?<SYSTEM_MESSAGE>\s*\[Message\][^\r\n]*?\bsender="
)
_CONTENT = re.compile(r"\bcontent=(?=\[SUBAGENT_LOCK)")
_TRANSCRIPT_LINES = 15
_MAX_RECORD = 1024 * 1024


def _lock_path(value: str) -> str:
    return value[1:-1] if value.startswith(("'", '"')) else value


def _identity_from_input(text: str, *, user_input: bool) -> SessionIdentity | None:
    text = text.lstrip()
    marker = text.startswith("[SUBAGENT_LOCK") or _ENVELOPE.match(text)
    if marker:
        content = _CONTENT.search(text) if not text.startswith("[SUBAGENT_LOCK") else None
        match = _LOCK.match(text, content.end() if content else 0)
        if match:
            wt = _lock_path(match["wt"])
            repo = _lock_path(match["repo"]) if match["repo"] else ""
            try:
                parse_slice_id(match["task"])
                if (
                    os.path.isabs(wt) and os.path.realpath(wt) != os.path.sep
                    and (not repo or os.path.isabs(repo)) and "\x00" not in wt + repo
                ):
                    lock = SubagentLock(cast(SubagentRole, match["role"]), match["task"], wt, repo)
                    return SessionIdentity("locked", lock)
            except (BbxError, OSError, ValueError):
                pass
        return SessionIdentity("untrusted", reason="Subagent message lacks a valid lock.")
    if (
        text.startswith("<SYSTEM_MESSAGE>") and "[Message]" in text
        or _ENVELOPE.search(text)
        or not user_input and "[SUBAGENT_LOCK" in text
    ):
        return SessionIdentity("untrusted", reason="Unrecognized system message.")
    if user_input and text:
        return SessionIdentity("coordinator")
    return None


def _authenticate_transcript(path: str) -> SessionIdentity:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Transcript must be a regular file")
            for _ in range(_TRANSCRIPT_LINES):
                line = stream.readline(_MAX_RECORD + 1)
                if not line:
                    break
                if len(line) > _MAX_RECORD:
                    raise ValueError("Transcript entry exceeds its size limit")
                record = json.loads(line)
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
                identity = _identity_from_input(content, user_input=kind == "USER_INPUT")
                if identity is not None:
                    return identity
    except (OSError, ValueError, RecursionError):
        return SessionIdentity("untrusted", reason="Session transcript is unreadable or malformed.")
    return SessionIdentity("untrusted", reason="Session transcript lacks positive authentication.")


def authenticate(req: HostToolRequest) -> SessionIdentity:
    transcript = _authenticate_transcript(req.transcript_path) if req.transcript_path else None
    if transcript is not None and transcript.kind != "untrusted":
        return transcript
    direct = _identity_from_input(req.last_user_input, user_input=transcript is None)
    return direct or transcript or SessionIdentity("untrusted", reason="Session identity is missing.")


def expand_path(path: str, home: Path) -> str:
    if path == "~" or path.startswith("~/"):
        return str(home) + path[1:]
    return os.path.expanduser(path)


def absolute(path: str, cwd: str, home: Path) -> str:
    if "\x00" in path:
        raise ValueError("NUL in path")
    return os.path.join(cwd, expand_path(path, home))


def path_forms(raw: str) -> set[str]:
    return {os.path.abspath(raw), os.path.realpath(raw)}


def within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _parent_hops(raw: str) -> set[str]:
    parts = raw.split(os.sep)
    return {
        form
        for i, part in enumerate(parts) if part == ".."
        for prefix in (parts[:i], parts[:i + 1])
        for form in path_forms(os.sep.join(prefix) or os.sep)
    }


def _link_hops(raw: str, *, within_root: str = "") -> set[str]:
    hops = set()
    for prefix in (Path(raw), *Path(raw).parents):
        if (not within_root or within(os.path.abspath(prefix), within_root)) and prefix.is_symlink():
            hops.add(os.path.realpath(prefix))
            hops.add(os.path.abspath(prefix.parent / os.readlink(prefix)))
    return hops


def contained(raw: str, root: str) -> bool:
    """Require the supplied route and its resolved target to stay under the lock."""
    nominal, real = os.path.abspath(root), os.path.realpath(root)
    return (
        within(os.path.abspath(raw), nominal)
        and within(os.path.realpath(raw), real)
        and all(within(hop, nominal) or within(hop, real) for hop in _parent_hops(raw))
        and all(within(hop, nominal) or within(hop, real) for hop in _link_hops(raw, within_root=nominal))
    )


def worker_seatbelt_denied_paths(config_dir: Path | None = None, *, home: Path | None = None) -> frozenset[str]:
    home = Path.home() if home is None else home
    paths = (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS, *_WORKER_ROOTS)
    if config_dir is not None:
        paths += (str(config_dir),)
    return frozenset(form for path in paths for form in path_forms(expand_path(path, home)))


def worker_readonly_paths(home: Path) -> frozenset[str]:
    return frozenset(form for path in WORKER_READONLY_ROOTS for form in path_forms(expand_path(path, home)))


def _has_worktree_root(path: str, depth: int, *, dir_fd: int | None = None) -> bool:
    try:
        fd = os.open(path.rstrip(os.sep) or os.sep, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if exc.errno == ELOOP:
            return False
        raise
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False) and (
                    entry.name.casefold().startswith(WORKTREE_ROOT_PREFIX)
                    or depth > 1 and _has_worktree_root(entry.name, depth - 1, dir_fd=fd)
                ):
                    return True
        return False
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ProtectedPaths:
    """Check lexical paths and resolved aliases against the same monotonic roots."""

    home: Path
    roots: frozenset[str]
    checkout: str = ""
    readonly_roots: frozenset[str] = frozenset()
    protect_slice_worktrees: bool = False

    @classmethod
    def for_host(cls, home: Path, *, coordinator: bool) -> ProtectedPaths:
        if coordinator:
            roots = frozenset(
                form for path in (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS)
                for form in path_forms(expand_path(path, home))
            )
            return cls(home, roots, protect_slice_worktrees=True)
        roots = worker_seatbelt_denied_paths(home=home)
        return cls(home, roots, readonly_roots=worker_readonly_paths(home))

    def is_readonly_allowed(self, raw: str) -> bool:
        return any(contained(expand_path(raw, self.home), root) for root in self.readonly_roots)

    def contains_slice_worktrees(self, raw: str, *, patterns: bool = False) -> bool:
        if not self.protect_slice_worktrees:
            return False
        if _has_worktree_root(raw, 2):
            return True
        return patterns and has_magic(raw) and any(_has_worktree_root(match, 2) for match in iglob(raw))

    def touches_slice_worktree(self, raw: str, *, patterns: bool = False) -> bool:
        if not self.protect_slice_worktrees:
            return False
        candidates = path_forms(raw) | _parent_hops(raw) | _link_hops(raw)
        if any(self._is_slice_path(path, patterns=patterns) for path in candidates):
            return True
        if not patterns or not has_magic(raw):
            return False
        # Resolve globbed aliases even when an output below them does not exist yet.
        target = Path(raw)
        pattern = target
        while not has_magic(pattern.name):
            pattern = pattern.parent
        tail = target.relative_to(pattern)
        return any(self.touches_slice_worktree(str(Path(match) / tail)) for match in iglob(str(pattern)))

    @staticmethod
    def _is_slice_path(path: str, *, patterns: bool) -> bool:
        parts = path.casefold().split(os.sep)
        for index, part in enumerate(parts):
            if part.startswith(WORKTREE_ROOT_PREFIX) or (
                patterns and part.startswith(".") and fnmatchcase(WORKTREE_ROOT_PREFIX, part)
            ):
                rel = parts[index + 1:]
                if len(rel) < 2 or rel[0] != CHILD_WORKTREES_DIR or has_magic(rel[1]):
                    return True
        return False

    def touches(
        self,
        raw: str,
        *,
        include_ancestors: bool = False,
        write: bool | None = None,
        git_admin: bool = False,
        patterns: bool = False,
    ) -> bool:
        direct = path_forms(raw)
        # Ancestor checks imply write access unless the caller explicitly describes a read grant.
        if write is None:
            write = include_ancestors
        denied_roots = self.roots | self.readonly_roots if write else self.roots
        roots = tuple(root.casefold() for root in denied_roots)
        for path in direct | _parent_hops(raw) | _link_hops(raw):
            folded = path.casefold()
            parts = folded.split(os.sep)
            if _CREDENTIAL_NAMES.intersection(parts) or (git_admin and ".git" in parts):
                return True
            if any(within(folded, root) for root in roots):
                return True
            if self.checkout and self._other_checkout(path):
                return True
            if patterns and any(char in folded for char in "*?["):
                parents = (folded, *(str(parent) for parent in Path(folded).parents))
                if any(fnmatchcase(root, pattern) for pattern in parents for root in roots):
                    return True
        return include_ancestors and any(within(root, path.casefold()) for path in direct for root in roots)

    def _other_checkout(self, path: str) -> bool:
        if contained(path, self.checkout):
            return False
        runs = os.path.realpath(expand_path(RUNS_ROOT, self.home))
        if within(path, runs):
            return True
        for root in path_forms(self.checkout):
            parent = os.path.dirname(root)
            if within(path, parent) and os.path.relpath(path, parent).startswith("wt-"):
                return True
        return False
