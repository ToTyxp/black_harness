"""Git delivery scope, object audits, and step repository transfer."""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
import fnmatch
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
import sys
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .defaults import MAX_STAGED_BLOB_BYTES
from .policy import CREDENTIAL_BASENAMES, home_path, worker_seatbelt_denied_paths

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
DYNAMIC_ROUTE_RE = re.compile(r"\[(?:\[\.\.\.|\.\.\.)?[A-Za-z_][A-Za-z0-9_-]*\]\]?")
DIRECTORY_NOFOLLOW = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
REGULAR_NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
REVIEW_METADATA_NAMES = {".git", ".task-tmp"}
GIT_ALTERNATE_FILES = ("alternates", "http-alternates")
MAX_SYMLINK_EXPANSIONS = 40

# Keep the source of the pattern outside the set it matches.
SMELL_RE = re.compile(
    r"(/Us" r"ers/|/ho" r"me/|localhost:[0-9]+|127\.0\.0\.1:[0-9]+|"
    r"_ol" r"d\b|_v" r"2\b|Depre" r"cated|debu" r"gger)"
)

HARD_PROTECTED_PREFIXES = (".git/", ".agents/", ".task-tmp/")
HARD_PROTECTED_EXACT = {".git", ".agents", ".task-tmp"}
LARGE_ASSET_SUFFIXES = (
    ".sqlite", ".sqlite3", ".db", ".pt", ".pth", ".onnx", ".safetensors",
    ".ckpt", ".gguf", ".h5", ".parquet", ".mp4", ".mov", ".zip",
)
ROUND_TRAILER_KEYS = ("BBX-Run", "BBX-Slice", "BBX-Round")
VERIFY_CREDENTIAL_BASENAMES = CREDENTIAL_BASENAMES | {".netrc"}


class SchemaError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 65) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


