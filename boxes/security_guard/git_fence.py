"""Validate a self-contained Git administration directory before using its objects."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from vocab.errors import BbxError


_OBJECT_OVERRIDES = (
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
)
_ALTERNATES = ("alternates", "http-alternates")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_REGULAR = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _entry(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _check_admin(fd: int) -> None:
    for name in ("HEAD", "config"):
        entry = _entry(fd, name)
        if entry is None or not stat.S_ISREG(entry.st_mode):
            raise ValueError(f"Git {name} must be a local regular file")
    if _entry(fd, "commondir") is None:
        return
    common = os.open("commondir", _REGULAR, dir_fd=fd)
    with os.fdopen(common, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode) or stream.read(5) not in (b".", b".\n", b".\r\n"):
            raise ValueError("Git common directory must be the selected directory")


def _check_objects(fd: int) -> None:
    for name in os.listdir(fd):
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISREG(entry.st_mode) and name.casefold() not in {"info", "pack"}:
            continue
        if not stat.S_ISDIR(entry.st_mode):
            raise ValueError("Git object directories must be local directories")
        child = os.open(name, _DIRECTORY, dir_fd=fd)
        try:
            if name.casefold() == "info" and any(_entry(child, alternate) is not None for alternate in _ALTERNATES):
                raise ValueError("Git object alternates are forbidden")
            for member in os.listdir(child):
                if not stat.S_ISREG(os.stat(member, dir_fd=child, follow_symlinks=False).st_mode):
                    raise ValueError("Git object entries must be local regular files")
        finally:
            os.close(child)


def check_git_fence(repo_git: Path) -> None:
    """Require a local Git directory with an independent object store."""
    if any(name in os.environ for name in _OBJECT_OVERRIDES):
        raise BbxError("git_fence", "ALTERNATES_DENY", "Git directory and object store overrides must be unset")
    try:
        fd = os.open(Path(repo_git), _DIRECTORY)
        try:
            _check_admin(fd)
            objects = os.open("objects", _DIRECTORY, dir_fd=fd)
            try:
                _check_objects(objects)
            finally:
                os.close(objects)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        raise BbxError("git_fence", "GIT_DIRECTORY_DENY", f"Unsafe Git directory {repo_git}. {exc}") from exc
