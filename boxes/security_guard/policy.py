"""Shared checkout, host and turn path boundaries."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from glob import has_magic, iglob
import os
from pathlib import Path
import stat
from typing import Literal

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import SubagentRole, TurnSandboxPolicy
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR, REVIEW_ARCHIVE_DIR
from contracts.primitives.json_strict import StrictJsonError, loads_strict
from contracts.primitives.path_rules import (
    Scope, ScopeAtom, allows_path, conflicts_path, fold, is_metadata_path, matches, matches_path_globs,
    scope_contains, scope_patterns,
)
from contracts.primitives.runtime_env import (
    expand_host_user as expand_path, resolve_codex_home, resolve_host_home, resolve_pool_socket_path,
)
from vocab import APPROVAL_POLICY_FILENAME, WORKER_CWD_DIR
from vocab.ids import CHILD_WORKTREES_DIR, WORKTREE_ROOT_PREFIX

from .defaults import APPROVAL_POLICY_MAX_BYTES, SLICE_WORKTREE_SCAN_MAX_DEPTH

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


def normalize_protected_globs(patterns: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    # Preserve character classes for tokenization, including expanding members such as ß.
    return tuple(dict.fromkeys(p if "[" in p else fold(p) for p in scope_patterns(patterns)))


def absolute(path: str, cwd: str, home: Path) -> str:
    if "\x00" in path:
        raise ValueError("NUL in path")
    return os.path.join(cwd, expand_path(path, home))


def path_forms(raw: str) -> set[str]:
    return {os.path.abspath(raw), os.path.realpath(raw)}


def within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


@dataclass(frozen=True)
class _Traversal:
    root: str
    targets: frozenset[str]
    hops: frozenset[str]
    dangling: bool

    def relative(self, targets_only: bool = False) -> Iterator[str]:
        for path in self.targets if targets_only else self.targets | self.hops:
            yield os.path.relpath(path, self.root)


def _checkout_entry(raw: str, real_root: str) -> tuple[str, tuple[str, ...]] | None:
    # Darwin's /var and /tmp and a linked HOME can precede the checkout.
    parts = Path(raw).parts
    prefix = os.sep
    if real_root == prefix:
        return prefix, parts[1:]
    for index, part in enumerate(parts[1:], 1):
        prefix = os.path.join(prefix, part)
        if os.path.realpath(prefix) == real_root:
            return prefix, parts[index + 1:]
    return None


def _lexical_target(current: str, parts: tuple[str, ...], root: str, hops: set[str]) -> str | None:
    if ".." not in parts:
        return os.path.join(current, *parts)
    for part in parts:
        if part == "..":
            hops.add(current)
            current = os.path.dirname(current)
            if not within(current, root):
                return None
            hops.add(current)
        else:
            current = os.path.join(current, part)
    return current


def _traverse_checkout(raw: str, root: str) -> _Traversal | None:
    """Keep the lexical name and every link substitution, without collapsing .. before a link."""
    real_root = os.path.realpath(root)
    entry = _checkout_entry(os.path.join(os.getcwd(), raw), real_root)
    if not entry:
        return None
    entry_root, remaining = entry
    current = real_root
    hops = set()
    lexical = _lexical_target(current, remaining, real_root, hops)
    if lexical is None:
        return None
    targets = {lexical}
    links = 0
    dangling = False
    while remaining:
        part, remaining = remaining[0], remaining[1:]
        if part == "..":
            hops.add(current)
            current = os.path.dirname(current)
            if not within(current, real_root):
                return None
            hops.add(current)
            continue
        child = os.path.join(current, part)
        if not os.path.islink(child):
            current = child
            continue
        links += 1
        if links > 40:
            raise ValueError("Symbolic link chain is cyclic or exceeds the hop limit.")
        dangling |= not os.path.exists(child)
        link = os.readlink(child)
        if os.path.isabs(link):
            base = next((base for base in (entry_root, real_root) if within(link, base)), None)
            if not base:
                return None
            link = link[len(base):].lstrip(os.sep)
            current = real_root
        hops.update((child, os.path.normpath(os.path.join(current, link))))
        remaining = Path(link).parts + remaining
        lexical = _lexical_target(current, remaining, real_root, hops)
        if lexical is None:
            return None
        targets.add(lexical)
    targets.add(current)
    if any(not within(path, real_root) for path in targets | hops):
        return None
    return _Traversal(real_root, frozenset(targets), frozenset(hops), dangling)


def contained(raw: str, root: str, *, write: bool = False) -> bool:
    route = _traverse_checkout(raw, root)
    return route is not None and not (write and route.dangling)


def strict_child(raw: str, root: str) -> bool:
    route = _traverse_checkout(raw, root)
    return bool(route and not route.dangling and route.root not in route.targets)


def _glob_targets(raw: str) -> Iterator[str]:
    # Resolve globbed aliases even when an output below them does not exist yet.
    target = Path(raw)
    pattern = target
    while not has_magic(pattern.name):
        pattern = pattern.parent
    tail = target.relative_to(pattern)
    for match in iglob(str(pattern)):
        yield str(Path(match) / tail)


def _path_variants(raw: str, *, write: bool = False) -> set[str]:
    route = _traverse_checkout(raw, os.sep)
    if route is None or write and route.dangling:
        raise ValueError("Cannot verify path through a symbolic link.")
    return set(route.targets | route.hops)


def _relative_paths(raw: str, root: str) -> Iterator[str]:
    route = _traverse_checkout(raw, root)
    if route:
        yield from route.relative()
    else:
        # An outside output can still touch a protected checkout through an alias.
        for path in _path_variants(raw):
            for base in path_forms(root):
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

    def denial(self, raw: str, root: str, *, subtree: bool = False) -> str:
        route = _traverse_checkout(raw, root)
        if not route or route.dangling:
            return _OUTSIDE_ALLOW if self.role == "deputy" else _BRANCH_GLOB_DENY
        targets = tuple(route.relative(targets_only=True))
        if self.role == "deputy" and any(
            path == "." or not allows_path(path, self.allowed)
            or subtree and not scope_contains(self.allowed, (ScopeAtom(tuple(fold(path).split("/")), None),))
            for path in targets
        ):
            return _OUTSIDE_ALLOW
        if self.reserved and any(
            path == "." or any(conflicts_path(path, scope) for scope in self.reserved) for path in targets
        ):
            return _BRANCH_GLOB_DENY
        if self.protect and any(
            matches_path_globs(path, self.protect) or subtree and _protected_subtree(path, self.protect)
            for path in route.relative() if path != "."
        ):
            return _BRANCH_GLOB_DENY
        return ""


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
    codex_bin: str | None = None, checkout: str = "", worker_repo: str | None = None,
) -> frozenset[str]:
    """Freeze lexical and resolved paths for the pool profile and turn approvals."""
    home = resolve_host_home() if home is None else home
    sources = {str(resolve_codex_home(codex_home, home=home))}
    if codex_home:
        sources.add(expand_path(codex_home, home))
    paths = (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS, *_WORKER_ROOTS,
             *(os.path.join(source, name) for source in sources for name in _PATHS.codex_home_sensitive_entries))
    denied = {form for path in paths for form in path_forms(expand_path(path, home))}
    if worker_repo is not None:
        denied.update(_worker_checkout_denied_paths(worker_repo, checkout))
    pool_roots = set()
    if config_dir is not None:
        pool_roots.update(path_forms(str(config_dir)))
        # A long config path puts the private pool endpoint outside the config deny root.
        socket_dir = resolve_pool_socket_path(config_dir).parent
        if socket_dir != config_dir:
            pool_roots.update(path_forms(str(socket_dir)))
        denied.update(pool_roots)
        denied.update(_local_denied_paths(config_dir, checkout, home))
    if codex_bin:
        executable = expand_path(codex_bin, home)
        binaries = path_forms(executable)
        # Resolve parent aliases without losing a final symlink inside a pool directory.
        parent, name = os.path.split(executable)
        entry = os.path.join(os.path.realpath(parent), name)
        if any(within(fold(path), fold(root)) for root in pool_roots for path in (*binaries, entry)):
            raise ValueError("codex_bin and its target must be outside config_dir and the pool socket directory")
        variants = _path_variants(executable) | {entry}
        if any(within(fold(path), fold(root)) for root in denied for path in variants):
            raise ValueError("codex_bin cannot override a denied Git directory, sensitive path or local deny root")
    return frozenset(denied)


def worker_readonly_paths(home: Path) -> frozenset[str]:
    return frozenset(form for path in WORKER_READONLY_ROOTS for form in path_forms(expand_path(path, home)))


def _worker_checkout_denied_paths(repo: str, cwd: str) -> set[str]:
    """Keep the isolated cwd usable without exposing sibling checkouts."""
    denied = {repo}
    for root in Path(repo).parent.iterdir():
        if not fold(root.name).startswith(WORKTREE_ROOT_PREFIX):
            continue
        if Path(cwd) == root / WORKER_CWD_DIR:
            # Reserve children even before the first branch checkout exists.
            denied.update(path_forms(str(root / CHILD_WORKTREES_DIR)))
            for entry in root.iterdir():
                if str(entry) != cwd:
                    denied.update(path_forms(str(entry)))
        else:
            denied.update(path_forms(str(root)))
    return denied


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
    scratch: tuple[str, ...] = ()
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
        cls, home: Path, *, host_role: Literal["coordinator", "subagent", "locked"],
    ) -> ProtectedPaths:
        if host_role == "coordinator":
            roots = frozenset(
                form for path in (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS)
                for form in path_forms(expand_path(path, home))
            )
            return cls(home, roots, protect_slice_worktrees=True, host=True)
        if host_role not in ("subagent", "locked"):
            raise ValueError("Invalid host role")
        return cls(
            home, worker_seatbelt_denied_paths(home=home), readonly_roots=worker_readonly_paths(home),
            protect_slice_worktrees=True, host=True, require_direct_bbx=host_role == "subagent",
            denied_subpaths=_PATHS.non_coordinator_denied_subpaths,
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
            if root and (reason := scope.denial(target, root)):
                return reason
            if self.touches(target, include_ancestors=True) or root and touches_named_slice(target):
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
                if root and (reason := scope.denial(match, root)):
                    return reason
                if self.touches(match, include_ancestors=True):
                    return "Directory mutation targets a protected path."
                if reason := _directory_denial(self, match, slice_depth, root, scope, destination, reject_links):
                    return reason
        return ""

    def touches_slice_worktree(self, raw: str, *, patterns: bool = False) -> bool:
        if not self.protect_slice_worktrees:
            return False
        route = _traverse_checkout(raw, os.sep)
        if route is None:
            return True
        # A link to children/ can be an ancestor of a specific child, not a write to children/ itself.
        candidates = route.targets | {
            hop for hop in route.hops if not any(within(target, hop) for target in route.targets)
        }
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
            if not any(contained(raw, root, write=write) for root in allowed):
                return True
            git_admin = self.turn.git_dir_access != "write"
        denied_roots = self.roots
        if write and not any(within(raw, root) and strict_child(raw, root) for root in self.scratch):
            denied_roots |= self.readonly_roots
        roots = tuple(fold(root) for root in denied_roots)
        for path in _path_variants(raw, write=write):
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