def check_local_git_directory(directory: Path) -> None:
    """Require the selected Git directory to own its configuration and common state."""
    try:
        local = directory.resolve(strict=True)
        config = directory / "config"
        common_file = directory / "commondir"
        if directory.is_symlink() or not stat.S_ISREG(config.lstat().st_mode):
            raise ValueError("Git config must be a local regular file")
        if os.path.lexists(common_file):
            if not stat.S_ISREG(common_file.lstat().st_mode):
                raise ValueError("commondir must be a regular file")
            common = os.fsdecode(common_file.read_bytes()).removesuffix("\n")
            if (local / common).resolve(strict=True) != local:
                raise ValueError("commondir leaves the selected Git directory")
        raw = subprocess.check_output(
            ["git", "-C", str(local), "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            stderr=subprocess.PIPE,
        )
        paths = os.fsdecode(raw).removesuffix("\n").split("\n")
        if len(paths) != 2 or any(Path(path).resolve(strict=True) != local for path in paths):
            raise ValueError("Git directory and common directory must both match the selected directory")
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SchemaError("GIT_DIRECTORY_DENY", f"Unsafe local Git directory: {directory}") from exc


def verification_denied_paths(home: Path) -> set[Path]:
    paths = worker_seatbelt_denied_paths(None, home=home) | {home / ".netrc"}
    return {Path(home_path(path, home)).resolve() for path in paths}


@contextmanager
def open_checkout_directory(root_fd: int, parts: Sequence[str]) -> Iterator[int]:
    """Open an in-tree directory using only single-component no-follow lookups."""
    current = os.dup(root_fd)
    try:
        for part in parts:
            if not part or part in (".", "..") or "/" in part:
                raise ValueError(f"Invalid checkout directory component: {part!r}")
            child = os.open(part, DIRECTORY_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


@contextmanager
def open_git_admin_directory(path: Path) -> Iterator[int]:
    """Open a declared Git administration directory without following path aliases."""
    path = Path(os.path.abspath(path))
    root_fd = os.open(path.anchor, DIRECTORY_NOFOLLOW)
    try:
        with open_checkout_directory(root_fd, path.parts[1:]) as fd:
            yield fd
    finally:
        os.close(root_fd)


def _read_git_admin_pointer(parent_fd: int, name: str, *, prefix: bytes = b"") -> str:
    fd = os.open(name, REGULAR_NOFOLLOW, dir_fd=parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Git {name} must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            value = stream.read().rstrip(b"\r\n")
    finally:
        os.close(fd)
    if not value.startswith(prefix) or len(value) == len(prefix) or b"\0" in value:
        raise ValueError(f"Invalid Git {name} pointer")
    return os.fsdecode(value[len(prefix):])


def review_git_admin_paths(repo: Path) -> tuple[Path, Path] | None:
    """Read the worktree's Git directory and common directory declarations."""
    with open_git_admin_directory(repo) as fd:
        try:
            entry = os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISDIR(entry.st_mode):
            admin = repo / ".git"
        else:
            admin = repo / _read_git_admin_pointer(fd, ".git", prefix=b"gitdir: ")
    admin = Path(os.path.abspath(admin))
    with open_git_admin_directory(admin) as fd:
        try:
            common = admin / _read_git_admin_pointer(fd, "commondir")
        except FileNotFoundError:
            common = admin
    return admin, Path(os.path.abspath(common))


def _symlink_leaves_checkout(root_fd: int, path: Path) -> bool:
    if path.is_absolute():
        return True
    pending = deque(path.parts)
    parents = [root_fd]
    active = set()
    expansions = 0
    try:
        while pending:
            part = pending.popleft()
            if isinstance(part, tuple):
                active.remove(part)
                continue
            if part in ("", "."):
                continue
            if part == "..":
                if len(parents) == 1:
                    return True
                if (parent := parents.pop()) is not None:
                    os.close(parent)
                continue

            parent = parents[-1]
            try:
                info = os.stat(part, dir_fd=parent, follow_symlinks=False) if parent is not None else None
            except FileNotFoundError:
                info = None
            if info is not None and stat.S_ISLNK(info.st_mode):
                directory = os.fstat(parent)
                identity = (directory.st_dev, directory.st_ino, info.st_dev, info.st_ino)
                # Repeated acyclic expansions can also exceed native pathname lookup limits.
                if identity in active or expansions >= MAX_SYMLINK_EXPANSIONS:
                    return True
                expansions += 1
                target = os.readlink(part, dir_fd=parent)
                if target.startswith("/"):
                    return True
                active.add(identity)
                pending.appendleft(identity)
                pending.extendleft(reversed(target.split("/")))
            elif info is not None and stat.S_ISDIR(info.st_mode):
                parents.append(os.open(part, DIRECTORY_NOFOLLOW, dir_fd=parent))
            else:
                # A dangling suffix can still contain a lexical exit from the tree.
                parents.append(None)
        return False
    finally:
        for parent in parents[1:]:
            if parent is not None:
                os.close(parent)


def checkout_symlink_escapes(root_fd: int, symlinks: Iterable[Path]) -> set[Path]:
    """Find checkout links that escape, cycle, or exceed the lookup limit."""
    return {path for path in symlinks if _symlink_leaves_checkout(root_fd, path)}


def check_checkout_symlinks(checkout: Path) -> None:
    root_fd = os.open(checkout, DIRECTORY_NOFOLLOW)
    try:
        symlinks = (path.relative_to(checkout) for path in checkout.rglob("*") if path.is_symlink())
        escapes = checkout_symlink_escapes(root_fd, symlinks)
    except OSError as exc:
        raise SchemaError("VERIFY_CHECKOUT_REJECT", f"Unresolvable checkout symlink: {exc}") from exc
    finally:
        os.close(root_fd)
    if escapes:
        raise SchemaError("VERIFY_CHECKOUT_REJECT", f"Checkout symlink leaves the tree: {min(escapes)}")


# Match the literal markers without embedding them in the audited source.
RESIDUAL_TODO_RE = re.compile(r"TODO\(codex\)")
RESIDUAL_DEBT_RE = re.compile(r"@coupling\-debt")


def _is_ancestor(repo: str, ancestor: str, tip: str) -> bool:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", repo, "merge-base", "--is-ancestor", ancestor, tip],
        env={**os.environ, "GIT_GRAFT_FILE": ""},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def verify_step_ancestry(step_git: str, expected: str, pinned: str) -> None:
    """Verify the pinned commit against the locked step repository."""
    git = ["git", "--no-replace-objects", f"--git-dir={step_git}"]
    try:
        for oid in (expected, pinned):
            if not HEX40_RE.fullmatch(oid):
                raise SchemaError("IMPORT_REJECT", f"Invalid step commit OID: {oid!r}", 70)
            kind = subprocess.check_output([*git, "cat-file", "-t", oid], stderr=subprocess.PIPE)
            if kind != b"commit\n":
                raise SchemaError("IMPORT_REJECT", f"Step OID {oid} is not a commit", 70)

        result = subprocess.run(
            [*git, "merge-base", "--is-ancestor", expected, pinned],
            env={**os.environ, "GIT_GRAFT_FILE": ""}, capture_output=True,
        )
        if result.returncode == 1:
            raise SchemaError("IMPORT_REJECT", f"Step tip {pinned} does not descend from {expected}", 71)
        result.check_returncode()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SchemaError("IMPORT_REJECT", "Could not verify commits in step-repo.git", 70) from exc


def fetch_step_tip(repo: str, step_git: str, pinned: str, ref_dest: Optional[str] = None) -> None:
    """Fetch the audited or candidate OID while the caller holds the step lock."""
    refspec = f"+{pinned}:{ref_dest}" if ref_dest else pinned
    try:
        subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "-c", "fetch.fsckObjects=true",
             "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
             "--", step_git, refspec],
            check=True, capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SchemaError("IMPORT_REJECT", f"Could not fetch {pinned} from step-repo.git", 70) from exc


def normalize_rel_repo_path(raw_path: str) -> str:
    if not raw_path or "\x00" in raw_path or raw_path.startswith("/") or raw_path.startswith("~"):
        raise SchemaError("BAD_PATH", f"Path must be repository-relative without leading '/' or '~': {raw_path!r}", 68)
    parts = raw_path.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts if p != ""):
        if ".." in parts:
            raise SchemaError("PATH_TRAVERSAL", f"Path traversal '..' forbidden: {raw_path!r}", 68)
    norm = posixpath.normpath(raw_path.replace("\\", "/"))
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        raise SchemaError("BAD_PATH", f"Invalid normalized relative path: {raw_path!r}", 68)
    return norm


def match_scope_pattern(rel_path: str, pattern: str) -> bool:
    pat = pattern.strip().strip("`").strip()
    if not pat:
        return False
    if pat.endswith("/"):
        pat = pat.rstrip("/") + "/**"
    parts = rel_path.split("/")
    offsets = {0}
    for component in pat.split("/"):
        if component == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        elif DYNAMIC_ROUTE_RE.fullmatch(component):
            offsets = {offset + 1 for offset in offsets if offset < len(parts) and parts[offset] == component}
        else:
            offsets = {offset + 1 for offset in offsets
                       if offset < len(parts) and fnmatch.fnmatchcase(parts[offset], component)}
        if not offsets:
            return False
    return len(parts) in offsets


def check_path_scope(
    rel_path: str,
    allowed_patterns: Sequence[str],
    protected_patterns: Sequence[str],
    *,
    allow_root_files: bool = False,
) -> Tuple[bool, str]:
    """Deny-Overrides scope evaluator: Protected ALWAYS wins over Allowed globs (Astra P0-5)."""
    try:
        norm = normalize_rel_repo_path(rel_path)
    except SchemaError as exc:
        return False, exc.message

    if norm in HARD_PROTECTED_EXACT or any(norm.startswith(pfx) for pfx in HARD_PROTECTED_PREFIXES):
        return False, f"HARD_PROTECTED: '{norm}' is inside protected system metadata directory"

    for prot in protected_patterns:
        if match_scope_pattern(norm, prot):
            return False, f"PROTECTED_OVERRIDE: '{norm}' matched Protected Contract rule '{prot}'"

    if "/" not in norm or "/" not in rel_path:
        root_name = norm if "/" not in norm else rel_path
        if any(pattern.strip().strip("`").strip() == root_name for pattern in allowed_patterns):
            return True, "ALLOWED"
        if not allow_root_files:
            return False, f"ROOT_FILE_FENCE: '{norm}' requires an exact Allowed Scope entry or allow_root_files"

    for allow in allowed_patterns:
        if match_scope_pattern(norm, allow):
            return True, "ALLOWED"

    return False, f"OUT_OF_SCOPE: '{norm}' is not covered by any Allowed Scope rule"


# ---------------------------------------------------------------------------
# Per-Commit Single-Parent & Explicit (parent_tree, child_tree) Chain Auditor
# ---------------------------------------------------------------------------

def verify_single_parent_chain(repo_dir: str, base_sha: str, tip_sha: str, allow_empty: bool = False) -> List[str]:
    """Verify tip_sha descends from base_sha via strictly single-parent commits (no merges, no side forks)."""
    if not HEX40_RE.match(base_sha) or not HEX40_RE.match(tip_sha):
        raise SchemaError("BAD_SHA", f"Expected 40-char hex SHAs, got base={base_sha!r} tip={tip_sha!r}", 64)
    if base_sha == tip_sha:
        if allow_empty:
            return []
        raise SchemaError("EMPTY_CHAIN", f"Target tip ({tip_sha}) equals base ({base_sha}); zero commits produced", 66)

    limit = 5000
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", repo_dir, "rev-list", "--first-parent", "--parents",
         f"--max-count={limit + 2}", f"{base_sha}..{tip_sha}"],
        env={**os.environ, "GIT_GRAFT_FILE": ""}, capture_output=True, text=True,
    )
    rows = result.stdout.splitlines() if result.returncode == 0 else []
    try:
        return _parse_first_parent_chain(rows, base_sha, tip_sha, limit)
    except SchemaError:
        if not _is_ancestor(repo_dir, base_sha, tip_sha):
            raise SchemaError("NOT_ANCESTOR", f"Base ({base_sha}) is not an ancestor of target ({tip_sha})", 67) from None
        raise


