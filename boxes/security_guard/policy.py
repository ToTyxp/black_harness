"""Session authentication and shared host path boundaries."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from errno import ELOOP
from fnmatch import fnmatchcase
from glob import has_magic, iglob
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

from contracts.guard_contract import (
    HostToolRequest, SessionIdentity, SubagentLock, SubagentRole, TurnSandboxPolicy, get_guard_policy,
)
from contracts.json_strict import load_json_strict
from contracts.worktree_contract import DELEGATION_WORKTREES_DIR, REVIEW_ARCHIVE_DIR
from vocab.errors import BbxError
from vocab.ids import CHILD_WORKTREES_DIR, WORKTREE_ROOT_PREFIX, parse_branch_ref

from .defaults import (
    APPROVAL_POLICY_MAX_BYTES, SLICE_WORKTREE_SCAN_MAX_DEPTH, TRANSCRIPT_MAX_LINES, TRANSCRIPT_MAX_RECORD_BYTES,
)

_PATHS = get_guard_policy().paths
CREDENTIAL_ROOTS = _PATHS.credential_roots
CODEX_SENSITIVE_PATHS = _PATHS.codex_sensitive_paths
WORKER_READONLY_ROOTS = _PATHS.worker_readonly_roots
RUNS_ROOT = _PATHS.runs_root
_CREDENTIAL_NAMES = frozenset(name.casefold() for name in _PATHS.credential_filenames)
_WORKER_ROOTS = _PATHS.worker_denied_roots
SLICE_WORKTREE_WRITE_DENY = (
    "BBX slice worktrees are read-only for the coordinator and squad leads. "
    "Use bbx run, bbx recast, or bbx gc, and edit only child_wt (children/)."
)

_LOCK_PATH = r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s\]"']+)"""
_LOCK_PROTECT = r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|(?:\[(?:\[|[^\s\[\]]+)\]|[^\s\[\]"'])+)"""
_LOCK = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>squad_lead|deputy)"
    rf"\s+branch=(?P<branch>{_LOCK_PATH})"
    rf"(?:\s+parent=(?P<parent>{_LOCK_PATH})\s+delegation=(?P<delegation>[^\s\]]+)\s+gen=(?P<gen>[1-9][0-9]*))?"
    rf"\s+repo=(?P<repo>{_LOCK_PATH})"
    rf"(?:\s+protect=(?P<protect>{_LOCK_PROTECT}))?\](?=\s|<|$)"
)
_HOST_SYSTEM_PREAMBLE = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to."
)
_ENVELOPE = re.compile(
    rf"(?:{re.escape(_HOST_SYSTEM_PREAMBLE)}\s*)?<SYSTEM_MESSAGE>\s*\[Message\][^\r\n]*?\bsender="
)
_CONTENT = re.compile(r"\bcontent=(?=\[SUBAGENT_LOCK)")


def _lock_path(value: str) -> str:
    return value[1:-1] if value.startswith(("'", '"')) else value


def _fold_path(path: str) -> str:
    return unicodedata.normalize("NFD", path).casefold()


