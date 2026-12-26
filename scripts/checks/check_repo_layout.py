#!/usr/bin/env python3
"""Check the layout and local artifacts of a working tree or exported snapshot."""

import argparse
from collections import deque
from dataclasses import asdict, dataclass
import errno
from fnmatch import fnmatchcase
import json
import math
import os
import re
from pathlib import Path, PurePosixPath
import stat

if __package__:
    from ._common import LOCAL_NOTES, nul_paths, run_git
else:
    from _common import LOCAL_NOTES, nul_paths, run_git


CONFIG = "repo-layout.json"
TOP_DIRS = frozenset({
    "docs", "scripts", "tests", "src", "lib", "app", "packages", "public", "config", "assets",
    ".agents", ".codex", ".github", "crates", "benches", "examples", "cmd", "internal", "pkg", "apps",
})
TOP_FILES = frozenset({
    "AGENTS.md", "ARCHITECTURE.md", "CHANGELOG.md", "CLAUDE.md", "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md", "GEMINI.md", "LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE", "README.md",
    "SECURITY.md", "Makefile", "Dockerfile", "Containerfile", "compose.yaml", "docker-compose.yml",
    ".dockerignore", ".editorconfig", ".gitattributes", ".gitignore", ".gitmodules", ".pre-commit-config.yaml",
    "doc-budgets.json", CONFIG, "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "uv.lock",
    "Pipfile", "Pipfile.lock", "poetry.lock", "tox.ini", "pytest.ini", "package.json", "package-lock.json",
    "pnpm-lock.yaml", "pnpm-workspace.yaml", "yarn.lock", "tsconfig.json", "jsconfig.json",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "go.work", "go.work.sum", "Gemfile", "Gemfile.lock",
    "moon.mod.json", "bun.lock", "bun.lockb", "justfile", "biome.json", "turbo.json",
    "CMakeLists.txt", "meson.build", "pom.xml", "build.gradle", "build.gradle.kts", "Package.swift",
})
TEMP_NAMES = frozenset({"tmp", ".tmp", ".task-tmp"})
CONFIG_FIELDS = {
    "allowed_top_dirs", "extra_top_dirs", "allowed_top_files", "extra_top_files",
    "forbidden_root_globs", "allow_ignored_escaping_dirs",
}


@dataclass(frozen=True)
class Finding:
    path: str
    code: str
    message: str
    fix: str

    def format(self):
        return f"{self.path}:1: [repo-layout] {self.message} -> Fix: {self.fix}"


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate configuration key")
    return result


def _finite_float(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number: {raw}")
    return value


def _valid_entry(field, value):
    if not isinstance(value, str) or not value or any(char in value for char in "\0\r\n"):
        return False
    if field == "allow_ignored_escaping_dirs":
        path = PurePosixPath(value)
        return value != "." and not path.is_absolute() and ".." not in path.parts and path.as_posix() == value
    return value not in {".", ".."} and "/" not in value


def _read_config(path, *, optional):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("configuration must be a regular file")
            config = json.load(
                stream, object_pairs_hook=_unique_object, parse_float=_finite_float, parse_constant=_finite_float,
            )
        if not isinstance(config, dict) or config.keys() - CONFIG_FIELDS:
            raise ValueError(f"expected a JSON object using these keys: {', '.join(sorted(CONFIG_FIELDS))}")
        for field, values in config.items():
            if not isinstance(values, list) or not all(_valid_entry(field, value) for value in values):
                raise ValueError(f"invalid path or list in {field}")
        return config
    except FileNotFoundError:
        if optional and not path.is_symlink():
            return {}
        raise
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _git(root, *args, data=None, allowed=(0,)):
    return run_git(
        root, *args, options=("-c", "core.fsmonitor=false"), data=data, allowed=allowed,
    )


def _ignored_top(root, paths, *, local_only=False):
    if not paths:
        return set()
    options = ("-c", f"core.excludesFile={os.devnull}") if local_only else ()
    data = b"".join(b"./" + os.fsencode(path) + b"\0" for path in paths)
    return {path.removeprefix("./").rstrip("/") for path in nul_paths(_git(
        root, *options, "check-ignore", "--no-index", "-z", "--stdin", data=data, allowed=(0, 1),
    ))}


def _top_findings(root, config, tracked=None):
    directories = TOP_DIRS if "allowed_top_dirs" not in config else set(config["allowed_top_dirs"])
    files = TOP_FILES if "allowed_top_files" not in config else set(config["allowed_top_files"])
    directories = directories.union(config.get("extra_top_dirs", ()))
    files = files.union(config.get("extra_top_files", ()))
    with os.scandir(root) as entries:
        types = {entry.name: (entry.is_dir(follow_symlinks=False), entry.is_symlink())
                 for entry in entries if entry.name != ".git"}

    local = TEMP_NAMES
    ignored = set()
    if tracked is not None:
        local = LOCAL_NOTES | TEMP_NAMES
        tracked_top = {path.split("/", 1)[0] for path in tracked}
        candidates = {name + "/" if is_dir else name for name, (is_dir, _) in types.items()
                      if name not in tracked_top}
        ignored = _ignored_top(root, {name for name in candidates if name.rstrip("/") not in local})
        ignored.update(_ignored_top(root, {name for name in candidates if name.rstrip("/") in local}, local_only=True))
    for name, (is_dir, is_link) in types.items():
        if name in ignored:
            continue
        if name in local:
            if tracked is None:
                yield Finding(name, "unisolated-local-path", "temporary path is present in the snapshot",
                              "move or remove this temporary path")
            else:
                yield Finding(name, "unisolated-local-path",
                              "local notes and temporary paths must be untracked and ignored",
                              "untrack this path and add a root rule to .git/info/exclude or .gitignore")
        elif any(fnmatchcase(name, pattern) for pattern in config.get("forbidden_root_globs", ())):
            yield Finding(name, "forbidden-root-path", "root entry matches forbidden_root_globs",
                          "move or remove this entry")
        elif tracked is None and name in LOCAL_NOTES:
            continue
        elif name not in (directories if is_dir else files) and not (is_link and name in directories):
            yield Finding(name, "unregistered-root-entry", "top-level entry is outside the repository layout",
                          "move it to an existing project directory or register it in repo-layout.json")


def _escapes(root, link):
    """Resolve links inside the working tree and stop as soon as a target leaves it."""
    parent = link.parent
    target = link.readlink()
    pending = deque()
    # A link chain beyond the filesystem traversal limit cannot resolve.
    for _ in range(40):
        if target.is_absolute():
            if not target.is_relative_to(root):
                return True
            parent, target = root, target.relative_to(root)
        pending.extendleft(reversed(target.parts))
        while pending:
            part = pending.popleft()
            if part == "..":
                if parent == root:
                    return True
                parent = parent.parent
                continue
            entry = parent / part
            try:
                target = entry.readlink()
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOENT, errno.ENOTDIR):
                    raise
                parent = entry
            else:
                break
        else:
            return False
    return False


