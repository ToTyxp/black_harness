"""Shared BBX schema types and repository path validation."""

import posixpath
import re

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MODULE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

HARD_PROTECTED_PREFIXES = (".git/", ".agents/", ".task-tmp/")
HARD_PROTECTED_EXACT = {".git", ".agents", ".task-tmp"}


class SchemaError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 65) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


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
