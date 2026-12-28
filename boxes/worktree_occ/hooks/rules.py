"""Scope, blob and commit rules shared by the hooks and the host audit."""

from functools import lru_cache
import posixpath
import re

from contracts.policies.guard_policy import load_guard_policy
from contracts.primitives.path_rules import (
    allows_path, compile_scope, fold, is_metadata_path, matches_path_globs, repo_path,
)

MAX_BLOB_BYTES = load_guard_policy().limits.max_blob_bytes
_MIB = 1 << 20
BLOB_LIMIT = f"{MAX_BLOB_BYTES // _MIB} MiB" if MAX_BLOB_BYTES % _MIB == 0 else f"{MAX_BLOB_BYTES} bytes"
F3_FORMAT = "Format: f3-pure-git"
TRAILERS = ("BBX-Run", "BBX-Slice", "BBX-Round")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
HEADER = re.compile(r"(?:feat|fix|refactor|test|docs|chore)\(([^)]+)\): \S.*")
TRAILER = re.compile(r"^\s*(BBX-(?:Run|Slice|Round))\s*:", re.IGNORECASE)


def check_path(path, scope):
    repo_path(path)
    if is_metadata_path(path):
        raise ValueError(f"Managed metadata cannot be committed: {path}")
    if matches_path_globs(path, scope["protected"]):
        raise ValueError(f"Protected path: {path}")
    if not allows_path(path, compile_scope(scope["allowed"])):
        raise ValueError(f"Path outside allowed scope: {path}")


def raw_changes(output):
    fields = iter(output.removesuffix(b"\0").split(b"\0")) if output else iter(())
    for metadata in fields:
        _, mode, _, oid, _ = metadata.split()
        yield next(fields).decode(errors="surrogateescape"), mode, oid


def check_changes(changes, scope, git, *, tree_oid):
    changes = tuple(changes)
    blobs = {}
    for path, mode, oid in changes:
        check_path(path, scope)
        if mode == b"160000":
            raise ValueError(f"Gitlinks cannot be introduced or updated: {path}")
        if mode != b"000000":
            blobs[oid] = path
    for oid, size in read_blob_sizes(blobs, git).items():
        if size > MAX_BLOB_BYTES:
            raise ValueError(f"Git blob exceeds {BLOB_LIMIT}: {blobs[oid]}")

    @lru_cache(maxsize=128)
    def read_target(oid):
        return git("cat-file", "blob", oid.decode("ascii")).decode(errors="surrogateescape")

    links = [(path, oid) for path, mode, oid in changes if mode == b"120000"]
    if links:
        staged = tree_oid is None
        entries = _link_entries(_index_entries(git) if staged else _tree_entries(git, tree_oid))
        for path, oid in links:
            _check_link(path, oid, entries, scope, read_target, staged)


def _index_entries(git):
    for row in git("ls-files", "--stage", "--full-name", "-z", "--", ":/").split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, oid, stage = header.split()
        if stage != b"0":
            raise ValueError("Unmerged index entry")
        yield name.decode(errors="surrogateescape"), mode, oid


def _tree_entries(git, tree_oid):
    # Resolve unchanged targets against the frozen tree, independent of the checkout index.
    for row in git("ls-tree", "-r", "--full-tree", "-z", tree_oid).split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, _, oid = header.split()
        yield name.decode(errors="surrogateescape"), mode, oid


def _link_entries(files):
    entries = {}
    for path, mode, oid in files:
        key = fold(path)
        if key in entries:
            raise ValueError(f"Ambiguous symlink resolution: {path}")
        entries[key] = mode, oid
        # A descendant proves this prefix is a directory.
        parent = posixpath.dirname(key)
        while parent:
            if parent in entries:
                if entries[parent][0] != b"040000":
                    raise ValueError(f"Ambiguous symlink resolution: {path}")
                break
            entries[parent] = b"040000", None
            parent = posixpath.dirname(parent)
    return entries


def _check_link(path, oid, entries, scope, read_target, staged):
    parts = path.split("/")[:-1]
    pending = []
    for _ in range(40):
        target = read_target(oid)
        if not target or len(target) > 4096 or "\0" in target or target.startswith(("/", "~")):
            raise ValueError(f"Symlink escapes the checkout: {path}")
        pending.extend(reversed(target.split("/")))
        joined = posixpath.normpath("/".join([*parts, *reversed(pending)]))
        if joined == ".." or joined.startswith("../"):
            raise ValueError(f"Symlink escapes the checkout: {path}")
        check_path(joined, scope)
        # Expand each link before processing any subsequent '..' component.
        while pending:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if not parts:
                    raise ValueError(f"Symlink escapes the checkout: {path}")
                parts.pop()
                continue
            current = repo_path("/".join([*parts, part]))
            if is_metadata_path(current) or matches_path_globs(current, scope["protected"]):
                raise ValueError(f"Protected path: {current}")
            entry = entries.get(fold(current))
            if entry is None:
                if not staged or pending:
                    raise ValueError(f"Unresolved symlink target: {current}")
            elif entry[0] == b"120000":
                oid = entry[1]
                break
            elif entry[0] == b"160000" or (pending and entry[0] != b"040000"):
                raise ValueError(f"Invalid symlink traversal: {current}")
            parts.append(part)
        else:
            check_path("/".join(parts), scope)
            return
    raise ValueError(f"Symlink cycle or too many links: {path}")


def read_blob_sizes(blobs, git):
    if not blobs:
        return {}
    output = git("cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                 input=b"\n".join(blobs) + b"\n")
    sizes = {}
    for row in output.splitlines():
        oid, kind, size = row.split()
        if kind != b"blob" or oid not in blobs:
            raise ValueError(f"Unexpected staged Git object: {row!r}")
        sizes[oid] = int(size)
    if sizes.keys() != blobs.keys():
        raise ValueError("Missing staged Git objects")
    return sizes


def body_lines(message, identity, *, stamp=False, legacy=False):
    if any(not IDENTIFIER.fullmatch(value) or ".." in value or value.endswith(".lock") for value in identity):
        raise ValueError("Invalid BBX round identity")
    lines = [line for line in message.splitlines() if not line.startswith("#")]
    while lines and not lines[-1].strip():
        lines.pop()
    header = HEADER.fullmatch(lines[0]) if lines else None
    if not header or header.group(1) != identity[1]:
        raise ValueError(f"Commit title must use slice {identity[1]}")
    expected = [f"{key}: {value}" for key, value in zip(TRAILERS, identity)]
    actual = [line for line in lines if TRAILER.match(line)]
    if actual and (actual != expected or lines[-3:] != expected or len(lines) < 4 or lines[-4].strip()):
        raise ValueError("BBX trailers must match the current round and be the final trailer block")
    if not actual and not stamp:
        raise ValueError("Missing BBX round trailers")
    body = [line for line in (lines[1:-4] if actual else lines[1:]) if line.strip()]
    if not legacy:
        if not body or body.pop() != F3_FORMAT:
            raise ValueError(f"Commit body must end with {F3_FORMAT}")
    fields = [line.partition(":") for line in body]
    if [key for key, _, _ in fields] != ["Intent", "Approach", "Verify"]:
        raise ValueError("Commit body requires Intent, Approach and Verify lines in order")
    if any(not value.startswith(" ") or not value.strip() for _, _, value in fields):
        raise ValueError("Each commit body field requires a value")
    return lines if actual else [*lines, "", *expected]