def _parse_first_parent_chain(rows: Sequence[str], base_sha: str, tip_sha: str, limit: int) -> List[str]:
    chain_rev = []
    expected = tip_sha
    for row in rows:
        if len(chain_rev) == limit:
            raise SchemaError("CHAIN_TOO_DEEP", f"Commit chain exceeded safety bound of {limit} commits", 67)
        parts = row.split()
        if not parts or parts[0] != expected or expected == base_sha:
            raise SchemaError("NON_LINEAR_COMMIT", f"Expected commit {expected} in first-parent chain", 67)
        if len(parts) != 2:
            raise SchemaError(
                "NON_LINEAR_COMMIT",
                f"Commit {expected} has {len(parts) - 1} parents (strictly single-parent linear commits required!)",
                67,
            )
        chain_rev.append(expected)
        expected = parts[1]

    if not chain_rev or expected != base_sha:
        raise SchemaError("NON_LINEAR_COMMIT", f"First-parent chain from {tip_sha} did not reach base {base_sha}", 67)
    chain_rev.reverse()
    return chain_rev


def _diff_trees_all_entries(repo_dir: str, parent_sha: str, child_sha: str) -> List[Tuple[str, str, str]]:
    """Return list of (status, new_mode, rel_path) across explicit parent_tree -> child_tree including both rename ends."""
    return [(status, mode, path) for status, mode, path, _ in _diff_trees_all_entries_with_oid(repo_dir, parent_sha, child_sha)]


