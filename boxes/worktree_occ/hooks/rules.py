"""Scope, blob and commit rules shared by the hooks and the host audit."""

import fnmatch
import posixpath
import re
import unicodedata

MAX_BLOB_BYTES = 2 * 1024 * 1024
TRAILERS = ("BBX-Run", "BBX-Slice", "BBX-Round")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
HEADER = re.compile(r"(?:feat|fix|refactor|test|docs|chore)\(([^)]+)\): \S.*")
TRAILER = re.compile(r"^\s*(BBX-(?:Run|Slice|Round))\s*:", re.IGNORECASE)


def fold(path):
    return unicodedata.normalize("NFD", path).casefold()


def repo_path(path):
    if (not isinstance(path, str) or not path or path.startswith("~") or "\0" in path or "\\" in path
            or any(part in ("", ".", "..") for part in path.split("/"))):
        raise ValueError(f"Invalid repository-relative path {path!r}")
    return path


def scope_patterns(patterns):
    if not isinstance(patterns, (list, tuple)) or any(not isinstance(pattern, str) for pattern in patterns):
        raise ValueError("Scope patterns must be a string array")
    normalized = []
    for pattern in patterns:
        pattern = pattern.strip()
        normalized.append(repo_path(pattern.rstrip("/")) + ("/**" if pattern.endswith("/") else ""))
    return normalized


def matches(path, pattern):
    parts = path.split("/")
    offsets = {0}
    for component in pattern.split("/"):
        if component == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {offset + 1 for offset in offsets if offset < len(parts)
                       and (parts[offset] == component or fnmatch.fnmatchcase(parts[offset], component))}
        if not offsets:
            return False
    return len(parts) in offsets


def check_path(path, scope):
    repo_path(path)
    if any(fold(part) in (".git", ".jj") for part in path.split("/")) or fold(path.split("/")[0]) == ".task-tmp":
        raise ValueError(f"Managed metadata cannot be committed: {path}")
    if any(matches(fold(path), fold(pattern)) for pattern in scope["protected"]):
        raise ValueError(f"Protected path: {path}")
    allowed = [fold(pattern) for pattern in scope["allowed"]]
    folded = fold(path)
    if not ("**" in allowed or folded in allowed
            or "/" in path and any(matches(folded, pattern) for pattern in allowed)):
        raise ValueError(f"Path outside allowed scope: {path}")


def raw_changes(output):
    fields = iter(output.removesuffix(b"\0").split(b"\0")) if output else iter(())
    for metadata in fields:
        _, mode, _, oid, _ = metadata.split()
        yield next(fields).decode(errors="surrogateescape"), mode, oid


def check_changes(changes, scope, git):
    blobs = {}
    for path, mode, oid in changes:
        check_path(path, scope)
        if mode == b"160000":
            raise ValueError(f"Gitlinks cannot be introduced or updated: {path}")
        if mode != b"000000":
            blobs[oid] = path
    for oid, size in read_blob_sizes(blobs, git).items():
        if size > MAX_BLOB_BYTES:
            raise ValueError(f"Git blob exceeds 2 MiB: {blobs[oid]}")
    for path, mode, oid in changes:
        if mode == b"120000":
            target = git("cat-file", "blob", oid.decode("ascii")).decode(errors="surrogateescape")
            joined = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
            if not target or target.startswith(("/", "~")) or joined == ".." or joined.startswith("../"):
                raise ValueError(f"Symlink escapes the checkout: {path}")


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


def body_lines(message, identity, *, stamp=False):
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
    fields = [line.partition(":") for line in body]
    if [key for key, _, _ in fields] != ["Intent", "Approach", "Verify"]:
        raise ValueError("Commit body requires Intent, Approach and Verify lines in order")
    if any(not value.startswith(" ") or not value.strip() for _, _, value in fields):
        raise ValueError("Each commit body field requires a value")
    return lines if actual else [*lines, "", *expected]
