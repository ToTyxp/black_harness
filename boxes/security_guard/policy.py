"""Session authentication and shared host path boundaries."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from glob import has_magic, iglob
import os
from pathlib import Path
import re
import stat

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import (
    HostToolRequest, SessionIdentity, SubagentLock, SubagentRole, TurnSandboxPolicy,
)
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR, REVIEW_ARCHIVE_DIR
from contracts.primitives.json_strict import StrictJsonError, loads_strict
from contracts.primitives.path_rules import (
    Scope, ScopeAtom, allows_path, conflicts_path, fold, is_metadata_path, matches, matches_path_globs,
    scope_contains, scope_patterns,
)
from contracts.primitives.runtime_env import (
    expand_host_user as expand_path, resolve_codex_home, resolve_host_home, resolve_pool_socket_path,
)
from vocab import APPROVAL_POLICY_FILENAME, BbxError
from vocab.ids import (
    CHILD_WORKTREES_DIR, DELEGATION_BRANCH_SEP, WORKTREE_ROOT_PREFIX, is_ordinary_branch, parse_branch_ref,
    parse_ordinary_branch_ref, short_branch_name,
)

from .defaults import (
    APPROVAL_POLICY_MAX_BYTES, SLICE_WORKTREE_SCAN_MAX_DEPTH, TRANSCRIPT_MAX_LINES, TRANSCRIPT_MAX_RECORD_BYTES,
)

_PATHS = get_guard_policy().paths
CREDENTIAL_ROOTS = _PATHS.credential_roots
CODEX_SENSITIVE_PATHS = _PATHS.codex_sensitive_paths
WORKER_READONLY_ROOTS = _PATHS.worker_readonly_roots
RUNS_ROOT = _PATHS.runs_root
_CREDENTIAL_NAMES = frozenset(fold(name) for name in _PATHS.credential_filenames)
_WORKER_ROOTS = _PATHS.worker_denied_roots
_BRANCH_GLOB_DENY = "Command writes to a path protected by the branch lock."
_OUTSIDE_ALLOW = "Command writes outside the delegated scope."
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
    rf"(?:{re.escape(_HOST_SYSTEM_PREAMBLE)}\s*)?<SYSTEM_MESSAGE>\s*\[Message\][^\r\n]*?\bsender=\S+"
)
_ENVELOPE_CONTENT = re.compile(r"[^\r\n]*?\bcontent=")


def _lock_path(value: str) -> str:
    return value[1:-1] if value.startswith(("'", '"')) else value


def normalize_protected_globs(patterns: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    # Preserve character classes for tokenization, including expanding members such as ß.
    return tuple(dict.fromkeys(p if "[" in p else fold(p) for p in scope_patterns(patterns)))


def _parse_lock(match: re.Match[str]) -> SubagentLock:
    branch = short_branch_name(parse_branch_ref(_lock_path(match["branch"])))
    repo = _lock_path(match["repo"])
    if (
        not branch.startswith("feat/") or not os.path.isabs(repo)
        or "\x00" in repo or any(path == path.parent for path in map(Path, path_forms(repo)))
    ):
        raise ValueError("Invalid branch lock")
    protect = normalize_protected_globs(_lock_path(match["protect"]).split(",")) if match["protect"] else ()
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
    match = _LOCK.match(text)
    if match:
        try:
            return SessionIdentity("locked", _parse_lock(match))
        except (BbxError, OSError, RuntimeError, ValueError):
            pass
    return SessionIdentity("untrusted", reason="Subagent message lacks a valid lock.")


def _identity_from_input(text: str, *, user_input: bool) -> SessionIdentity | None:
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
    subagent = None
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
                identity = _identity_from_input(content, user_input=kind == "USER_INPUT")
                if identity is not None:
                    if identity.kind in ("locked", "untrusted"):
                        return identity
                    if identity.kind == "coordinator":
                        # A host preamble can precede the initial subagent message.
                        coordinator = identity
                    elif identity.kind == "subagent":
                        subagent = identity
    except (OSError, ValueError, RecursionError):
        return SessionIdentity("untrusted", reason="Session transcript is unreadable or malformed.")
    return coordinator or subagent or SessionIdentity("untrusted", reason="Session transcript lacks positive authentication.")


def authenticate(req: HostToolRequest) -> SessionIdentity:
    """Read the initial identity before the host verifies instance-dependent locks."""
    transcript = _authenticate_transcript(req.transcript_path) if req.transcript_path else None
    if transcript is not None and transcript.kind != "coordinator":
        return transcript
    direct = _identity_from_input(req.last_user_input, user_input=True)
    return direct or transcript or SessionIdentity("untrusted", reason="Session identity is missing.")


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


def _link_hops(raw: str, *, within_root: str = "", targets_only: bool = False) -> set[str]:
    """Follow substitutions in order, retaining intermediate names and unconsumed suffixes."""
    hops = set()
    path = Path(raw)
    roots = path_forms(within_root) if within_root else ()
    for _ in range(40):
        for prefix in (*reversed(path.parents), path):
            if roots and not any(within(str(prefix), root) for root in roots):
                continue
            if not prefix.is_symlink():
                continue
            target = prefix.parent / os.readlink(prefix)
            path = target / path.relative_to(prefix)
            hops.add(os.path.abspath(path))
            if not targets_only:
                hops.add(os.path.abspath(target))
                hops.update(_parent_hops(str(target)))
            break
        else:
            return hops
    raise ValueError("Symbolic link chain is cyclic or exceeds the hop limit.")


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


def _glob_targets(raw: str) -> Iterator[str]:
    # Resolve globbed aliases even when an output below them does not exist yet.
    target = Path(raw)
    pattern = target
    while not has_magic(pattern.name):
        pattern = pattern.parent
    tail = target.relative_to(pattern)
    for match in iglob(str(pattern)):
        yield str(Path(match) / tail)


def _path_variants(raw: str) -> set[str]:
    return path_forms(raw) | _parent_hops(raw) | _link_hops(raw)


def _relative_paths(raw: str, root: str, *, targets_only: bool = False) -> Iterator[str]:
    bases = path_forms(root)
    variants = path_forms(raw) | _link_hops(raw, within_root=os.path.abspath(root), targets_only=targets_only)
    if not targets_only:
        variants.update(_parent_hops(raw))
    for path in variants:
        for base in bases:
            if within(path, base):
                yield os.path.relpath(path, base)


def touches_protected_globs(raw: str, root: str, patterns: tuple[str, ...]) -> bool:
    return any(matches(path, pattern, protection=True)
               for path in _relative_paths(raw, root) for pattern in patterns)


def _protected_subtree(path: str, patterns: tuple[str, ...]) -> bool:
    # A mutation can remove an as-yet absent descendant. Match the directory
    # prefix up to its depth, or through the first recursive component.
    depth = path.count("/") + 1
    for pattern in patterns:
        parts = pattern.split("/")[:depth]
        if "**" in parts:
            parts = parts[:parts.index("**") + 1]
        if matches(path, "/".join(parts), protection=True):
            return True
    return False


@dataclass(frozen=True)
class BranchWriteScope:
    role: SubagentRole = "squad_lead"
    protect: tuple[str, ...] = ()
    allowed: Scope = ()
    reserved: tuple[Scope, ...] = ()

    def outside_allow(self, raw: str, root: str, *, subtree: bool = False) -> bool:
        if self.role != "deputy":
            return False
        return not strict_child(raw, root) or any(
            not allows_path(path, self.allowed)
            or subtree and not scope_contains(self.allowed, (ScopeAtom(tuple(fold(path).split("/")), None),))
            for path in _relative_paths(raw, root, targets_only=True)
        )

    def blocked(self, raw: str, root: str, *, subtree: bool = False) -> bool:
        if self.reserved and any(
            path == "." or any(conflicts_path(path, scope) for scope in self.reserved)
            for path in _relative_paths(raw, root, targets_only=True)
        ):
            return True
        if self.protect and any(
            matches_path_globs(path, self.protect) or subtree and _protected_subtree(path, self.protect)
            for path in _relative_paths(raw, root) if path != "."
        ):
            return True
        return False


def touches_named_slice(raw: str) -> bool:
    return any(
        fold(part).startswith("wt-")
        for path in _path_variants(raw)
        for part in Path(path).parts
    )


def touches_worktree_root(raw: str) -> bool:
    return any(
        fold(part).startswith(WORKTREE_ROOT_PREFIX)
        for path in _path_variants(raw)
        for part in Path(path).parts
    )


def touches_review_archive(raw: str) -> bool:
    return any(
        fold(part) == REVIEW_ARCHIVE_DIR
        for path in _path_variants(raw)
        for part in Path(path).parts
    )


def _local_denied_paths(config: Path, checkout: str, home: Path) -> set[str]:
    try:
        fd = os.open(config / APPROVAL_POLICY_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return set()
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Approval policy must be a regular file")
        raw = stream.read(APPROVAL_POLICY_MAX_BYTES + 1)
    if len(raw) > APPROVAL_POLICY_MAX_BYTES:
        raise ValueError("Approval policy is too large")
    try:
        settings = loads_strict(raw)
    except StrictJsonError as exc:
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
    home = resolve_host_home() if home is None else home
    sources = {str(resolve_codex_home(codex_home, home=home))}
    if codex_home:
        sources.add(expand_path(codex_home, home))
    paths = (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS, *_WORKER_ROOTS,
             *(os.path.join(source, name) for source in sources for name in _PATHS.codex_home_sensitive_entries))
    denied = {form for path in paths for form in path_forms(expand_path(path, home))}
    pool_roots = set()
    if config_dir is not None:
        pool_roots.update(path_forms(str(config_dir)))
        # A long config path puts the private pool endpoint outside the config deny root.
        socket_dir = resolve_pool_socket_path(config_dir).parent
        if socket_dir != config_dir:
            pool_roots.update(path_forms(str(socket_dir)))
        denied.update(pool_roots)
        denied.update(_local_denied_paths(config_dir, checkout, home))
        denied.discard(os.path.abspath(config_dir / "codex-home"))
    if codex_bin:
        executable = expand_path(codex_bin, home)
        binaries = path_forms(executable)
        # Resolve parent aliases without losing a final symlink inside a pool directory.
        parent, name = os.path.split(executable)
        entry = os.path.join(os.path.realpath(parent), name)
        if any(within(fold(path), fold(root)) for root in pool_roots for path in (*binaries, entry)):
            raise ValueError("codex_bin and its target must be outside config_dir and the pool socket directory")
        exemptions = {root for root in denied if any(within(binary, root) for binary in binaries)}
        if checkout and exemptions and any(
            within(fold(admin), fold(root))
            for admin in path_forms(os.path.join(checkout, ".git")) for root in exemptions
        ):
            raise ValueError("codex_bin cannot override a denied Git directory")
        denied.difference_update(exemptions)
    return frozenset(denied)


def worker_readonly_paths(home: Path) -> frozenset[str]:
    return frozenset(form for path in WORKER_READONLY_ROOTS for form in path_forms(expand_path(path, home)))


def _directory_denial(
    paths: ProtectedPaths, path: str, slice_depth: int, root: str, scope: BranchWriteScope,
    destination: str, reject_links: bool, *, dir_fd: int | None = None,
) -> str:
    """Only managed-root discovery is depth limited. Never follow directory links."""
    if dir_fd is None:
        name = path.rstrip(os.sep) or os.sep
        try:
            mode = os.lstat(name).st_mode
        except FileNotFoundError:
            return ""
        if stat.S_ISLNK(mode) and path.endswith(os.sep):
            return "Cannot verify directory mutation through a symbolic link."
        if stat.S_ISLNK(mode) and (destination or reject_links):
            return paths.link_denial(name, os.readlink(name), destination, root, scope, reject_links)
        if not stat.S_ISDIR(mode):
            return ""
    else:
        name = os.path.basename(path)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                child = os.path.join(path, entry.name)
                if is_metadata_path(entry.name) or fold(entry.name) in _CREDENTIAL_NAMES:
                    return "Directory contains protected metadata or credentials."
                mode = os.stat(entry.name, dir_fd=fd, follow_symlinks=False).st_mode
                mapped = os.path.join(destination, entry.name) if destination else ""
                if stat.S_ISLNK(mode):
                    link = os.readlink(entry.name, dir_fd=fd)
                    if reason := paths.link_denial(child, link, mapped, root, scope, reject_links):
                        return reason
                if not stat.S_ISDIR(mode):
                    continue
                if slice_depth > 0 and fold(entry.name).startswith(WORKTREE_ROOT_PREFIX):
                    return SLICE_WORKTREE_WRITE_DENY
                if reason := _directory_denial(
                    paths, child, slice_depth - 1, root, scope, mapped, reject_links, dir_fd=fd,
                ):
                    return reason
        return ""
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
    host: bool = False
    require_direct_bbx: bool = False
    turn: TurnSandboxPolicy | None = None
    denied_subpaths: tuple[tuple[str, ...], ...] = ()

    @classmethod
    def for_turn(cls, home: Path, policy: TurnSandboxPolicy) -> ProtectedPaths:
        denied = frozenset(policy.denied_roots) | {
            path for path, access in policy.filesystem.items() if access == "none"
        }
        readonly = worker_readonly_paths(home) | {
            path for path, access in policy.filesystem.items()
            if access == "read" and within(path, policy.cwd)
        }
        return cls(
            home, denied, policy.cwd, readonly_roots=readonly, turn=policy,
            denied_subpaths=_PATHS.non_coordinator_denied_subpaths,
        )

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
            return cls(home, roots, protect_slice_worktrees=protect_slices, host=True)
        roots = worker_seatbelt_denied_paths(home=home)
        return cls(
            home, roots, readonly_roots=worker_readonly_paths(home), protect_slice_worktrees=protect_slices,
            host=True, denied_subpaths=_PATHS.non_coordinator_denied_subpaths,
        )

    def is_readonly_allowed(self, raw: str) -> bool:
        return any(contained(expand_path(raw, self.home), root) for root in self.readonly_roots)

    def link_denial(
        self, source: str, link: str, destination: str, root: str, scope: BranchWriteScope, reject_links: bool,
    ) -> str:
        # Relative links are interpreted from the new parent, including any existing aliases.
        targets = [source]
        if destination:
            targets.append(os.path.join(os.path.dirname(destination), link))
        for target in targets:
            if self.touches_slice_worktree(target):
                return SLICE_WORKTREE_WRITE_DENY
            if root and scope.outside_allow(target, root):
                return _OUTSIDE_ALLOW
            if self.touches(target, include_ancestors=True) or root and (
                not contained(target, root) or scope.blocked(target, root) or touches_named_slice(target)
            ):
                return _BRANCH_GLOB_DENY
        if reject_links:
            return _BRANCH_GLOB_DENY
        return ""

    def directory_denial(
        self, raw: str, *, root: str = "", scope: BranchWriteScope = BranchWriteScope(), patterns: bool = False,
        destination: str = "", reject_links: bool = False,
    ) -> str:
        slice_depth = SLICE_WORKTREE_SCAN_MAX_DEPTH if self.protect_slice_worktrees else 0
        if reason := _directory_denial(self, raw, slice_depth, root, scope, destination, reject_links):
            return reason
        if patterns and has_magic(raw):
            for match in iglob(raw):
                if self.touches_slice_worktree(match):
                    return SLICE_WORKTREE_WRITE_DENY
                if root and scope.outside_allow(match, root):
                    return _OUTSIDE_ALLOW
                if self.touches(match, include_ancestors=True) or root and (
                    not contained(match, root) or scope.blocked(match, root)
                ):
                    return "Directory mutation targets a protected path."
                if reason := _directory_denial(self, match, slice_depth, root, scope, destination, reject_links):
                    return reason
        return ""

    def touches_slice_worktree(self, raw: str, *, patterns: bool = False) -> bool:
        if not self.protect_slice_worktrees:
            return False
        candidates = _path_variants(raw)
        if any(self._is_slice_path(path, patterns=patterns) for path in candidates):
            return True
        if not patterns or not has_magic(raw):
            return False
        return any(self.touches_slice_worktree(match) for match in _glob_targets(raw))

    @staticmethod
    def _is_slice_path(path: str, *, patterns: bool) -> bool:
        parts = path.split(os.sep)
        for index, part in enumerate(parts):
            if fold(part).startswith(WORKTREE_ROOT_PREFIX) or (
                patterns and part.startswith(".") and matches(WORKTREE_ROOT_PREFIX, part, protection=True)
            ):
                rel = [fold(item) for item in parts[index + 1:]]
                if len(rel) < 2 or rel[0] != CHILD_WORKTREES_DIR or has_magic(rel[1]):
                    return True
                if rel[1] == DELEGATION_WORKTREES_DIR and (len(rel) < 3 or has_magic(rel[2])):
                    return True
        return False

    def _denied_subpath(self, parts: list[str], *, include_ancestors: bool, patterns: bool) -> bool:
        for subpath in self.denied_subpaths:
            # An ancestor can end partway through a configured sequence.
            stop = len(parts) if include_ancestors else len(parts) - len(subpath) + 1
            for start in range(stop):
                window = parts[start:start + len(subpath)]
                if all(
                    part == name or patterns and has_magic(part) and matches(name, part, protection=True)
                    for part, name in zip(window, subpath)
                ):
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
        if self.host and write and patterns and has_magic(raw):
            if any(self.touches(match, include_ancestors=include_ancestors, write=True, git_admin=git_admin)
                   for match in _glob_targets(raw)):
                return True
        if self.turn is not None:
            allowed = self.turn.writable_roots
            if not write:
                allowed = (*allowed, self.turn.cwd, *self.readonly_roots)
            if not any(contained(raw, root) for root in allowed):
                return True
            git_admin = self.turn.git_dir_access != "write"
        denied_roots = self.roots | self.readonly_roots if write else self.roots
        roots = tuple(fold(root) for root in denied_roots)
        for path in direct | _parent_hops(raw) | _link_hops(raw):
            folded = fold(path)
            parts = folded.split(os.sep)
            if self._denied_subpath(parts, include_ancestors=include_ancestors, patterns=patterns):
                return True
            if _CREDENTIAL_NAMES.intersection(parts) or (git_admin and ".git" in parts):
                return True
            if self.host and write and is_metadata_path(path):
                return True
            if self.turn is not None and ".jj" in parts and write:
                return True
            if any(within(folded, root) for root in roots):
                return True
            if self.checkout and self._other_checkout(path):
                return True
            if patterns and any(char in folded for char in "*?["):
                parents = (path, *(str(parent) for parent in Path(path).parents))
                if any(matches(root, pattern, protection=True) for pattern in parents for root in roots):
                    return True
        return include_ancestors and any(within(root, fold(path)) for path in direct for root in roots)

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