def _diff_trees_all_entries_with_oid(repo_dir: str, parent_sha: str, child_sha: str) -> List[Tuple[str, str, str, str]]:
    raw = subprocess.check_output(
        [
            "git",
            "--no-replace-objects",
            "-C",
            repo_dir,
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "-r",
            "-M",
            "-C",
            "--no-commit-id",
            "--raw",
            "--no-abbrev",
            "-z",
            f"{parent_sha}^{{tree}}",
            f"{child_sha}^{{tree}}",
        ]
    )
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    entries: List[Tuple[str, str, str, str]] = []
    i = 0
    while i < len(tokens) and tokens[i]:
        meta = tokens[i].decode("utf-8", errors="replace")
        # format: :oldmode newmode oldsha newsha status
        mparts = meta.lstrip(":").split()
        new_mode = mparts[1] if len(mparts) >= 2 else "100644"
        new_oid = mparts[3] if len(mparts) >= 4 else ""
        status = mparts[4] if len(mparts) >= 5 else "M"
        st_code = status[0]
        i += 1
        if st_code in ("R", "C"):
            old_p = tokens[i].decode("utf-8", errors="replace")
            new_p = tokens[i + 1].decode("utf-8", errors="replace")
            i += 2
            entries.append((f"{st_code}_OLD", "000000", old_p, ""))
            entries.append((f"{st_code}_NEW", new_mode, new_p, new_oid))
        else:
            p = tokens[i].decode("utf-8", errors="replace")
            i += 1
            entries.append((st_code, new_mode, p, new_oid))
    return entries