def _link_finding(path):
    return Finding(path.as_posix(), "escaping-symlink", "symbolic link points outside the repository",
                   "replace it with a repository-relative link to a target inside the working tree")


def _worktree_findings(root, paths):
    # Index entries can have a directory replaced by a symlink in the working tree.
    entries = {Path(path) for path in paths}
    parents = {parent for path in entries for parent in path.parents}
    directories = {Path(".")}
    for path in sorted(entries | parents):
        if path.parent not in directories:
            continue
        try:
            mode = (root / path).lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode):
            directories.add(path)
        elif stat.S_ISLNK(mode) and _escapes(root, root / path):
            yield _link_finding(path)


def _escaping_links(root, directory, allowed=()):
    pending = [directory]
    while pending:
        path = pending.pop()
        if path in allowed:
            continue
        with os.scandir(root / path) as entries:
            children = sorted(entries, key=lambda item: item.name)
        for entry in children:
            child = path / entry.name
            if entry.is_symlink():
                if _escapes(root, root / child):
                    yield child
            elif entry.is_dir(follow_symlinks=False):
                pending.append(child)


def _ignored_findings(root, config):
    allowed = {Path(path) for path in config.get("allow_ignored_escaping_dirs", ())}
    ignored = nul_paths(_git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"))
    for name in ignored:
        if not name.endswith("/"):
            continue
        directory = Path(name)
        if any(parent in allowed for parent in directory.parents):
            continue
        example = next((link for link in _escaping_links(root, directory, allowed)
                        if not re.search(r"(?:^|/)\.?venv/bin/python(?:\d+(?:\.\d+)?)?$", link.as_posix())), None)
        if example is not None:
            yield Finding(directory.as_posix(), "ignored-directory-escapes",
                          f"ignored directory contains a symbolic link outside the repository ({example.as_posix()!r})",
                          "remove the external link or register the trusted directory in "
                          "repo-layout.json under allow_ignored_escaping_dirs")


def _git_findings(root, config):
    tracked = set(nul_paths(_git(root, "ls-files", "--cached", "-z")))
    untracked = set(nul_paths(_git(root, "ls-files", "--others", "--exclude-standard", "-z")))
    yield from _top_findings(root, config, tracked)
    yield from _worktree_findings(root, tracked | untracked)
    yield from _ignored_findings(root, config)


def _snapshot_findings(root, config):
    yield from _top_findings(root, config)
    for path in _escaping_links(root, Path(".")):
        yield _link_finding(path)


def main(argv=None, *, default_root=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="allowed_top_* replaces defaults, extra_top_* adds names, forbidden_root_globs matches visible "
               "root entries, and allow_ignored_escaping_dirs lists repository-relative ignored directories.",
    )
    parser.add_argument("--root", type=Path, default=default_root or Path(__file__).resolve().parents[2],
                        help="Git working tree or exported snapshot root")
    parser.add_argument("--config", type=Path, help=f"configuration path relative to --root (default: {CONFIG})")
    parser.add_argument("--json", action="store_true", help="emit an object with ok and findings fields")
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        if not root.is_dir():
            raise ValueError(f"expected a directory at {root}")
        has_git = os.path.lexists(root / ".git")
        if has_git:
            git_root = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel")).removesuffix("\n")).resolve()
            if root != git_root:
                raise ValueError(f"choose the Git working tree root at {git_root}")
        config_path = root / (args.config if args.config is not None else CONFIG)
        config = _read_config(config_path, optional=args.config is None)
        checks = _git_findings if has_git else _snapshot_findings
        findings = sorted(checks(root, config), key=lambda item: (item.path, item.code))
        status = int(bool(findings))
    except (OSError, RuntimeError, ValueError) as exc:
        findings = [Finding(".", "check-error", str(exc),
                            "check the root directory, Git metadata and layout configuration")]
        status = 2
    if args.json:
        print(json.dumps({"ok": status == 0, "findings": [asdict(finding) for finding in findings]}))
    else:
        for finding in findings:
            print(finding.format())
    return status


if __name__ == "__main__":
    raise SystemExit(main())
