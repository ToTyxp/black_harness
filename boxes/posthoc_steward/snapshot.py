"""Materialize clean committed Git trees outside the working tree without export-ignore loss."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess

from .store import PatrolStoreError

_COMMIT_HEX = frozenset("0123456789abcdefABCDEF")


@dataclass(frozen=True)
class MaterializedSnapshot:
    repo: Path
    ref: str
    oid: str
    tree_dir: Path


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_GRAFT_FILE="",
        GIT_CONFIG_NOSYSTEM="1",
    )
    return env


def run_git(repo: Path, *args: str, timeout: int = 30, allowed_codes: tuple[int, ...] = (0,)) -> bytes:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        env=git_env(),
    )
    if proc.returncode not in allowed_codes:
        detail = os.fsdecode(proc.stderr).strip() or f"git {args[0]} exited with {proc.returncode}"
        raise PatrolStoreError(detail)
    return proc.stdout


def resolve_git_toplevel(path: Path | str) -> Path:
    start = Path(path).expanduser().resolve()
    if not start.exists():
        raise PatrolStoreError(f"Repository path does not exist: {start}")
    out = run_git(start, "rev-parse", "--show-toplevel")
    return Path(os.path.realpath(os.fsdecode(out).removesuffix("\n")))


def _verify_commit(repo: Path, ref: str) -> str | None:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        env=git_env(),
    )
    if proc.returncode != 0:
        return None
    oid = proc.stdout.decode("ascii", "replace").strip().lower()
    if len(oid) in (40, 64) and all(ch in _COMMIT_HEX for ch in oid):
        return oid
    return None


def resolve_default_branch_oid(repo: Path) -> tuple[str, str]:
    """Resolve (ref_name, commit_oid) preferring local main/master, then origin/HEAD, then HEAD."""
    candidates: list[str] = ["refs/heads/main", "refs/heads/master"]
    sym = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), "symbolic-ref", "-q", "refs/remotes/origin/HEAD"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        env=git_env(),
    )
    if sym.returncode == 0 and sym.stdout.strip():
        remote_head = sym.stdout.strip()
        local_equiv = "refs/heads/" + remote_head.removeprefix("refs/remotes/origin/")
        if local_equiv not in candidates:
            candidates.insert(0, local_equiv)
        candidates.append(remote_head)
    candidates.append("HEAD")
    for ref in candidates:
        oid = _verify_commit(repo, ref)
        if oid:
            return ref, oid
    raise PatrolStoreError(f"Repository has no resolvable commits: {repo}")


def first_parent_distance(repo: Path, base_oid: str, head_oid: str) -> tuple[str, int]:
    """Return ('uninitialized'|'same'|'diverged'|'advanced', count)."""
    if not base_oid:
        return "uninitialized", 0
    if base_oid.lower() == head_oid.lower():
        return "same", 0
    if _verify_commit(repo, base_oid) is None:
        return "diverged", 0
    anc = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo), "merge-base", "--is-ancestor", base_oid, head_oid],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
        env=git_env(),
    )
    if anc.returncode != 0:
        return "diverged", 0
    out = run_git(repo, "rev-list", "--first-parent", "--count", f"{base_oid}..{head_oid}")
    return "advanced", int(out.decode("ascii").strip() or "0")


def blob_oid_at_commit(repo: Path, commit_oid: str, rel_path: str) -> str | None:
    record = run_git(repo, "ls-tree", "-z", commit_oid, "--", rel_path)
    metadata, sep, name = record.partition(b"\t")
    if not sep or name != os.fsencode(rel_path) + b"\0":
        return None
    mode, kind, digest = metadata.split()
    if kind != b"blob" or mode not in (b"100644", b"100755"):
        return None
    return digest.decode("ascii")


def materialize_commit_tree(repo: Path, commit_oid: str, target_dir: Path, *, ref: str = "HEAD", init_git: bool = False) -> MaterializedSnapshot:
    """Materialize a committed tree via ls-tree + cat-file --batch (immune to export-ignore and dirty worktrees)."""
    canon_repo = resolve_git_toplevel(repo)
    target = target_dir.resolve()
    if target.is_relative_to(canon_repo):
        raise PatrolStoreError("Materialized snapshot directory must be outside the source repository")
    target.mkdir(mode=0o700, parents=True, exist_ok=True)

    raw_entries = run_git(canon_repo, "ls-tree", "-r", "-z", commit_oid, timeout=60)
    entries = [item for item in raw_entries.split(b"\0") if item]
    symlinks: list[Path] = []

    with subprocess.Popen(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(canon_repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=git_env(),
    ) as reader:
        assert reader.stdin is not None and reader.stdout is not None
        for entry in entries:
            metadata, name_bytes = entry.split(b"\t", 1)
            mode, _, blob = metadata.split()
            rel_str = os.fsdecode(name_bytes)
            rel_parts = Path(rel_str).parts
            if not rel_parts or ".." in rel_parts or ".git" in rel_parts or Path(rel_str).is_absolute():
                raise PatrolStoreError(f"Unsafe path in committed tree: {rel_str!r}")
            dest = target / rel_str
            dest.parent.mkdir(parents=True, exist_ok=True)
            if mode == b"160000":
                dest.mkdir(exist_ok=True)
                continue
            reader.stdin.write(blob + b"\n")
            reader.stdin.flush()
            header = reader.stdout.readline().split()
            if len(header) != 3 or header[:2] != [blob, b"blob"]:
                raise PatrolStoreError(f"Missing Git blob for {rel_str!r}")
            size = int(header[2])
            if mode == b"120000":
                link_target = os.fsdecode(reader.stdout.read(size))
                if reader.stdout.read(1) != b"\n":
                    raise PatrolStoreError(f"Malformed symlink blob for {rel_str!r}")
                if Path(link_target).is_absolute():
                    continue
                dest.symlink_to(link_target)
                symlinks.append(dest)
            else:
                with dest.open("xb") as stream:
                    remaining = size
                    while remaining > 0:
                        chunk = reader.stdout.read(min(remaining, 65536))
                        if not chunk:
                            raise PatrolStoreError(f"Truncated Git blob for {rel_str!r}")
                        stream.write(chunk)
                        remaining -= len(chunk)
                if reader.stdout.read(1) != b"\n":
                    raise PatrolStoreError(f"Malformed blob trailer for {rel_str!r}")
                if mode == b"100755":
                    dest.chmod(0o755)
        reader.stdin.close()
        err = reader.stderr.read() if reader.stderr else b""
    if reader.returncode != 0:
        raise PatrolStoreError(os.fsdecode(err).strip() or "git cat-file --batch failed")

    for link in symlinks:
        try:
            resolved = link.resolve()
        except OSError:
            link.unlink(missing_ok=True)
            continue
        if not resolved.is_relative_to(target):
            link.unlink(missing_ok=True)

    if init_git:
        init_env = {**git_env(), "GIT_CONFIG_GLOBAL": os.devnull}
        git_base = [
            "git",
            "-C",
            str(target),
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "user.name=BBX Steward",
            "-c",
            "user.email=steward@bbx.local",
        ]
        subprocess.run([*git_base, "init", "-q", "--template="], env=init_env, check=True, capture_output=True, timeout=20)
        subprocess.run([*git_base, "add", "-f", "--", "."], env=init_env, check=True, capture_output=True, timeout=30)
        subprocess.run(
            [*git_base, "commit", "-q", "--allow-empty", "-m", f"snapshot {commit_oid}"],
            env=init_env,
            check=True,
            capture_output=True,
            timeout=30,
        )

    return MaterializedSnapshot(repo=canon_repo, ref=ref, oid=commit_oid, tree_dir=target)