def _symlink_target_error(rel_path: str, target: str) -> Optional[str]:
    if not target or target.startswith("/") or target.startswith("~"):
        return f"SYMLINK_ESCAPE: symlink '{rel_path}' points to absolute/home target {target!r}"
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(rel_path), target))
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return f"SYMLINK_ESCAPE: symlink '{rel_path}' -> {target!r} escapes repository root"
    return None


def _read_batch_blob(proc: subprocess.Popen[bytes], oid: str) -> str:
    assert proc.stdin is not None and proc.stdout is not None
    object_id = oid.encode("ascii")
    # Read each reply before sending the next request so either pipe can fill safely.
    proc.stdin.write(object_id + b"\n")
    proc.stdin.flush()
    header = proc.stdout.readline()
    if header == object_id + b" missing\n":
        raise ValueError(f"Missing Git blob {oid}")
    parts = header.removesuffix(b"\n").split(b" ")
    if not header.endswith(b"\n") or len(parts) != 3 or parts[:2] != [object_id, b"blob"] or not parts[2].isdigit():
        raise ValueError(f"Invalid cat-file batch header for {oid}: {header!r}")

    remaining = int(parts[2])
    content = bytearray()
    while remaining:
        chunk = proc.stdout.read(min(remaining, 64 * 1024))
        if not chunk:
            raise EOFError(f"Incomplete cat-file batch payload for {oid}")
        content.extend(chunk)
        remaining -= len(chunk)
    if proc.stdout.read(1) != b"\n":
        raise ValueError(f"Missing cat-file batch payload terminator for {oid}")
    return content.decode("utf-8", errors="replace")


def _audit_tip_entries(
    repo_dir: str, tip_sha: str, allowed_patterns: Sequence[str], protected_patterns: Sequence[str],
    touched_paths: set[str], allow_root_files: bool,
) -> List[Tuple[str, str]]:
    raw = subprocess.check_output(
        ["git", "--no-replace-objects", "-C", repo_dir, "ls-tree", "-r", "-z", tip_sha]
    )
    entries = []
    for record in raw.split(b"\x00"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, _, oid = meta.split()
        if mode == b"160000":
            continue
        rel_p = path.decode("utf-8", errors="replace")
        ok, _ = check_path_scope(rel_p, allowed_patterns, protected_patterns, allow_root_files=allow_root_files)
        if (ok or rel_p in touched_paths) and not rel_p.startswith("openspec/"):
            entries.append((rel_p, oid.decode("ascii")))
    return entries


def _audit_object_contents(
    repo_dir: str, checks: Sequence[str | Tuple[str, str, str]], tip_entries: Sequence[Tuple[str, str]],
) -> List[str]:
    if not tip_entries and all(isinstance(check, str) for check in checks):
        return [check for check in checks if isinstance(check, str)]

    violations = []
    cmd = ["git", "--no-replace-objects", "-C", repo_dir, "cat-file", "--batch"]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for check in checks:
            if isinstance(check, str):
                violations.append(check)
                continue
            csha, rel_p, oid = check
            target = _read_batch_blob(proc, oid).replace("\r\n", "\n").replace("\r", "\n")
            sym_err = _symlink_target_error(rel_p, target)
            if sym_err:
                violations.append(f"[{csha[:10]}] {sym_err}")
        for rel_p, oid in tip_entries:
            for idx, ln in enumerate(_read_batch_blob(proc, oid).splitlines(), 1):
                if RESIDUAL_TODO_RE.search(ln):
                    violations.append(f"RESIDUAL_TODO: {rel_p}:{idx}:{ln.strip()}")
                if RESIDUAL_DEBT_RE.search(ln):
                    violations.append(f"RESIDUAL_DEBT: {rel_p}:{idx}:{ln.strip()}")
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd)
    return violations


def _large_asset_violations(git, entries, allowed_patterns):
    """Check new object versions in one batch, with identical hook and host rules."""
    candidates = [
        (path, mode, oid) for path, mode, oid in entries
        if mode != "000000" and not any(match_scope_pattern(path, pattern) for pattern in allowed_patterns)
    ]
    oids = dict.fromkeys(oid for _, mode, oid in candidates if mode != "160000")
    if oids:
        sizes = subprocess.check_output(
            [*git, "cat-file", "--batch-check=%(objectsize)"],
            input="".join(oid + "\n" for oid in oids), text=True,
        ).splitlines()
        if len(sizes) != len(oids):
            raise SchemaError("OBJECT_SIZE_REJECT", "Git returned an unexpected number of object sizes")
        oids = dict(zip(oids, map(int, sizes)))
    for path, mode, oid in candidates:
        if path.lower().endswith(LARGE_ASSET_SUFFIXES):
            yield path, f"LARGE_ASSET: '{path}' has a restricted suffix"
        elif mode != "160000" and oids[oid] > MAX_STAGED_BLOB_BYTES:
            yield path, f"LARGE_ASSET: '{path}' exceeds {MAX_STAGED_BLOB_BYTES} bytes"