def normalize_protected_globs(patterns: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    normalized = {}
    for pattern in patterns:
        pattern = pattern.strip()
        stripped = pattern.rstrip("/")
        if (
            not stripped or "\x00" in pattern or "\\" in pattern or pattern.startswith("~")
            or any(part in ("", ".", "..") for part in stripped.split("/"))
        ):
            raise ValueError("Invalid protected glob")
        normalized.setdefault(_fold_path(stripped + ("/**" if pattern.endswith("/") else "")), None)
    return tuple(normalized)


def matches_protected_globs(rel_path: str, patterns: tuple[str, ...]) -> bool:
    parts = _fold_path(rel_path).split("/")
    for pattern in patterns:
        offsets = {0}
        for component in _fold_path(pattern).split("/"):
            if component == "**":
                offsets = set(range(min(offsets), len(parts) + 1))
            else:
                offsets = {
                    offset + 1 for offset in offsets if offset < len(parts)
                    and (parts[offset] == component or fnmatchcase(parts[offset], component))
                }
            if not offsets:
                break
        if len(parts) in offsets:
            return True
    return False


def allows_path(rel_path: str, allowed: tuple[str, ...]) -> bool:
    """Root files require an explicit entry or ** in the normalized write scope."""
    if "/" not in rel_path:
        return "**" in allowed or _fold_path(rel_path) in allowed
    return matches_protected_globs(rel_path, allowed)


def _parse_lock(match: re.Match[str]) -> SubagentLock:
    branch = parse_branch_ref(_lock_path(match["branch"])).removeprefix("refs/heads/")
    repo = _lock_path(match["repo"])
    if (
        not branch.startswith("feat/") or not os.path.isabs(repo)
        or "\x00" in repo or any(path == path.parent for path in map(Path, path_forms(repo)))
    ):
        raise ValueError("Invalid branch lock")
    protect = normalize_protected_globs(_lock_path(match["protect"]).split(",")) if match["protect"] else ()
    if match["role"] == "squad_lead":
        if match["parent"]:
            raise ValueError("Squad leads cannot hold delegation locks")
        return SubagentLock("squad_lead", repo=repo, branch=branch, protect=protect)
    if not match["parent"] or "\x00" in match["delegation"]:
        raise ValueError("Missing delegation binding")
    parent = parse_branch_ref(_lock_path(match["parent"])).removeprefix("refs/heads/")
    prefix = parent + "--dep-"
    deputy = branch.removeprefix(prefix)
    if not branch.startswith(prefix) or "--dep-" in deputy or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", deputy):
        raise ValueError("Invalid delegation branch")
    return SubagentLock(
        "deputy", repo=repo, branch=branch, protect=protect, parent_branch=parent,
        delegation_id=match["delegation"], generation=int(match["gen"]),
    )


def _identity_from_input(text: str, *, user_input: bool) -> SessionIdentity | None:
    text = text.lstrip()
    marker = text.startswith("[SUBAGENT_LOCK") or _ENVELOPE.match(text)
    if marker:
        content = _CONTENT.search(text) if not text.startswith("[SUBAGENT_LOCK") else None
        match = _LOCK.match(text, content.end() if content else 0)
        if match:
            try:
                return SessionIdentity("locked", _parse_lock(match))
            except (BbxError, OSError, RuntimeError, ValueError):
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
    coordinator = None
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
                    if identity.kind != "coordinator":
                        return identity
                    # A host preamble can precede the initial subagent message.
                    coordinator = identity
    except (OSError, ValueError, RecursionError):
        return SessionIdentity("untrusted", reason="Session transcript is unreadable or malformed.")
    return coordinator or SessionIdentity("untrusted", reason="Session transcript lacks positive authentication.")


def parse_session(req: HostToolRequest) -> SessionIdentity:
    """Read the initial identity before the host verifies instance-dependent locks."""
    transcript = _authenticate_transcript(req.transcript_path) if req.transcript_path else None
    if transcript is not None and transcript.kind == "locked":
        return transcript
    direct = _identity_from_input(req.last_user_input, user_input=transcript is None or transcript.kind == "coordinator")
    return direct or transcript or SessionIdentity("untrusted", reason="Session identity is missing.")


def needs_squad_binding(lock: SubagentLock | None) -> bool:
    """The delegation separator can also occur in an ordinary registered branch name."""
    return lock is not None and lock.role == "squad_lead" and "--dep-" in lock.branch


def authenticate(req: HostToolRequest) -> SessionIdentity:
    identity = parse_session(req)
    if needs_squad_binding(identity.lock):
        return SessionIdentity("untrusted", reason="Squad lock requires a registered ordinary branch.")
    return identity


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


def strict_child(raw: str, root: str) -> bool:
    return contained(raw, root) and path_forms(raw).isdisjoint(path_forms(root))


def _path_variants(raw: str, *, within_root: str = "") -> set[str]:
    return path_forms(raw) | _parent_hops(raw) | _link_hops(raw, within_root=within_root)


def touches_protected_globs(raw: str, root: str, patterns: tuple[str, ...]) -> bool:
    if not patterns:
        return False
    nominal, real = os.path.abspath(root), os.path.realpath(root)
    return any(
        matches_protected_globs(os.path.relpath(path, base), patterns)
        for path in _path_variants(raw, within_root=nominal)
        for base in (nominal, real) if within(path, base)
    )


@dataclass(frozen=True)
class BranchWriteScope:
    role: SubagentRole = "squad_lead"
    protect: tuple[str, ...] = ()
    allowed: tuple[str, ...] = ()

    def outside_allow(self, raw: str, root: str) -> bool:
        if self.role != "deputy":
            return False
        # Both the requested name and its resolved destination must be leased.
        return not strict_child(raw, root) or any(
            not allows_path(os.path.relpath(resolve(raw), resolve(root)), self.allowed)
            for resolve in (os.path.abspath, os.path.realpath)
        )


def mutation_descendants(raw: str) -> Iterator[str]:
    """Yield existing descendant paths without following directory links below the target."""
    try:
        entries = os.scandir(raw)
    except (FileNotFoundError, NotADirectoryError):
        return
    with entries:
        for entry in entries:
            yield entry.path
            if entry.is_dir(follow_symlinks=False):
                yield from mutation_descendants(entry.path)


def touches_named_slice(raw: str) -> bool:
    return any(
        part.casefold().startswith("wt-")
        for path in _path_variants(raw)
        for part in Path(path).parts
    )


def touches_worktree_root(raw: str) -> bool:
    return any(
        part.casefold().startswith(WORKTREE_ROOT_PREFIX)
        for path in _path_variants(raw)
        for part in Path(path).parts
    )


def touches_review_archive(raw: str) -> bool:
    return any(
        part.casefold() == REVIEW_ARCHIVE_DIR
        for path in _path_variants(raw)
        for part in Path(path).parts
    )


def _local_denied_paths(config: Path, checkout: str, home: Path) -> set[str]:
    try:
        fd = os.open(config / "approval_policy.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return set()
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Approval policy must be a regular file")
        raw = stream.read(APPROVAL_POLICY_MAX_BYTES + 1)
    if len(raw) > APPROVAL_POLICY_MAX_BYTES:
        raise ValueError("Approval policy is too large")
    try:
        settings = load_json_strict(raw.decode("utf-8"), phase="approval_policy")
    except BbxError as exc:
        raise ValueError("Invalid approval policy") from exc
    roots = settings.get("deny_roots", []) if isinstance(settings, dict) else None
    if not isinstance(roots, list) or not all(isinstance(p, str) and p.strip() for p in roots):
        raise ValueError("Invalid approval policy deny_roots")
    denied = set()
    for path in roots:
        expanded = absolute(path, checkout, home)
        # Without a turn checkout, path_forms would bind relative roots to the caller's cwd.
        if os.path.isabs(expanded):
            denied.update(path_forms(expanded))
    return denied


def worker_seatbelt_denied_paths(
    config_dir: Path | None = None, *, home: Path | None = None, codex_home: str | None = None,
    codex_bin: str | None = None, checkout: str = "",
) -> frozenset[str]:
    """Freeze lexical and resolved paths for the pool profile and turn approvals."""
    home = Path.home() if home is None else home
    source = expand_path(codex_home or os.environ.get("CODEX_HOME") or "~/.codex", home)
    paths = (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS, *_WORKER_ROOTS,
             *(os.path.join(source, name) for name in _PATHS.codex_home_sensitive_entries))
    denied = {form for path in paths for form in path_forms(expand_path(path, home))}
    config_roots = path_forms(str(config_dir)) if config_dir is not None else set()
    if config_dir is not None:
        denied.update(config_roots)
        denied.update(_local_denied_paths(config_dir, checkout, home))
        denied.discard(os.path.abspath(config_dir / "codex-home"))
    if codex_bin:
        executable = expand_path(codex_bin, home)
        binaries = path_forms(executable)
        # Resolve parent aliases without losing a final symlink inside config_dir.
        parent, name = os.path.split(executable)
        entry = os.path.join(os.path.realpath(parent), name)
        if any(within(_fold_path(path), _fold_path(root)) for root in config_roots for path in (*binaries, entry)):
            raise ValueError("codex_bin and its target must be outside config_dir")
        exemptions = {root for root in denied if any(within(binary, root) for binary in binaries)}
        if checkout and exemptions and any(
            within(_fold_path(admin), _fold_path(root))
            for admin in path_forms(os.path.join(checkout, ".git")) for root in exemptions
        ):
            raise ValueError("codex_bin cannot override a denied Git directory")
        denied.difference_update(exemptions)
    return frozenset(denied)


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
    require_direct_bbx: bool = False
    turn: TurnSandboxPolicy | None = None

    @classmethod
    def for_turn(cls, home: Path, policy: TurnSandboxPolicy) -> ProtectedPaths:
        denied = frozenset(policy.denied_roots) | {
            path for path, access in policy.filesystem.items() if access == "none"
        }
        readonly = worker_readonly_paths(home) | {
            path for path, access in policy.filesystem.items()
            if access == "read" and within(path, policy.cwd)
        }
        return cls(home, denied, policy.cwd, readonly_roots=readonly, turn=policy)

    @classmethod
    def for_host(
        cls, home: Path, *, coordinator: bool, protect_slice_worktrees: bool | None = None,
    ) -> ProtectedPaths:
        protect_slices = coordinator if protect_slice_worktrees is None else protect_slice_worktrees
        if coordinator:
            roots = frozenset(
                form for path in (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS)
                for form in path_forms(expand_path(path, home))
            )
            return cls(home, roots, protect_slice_worktrees=protect_slices)
        roots = worker_seatbelt_denied_paths(home=home)
        return cls(home, roots, readonly_roots=worker_readonly_paths(home), protect_slice_worktrees=protect_slices)

    def is_readonly_allowed(self, raw: str) -> bool:
        return any(contained(expand_path(raw, self.home), root) for root in self.readonly_roots)

    def contains_slice_worktrees(self, raw: str, *, patterns: bool = False) -> bool:
        if not self.protect_slice_worktrees:
            return False
        if _has_worktree_root(raw, SLICE_WORKTREE_SCAN_MAX_DEPTH):
            return True
        return patterns and has_magic(raw) and any(
            _has_worktree_root(match, SLICE_WORKTREE_SCAN_MAX_DEPTH) for match in iglob(raw)
        )

    def touches_slice_worktree(self, raw: str, *, patterns: bool = False) -> bool:
        if not self.protect_slice_worktrees:
            return False
        candidates = _path_variants(raw)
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
                if rel[1] == DELEGATION_WORKTREES_DIR and (len(rel) < 3 or has_magic(rel[2])):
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
        if self.turn is not None:
            allowed = self.turn.writable_roots
            if not write:
                allowed = (*allowed, self.turn.cwd, *self.readonly_roots)
            if not any(contained(raw, root) for root in allowed):
                return True
            git_admin = self.turn.git_dir_access != "write"
        denied_roots = self.roots | self.readonly_roots if write else self.roots
        roots = tuple(root.casefold() for root in denied_roots)
        for path in direct | _parent_hops(raw) | _link_hops(raw):
            folded = path.casefold()
            parts = folded.split(os.sep)
            if _CREDENTIAL_NAMES.intersection(parts) or (git_admin and ".git" in parts):
                return True
            if self.turn is not None and ".jj" in parts and write:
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