def _parse_trailers(message: str) -> list[tuple[str, str]]:
    # Run outside the inspected Git repository so its local trailer config has no effect.
    parsed = subprocess.check_output(
        ["git", "-C", os.path.abspath(os.sep), "-c", "trailer.separators=:",
         "interpret-trailers", "--parse", "--no-divider"],
        env={**{key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG")},
             "GIT_DIR": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "0"},
        input=message.encode("utf-8", errors="surrogateescape"),
    ).decode("utf-8", errors="surrogateescape")
    return [(key, value.lstrip(" ")) for key, _, value in (
        line.partition(":") for line in parsed.split("\n") if line
    )]


def _missing_round_trailers(trailers, run_id, slice_id, round_id):
    missing = []
    for key, expected in zip(ROUND_TRAILER_KEYS, (run_id, slice_id, round_id)):
        if not isinstance(expected, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", expected):
            raise SchemaError("BAD_ROUND_TRAILER", f"Invalid {key} value", 69)
        matches = [(tag, value) for tag, value in trailers if tag.casefold() == key.casefold()]
        if not matches:
            missing.append(f"{key}: {expected}")
        elif matches != [(key, expected)]:
            raise SchemaError("BAD_ROUND_TRAILER", f"{key} must appear once and match {expected}", 69)
    return missing


def stamp_round_trailers(message: str, *, run_id: str, slice_id: str, round_id: str) -> str:
    lines = message.splitlines(keepends=True)
    end = len(lines)
    while end and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    body = "".join(lines[:end])
    trailers = _parse_trailers(body)
    missing = _missing_round_trailers(trailers, run_id, slice_id, round_id)
    if not missing:
        return message
    newline = "\r\n" if body.endswith("\r\n") else "\n"
    separator = newline * (1 if trailers else 2)
    return body.rstrip("\r\n") + separator + newline.join(missing) + newline + "".join(lines[end:])


def verify_round_trailers(
    repo_dir: str, commits: Sequence[str], *, run_id: str, slice_id: str, round_id: str,
) -> None:
    for sha in commits:
        if not HEX40_RE.fullmatch(sha):
            raise SchemaError("BAD_SHA", f"Invalid commit SHA {sha!r}", 69)
        raw = subprocess.check_output(
            ["git", "--no-replace-objects", "-C", repo_dir, "cat-file", "commit", sha]
        )
        message = raw.partition(b"\n\n")[2].decode("utf-8", errors="surrogateescape")
        missing = _missing_round_trailers(_parse_trailers(message), run_id, slice_id, round_id)
        if missing:
            raise SchemaError("BAD_ROUND_TRAILER", f"Commit {sha[:10]} lacks {', '.join(missing)}", 69)


def audit_commit_chain(
    repo_dir: str,
    base_sha: str,
    tip_sha: str,
    allowed_patterns: Sequence[str],
    protected_patterns: Sequence[str],
    *,
    fail_on_smells: bool = False,
    allow_root_files: bool = False,
    allow_large_assets: Sequence[str] = (),
    commits: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    if not allowed_patterns:
        raise SchemaError("EMPTY_ALLOWED_SCOPE", "Allowed Scope list cannot be empty", 65)

    chain = verify_single_parent_chain(repo_dir, base_sha, tip_sha, allow_empty=False) if commits is None else list(commits)
    if not chain:
        raise SchemaError("EMPTY_CHAIN", "No commits to audit", 66)
    # Keep pending symlink checks in the same order as the diagnostics found during the diff walk.
    checks: List[str | Tuple[str, str, str]] = []
    touched_paths: set[str] = set()
    oversized_paths: set[str] = set()
    git = ["git", "--no-replace-objects", "-C", repo_dir]

    prev = base_sha
    for csha in chain:
        entries = _diff_trees_all_entries_with_oid(repo_dir, prev, csha)
        if not entries:
            checks.append(f"EMPTY_COMMIT_DIFF: commit {csha[:10]} has zero tree changes relative to parent")
        assets = dict(_large_asset_violations(
            git, ((path, mode, oid) for _, mode, path, oid in entries), allow_large_assets,
        ))
        oversized_paths.update(assets)
        for st_code, new_mode, rel_p, new_oid in entries:
            touched_paths.add(rel_p)
            ok, reason = check_path_scope(rel_p, allowed_patterns, protected_patterns, allow_root_files=allow_root_files)
            if not ok:
                checks.append(f"[{csha[:10]}:{st_code}] {reason}")
                continue
            if rel_p in assets and new_mode != "000000":
                checks.append(f"[{csha[:10]}] {assets[rel_p]}")
                continue
            if new_mode == "120000" and st_code != "D":
                checks.append((csha, rel_p, new_oid))
            if new_mode == "160000":
                checks.append(f"[{csha[:10]}] SUBMODULE_FORBIDDEN: gitlink mode 160000 not permitted ({rel_p})")
        prev = csha

    tip_entries = _audit_tip_entries(repo_dir, tip_sha, allowed_patterns, protected_patterns, touched_paths, allow_root_files)
    violations = _audit_object_contents(repo_dir, checks, [
        (path, oid) for path, oid in tip_entries if path not in oversized_paths
    ])

    added_lines = [] if oversized_paths else subprocess.check_output(
        [*git, "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv",
         "--no-renames", "-U0", base_sha, tip_sha],
        text=True,
        errors="replace",
    ).splitlines()
    smell_hits: List[str] = []
    for idx, ln in enumerate(added_lines, 1):
        if ln.startswith("+") and not ln.startswith("+++") and SMELL_RE.search(ln[1:]):
            smell_hits.append(f"diff+{idx}: {ln[1:].strip()}")

    if fail_on_smells and smell_hits:
        violations.extend(f"SMELL_REJECT: {h}" for h in smell_hits)

    return {
        "ok": len(violations) == 0,
        "commits": chain,
        "touched_paths": sorted(touched_paths),
        "violations": violations,
        "smell_warnings": smell_hits,
    }


def validate_scope(scope: Any) -> None:
    required = {"allowed", "protected"}
    optional = {"allow_root_files", "allow_large_assets"}
    if not isinstance(scope, dict) or required - scope.keys() or scope.keys() - required - optional:
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope requires allowed and protected with optional file exceptions", 64)
    for key in ("allowed", "protected", "allow_large_assets"):
        patterns = scope.get(key, [])
        if not isinstance(patterns, list) or not all(isinstance(p, str) and p.strip() for p in patterns):
            raise SchemaError("BAD_DISPATCH_SCOPE", f"scope.{key} must be a string array", 64)
    if not scope["allowed"]:
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope.allowed must be non-empty", 64)
    if not isinstance(scope.get("allow_root_files", False), bool):
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope.allow_root_files must be a boolean", 64)


def _cmd_check_staged(args: argparse.Namespace) -> int:
    git = ["git", f"--git-dir={args.git_dir}", f"--work-tree={args.work_tree}"]
    with open(args.scope_json, encoding="utf-8") as scope_file:
        scope = json.load(scope_file)
    validate_scope(scope)
    raw = subprocess.check_output([*git, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z"])
    if not raw:
        sys.stderr.write("BBX_PRECOMMIT_REJECT: No staged changes to commit.\n")
        return 1
    pending = []
    rejection = ""
    fields = iter(raw[:-1].split(b"\x00"))
    for meta, path in zip(fields, fields):
        _, mode, _, oid, status = meta.decode("ascii").split()
        rel_path = os.fsdecode(path)
        ok, reason = check_path_scope(
            rel_path, scope["allowed"], scope["protected"],
            allow_root_files=scope.get("allow_root_files", False),
        )
        if not ok:
            rejection = reason
            break
        if status != "D":
            pending.append((rel_path, mode, oid))

    for _, asset_rejection in _large_asset_violations(git, pending, scope.get("allow_large_assets", [])):
        rejection = asset_rejection
        break
    if rejection:
        sys.stderr.write(f"BBX_PRECOMMIT_REJECT: {rejection}\n")
        return 1
    return 0
