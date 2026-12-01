#!/usr/bin/env python3
"""BBX V9.0 Git isolation, APFS CoW clones, Seatbelt sandboxed verification, and linear replay.

Frozen interface contract shared by bbx.py, bbx_ledger.py, and V9 tests.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
import ctypes
from datetime import datetime, timezone
import errno
from functools import cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple
import unicodedata
from uuid import uuid4

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import bbx_ledger as ledger
from bbx_hook_events import compact_line
from bbx_pool_home import lock_file, private_dir, read_json
import bbx_schema as schema
from guards import git_fence
from guards.defaults import DEFAULT_VERIFY_TIMEOUT_SEC
from guards.policy import BBX_RUNS_ROOT, REVIEW_SANDBOX_PREFIX, review_sandbox_cwd

STAGED_REF_PREFIX = "refs/bbx/v9/staged"
IMPORTED_REF_PREFIX = "refs/bbx/v9/imported"
RECAST_REF_PREFIX = "refs/bbx/v9/recast"
RUNS = Path(BBX_RUNS_ROOT).expanduser().resolve()
RUNTIME = Path(__file__).resolve().parent
STEP_DIR = ".task-tmp/step-repo.git"
STEP_REF = "refs/heads/step"
EMPTY_GIT_STAT = "0 files changed"
UNAVAILABLE_GIT_STAT = "Git 统计不可用"
RECAST_PENDING_FILE = ".recast-pending.json"
RECAST_NOTES_FILE = "recast-notes.md"
RECAST_NOTES_BACKUP = ".recast-notes-backup"
VERIFY_TAIL_BYTES = 16 * 1024
ZERO_TESTS = re.compile(
    rb"^(?:[ \t]*(?:Ran\s+0\s+tests\b|collected\s+0\s+items\b)"
    rb"|(?:1\.\.0|# tests 0|(?:\xe2\x84\xb9|i)[ \t]+tests[ \t]+0)[ \t\r]*$)"
)
ANSI_ESCAPE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")


def _reject(code, message):
    raise schema.SchemaError(code, message)


def _git(repo, *args, env=None, **kwargs):
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args], check=True,
        env={**(os.environ if env is None else env), "GIT_GRAFT_FILE": ""}, **kwargs,
    )


def _git_bytes(repo, *args):
    return _git(repo, *args, stdout=subprocess.PIPE).stdout


def _git_text(repo, *args):
    return os.fsdecode(_git_bytes(repo, *args)).removesuffix("\n")


def _oid(oid):
    if not isinstance(oid, str) or not schema.HEX40_RE.fullmatch(oid):
        _reject("BAD_SHA", f"Expected a full commit OID, got {oid!r}")
    return oid


def receipt_git_stat(repo, workspace, expected, head):
    """Summarize the round's diff from the host or the worker's step repository."""
    if not all(isinstance(sha, str) and schema.HEX40_RE.fullmatch(sha.lower()) for sha in (expected, head)):
        return UNAVAILABLE_GIT_STAT
    expected, head = expected.lower(), head.lower()
    if expected == head:
        return EMPTY_GIT_STAT

    targets = [(repo, ())] if repo else []
    if workspace:
        step_repo = Path(workspace).resolve() / STEP_DIR
        if step_repo.is_dir():
            targets.append((workspace, (f"--git-dir={step_repo}",)))
    for cwd, target in targets:
        try:
            output = _git(
                cwd, *target, "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv",
                "--no-color", "--no-relative", "--stat=120,80,5", f"{expected}..{head}", "--",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            continue
        if not (lines := output.splitlines()):
            return EMPTY_GIT_STAT
        *rows, short = lines
        files = [line.rsplit(" | ", 1)[0].strip() for line in rows if " | " in line]
        if any(line.strip() == "..." for line in rows):
            files.append("…")
        short = short.strip()
        return compact_line(f"{short} ({', '.join(files)})" if files else short) or EMPTY_GIT_STAT
    return UNAVAILABLE_GIT_STAT


def _primary(repo):
    return Path(schema.workspace_root(str(repo)))


def _repo_runs(repo):
    root = _primary(repo)
    key = hashlib.sha1(os.fsencode(root)).hexdigest()[:8]
    return RUNS / f"{root.name}-{key}"


def _managed_path(repo, path):
    root = _repo_runs(repo)
    if path.resolve() != path or path == root or not path.is_relative_to(root) or _primary(repo).is_relative_to(path):
        _reject("MANAGED_PATH_DENY", f"Unsafe managed path: {path}")
    return path


def _clone_binding(repo, wt):
    relative = _managed_path(repo, wt).relative_to(_repo_runs(repo))
    if len(relative.parts) != 2 or not relative.name.startswith("wt-"):
        _reject("WORKER_PATH_DENY", f"Unrecognized slice clone path: {wt}")
    run_id, name = relative.parts
    return ledger._identifier(run_id), ledger._identifier(name.removeprefix("wt-"))


def staged_ref(run_id: str, slice_id: str) -> str:
    return f"{STAGED_REF_PREFIX}/{ledger._identifier(run_id)}/{ledger._identifier(slice_id)}"


def imported_ref(run_id: str, slice_id: str) -> str:
    return f"{IMPORTED_REF_PREFIX}/{ledger._identifier(run_id)}/{ledger._identifier(slice_id)}"


def branch_ref(repo: Path | str, branch: str) -> str:
    short = branch.removeprefix("refs/heads/")
    if short.casefold() == "main":
        _reject("MAIN_BRANCH_DENY", "A child or worker target must be a branch other than main")
    ref = f"refs/heads/{short}"
    if not short or short.startswith(("-", "refs/")) or short == "HEAD" or subprocess.run(
        ["git", "-C", str(repo), "check-ref-format", ref], capture_output=True,
    ).returncode:
        _reject("BAD_BRANCH", f"Invalid branch name: {branch!r}")
    return ref


def _child_path(repo, ref):
    short = ref.removeprefix("refs/heads/feat/")
    if not ref.startswith("refs/heads/feat/"):
        _reject("BAD_CHILD_BRANCH", "Child operations require a feat/* branch")
    if len(short) > 80 or short.casefold().startswith("child-") or short in (".", "..") or not re.fullmatch(
        r"[A-Za-z0-9._-]+", short,
    ):
        stem = re.sub(r"[^A-Za-z0-9._-]+", "-", short).strip("._-") or "branch"
        digest = hashlib.sha256(os.fsencode(ref)).hexdigest()[:16]
        short = f"child-{stem[:57]}-{digest}"
    return _managed_path(repo, _repo_runs(repo) / "children" / short)


def _managed_child(repo, ref, path):
    for checkout, branch in schema._worktree_records(str(repo)):
        existing = Path(checkout)
        if branch == ref:
            if existing.parent != path.parent or not existing.is_dir():
                _reject("CHILD_PATH_OCCUPIED", f"Branch {ref} is checked out outside the managed child directory")
            return _managed_path(repo, existing)
    if path.exists():
        _reject("CHILD_PATH_OCCUPIED", f"Managed child path is occupied: {path}")
    return None


def child_create(repo: Path | str, branch: str) -> Dict[str, Any]:
    """Create or reuse a managed feat/* child with an identity in the common Git directory."""
    repo = _primary(repo)
    ref = branch_ref(repo, branch)
    path = _child_path(repo, ref)
    short = ref.removeprefix("refs/heads/")
    with schema.acquire_shared_locks(str(repo)):
        schema.require_direct_branch(str(repo), ref)
        existing = _managed_child(repo, ref, path)
        if existing is None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if schema._git_ref_oid(str(repo), ref):
                _git(repo, "worktree", "add", "--quiet", "--", str(path), short)
            else:
                # A missing ref can leave metadata behind after an interrupted or external deletion.
                ledger.remove_branch_instance(repo, ref)
                _git(repo, "worktree", "add", "--quiet", "-b", short, "--", str(path), schema.MAIN_REF)
        else:
            path = existing
        return {"child_wt": str(path), "branch": short, "target_ref": ref,
                "base_sha": _git_text(repo, "rev-parse", "--verify", ref),
                "instance_id": ledger.ensure_branch_instance(repo, ref)}


def _worker_config():
    return {
        "user.name": os.environ.get("BBX_WORKER_GIT_NAME", schema.DEFAULT_WORKER_NAME),
        "user.email": os.environ.get("BBX_WORKER_GIT_EMAIL", schema.DEFAULT_WORKER_EMAIL),
        "commit.gpgsign": "false", "maintenance.auto": "false", "gc.auto": "0",
    }


def _ensure_commit(repo, source, base):
    if not schema._git_ref_oid(str(repo), f"{base}^{{commit}}"):
        _git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", str(source), base)


def _check_object_store(repo_git):
    git_fence.check_local_git_directory(repo_git)
    objects = repo_git / "objects"
    if objects.is_symlink() or not objects.is_dir() or (objects / "info").is_symlink() or any(
        os.path.lexists(objects / "info" / name) for name in git_fence.GIT_ALTERNATE_FILES
    ):
        _reject("ALTERNATES_DENY", f"Git objects must be self-contained: {objects}")
    if os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES") or os.environ.get("GIT_OBJECT_DIRECTORY"):
        _reject("ALTERNATES_DENY", "Git object store overrides must be unset")
    return objects


def _clone_step_objects(wt, step_git, base):
    source = _check_object_store(wt / ".git")
    _git(wt, "init", "--bare", "--quiet", "--template=", str(step_git))
    objects = _check_object_store(step_git)
    if source.stat().st_dev != objects.stat().st_dev:
        raise OSError("CoW step objects must be on the same volume")
    for src in source.rglob("*"):
        if not stat.S_ISREG(src.lstat().st_mode):
            continue
        dest = objects / src.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["/bin/cp", "-c", src, dest], check=True, capture_output=True)
        if dest.stat().st_nlink != 1:
            raise OSError("CoW step objects must be independent files")
    _git(step_git, "rev-list", "--objects", "-n", "1", base,
         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _init_step_repo(repo, wt, step_git, base, run_id, slice_id):
    if sys.platform == "darwin":
        try:
            _clone_step_objects(wt, step_git, base)
        except (OSError, subprocess.CalledProcessError):
            if step_git.is_dir():
                shutil.rmtree(step_git)
    if not step_git.is_dir():
        _git(repo, "clone", "--bare", "--no-local", "--quiet", "--template=", str(repo), str(step_git))
        _ensure_commit(step_git, repo, base)
    _check_object_store(step_git)
    _git(step_git, "update-ref", "--no-deref", STEP_REF, base)
    _git(step_git, "symbolic-ref", "HEAD", STEP_REF)
    _git(step_git, f"--work-tree={wt}", "read-tree", base)
    for key, value in {
        **_worker_config(), "core.hooksPath": str(RUNTIME / "hooks"),
        "bbx.runId": run_id, "bbx.sliceId": slice_id,
    }.items():
        _git(step_git, "config", "--local", key, value)


def _install_wrapper(wt):
    wrapper = wt / ".task-tmp" / "bbx-step-git"
    wrapper.unlink(missing_ok=True)
    shutil.copyfile(RUNTIME / "bbx-step-git.sh", wrapper)
    wrapper.chmod(0o755)


def _require_exact_clone_entry(path):
    if path.name not in os.listdir(path.parent):
        _reject("CLONE_BINDING_MISMATCH", f"Managed clone path spelling differs from its directory entry: {path}")


def _resume_slice_clone(repo, wt, branch, base, run_id, slice_id, scope):
    try:
        _require_exact_clone_entry(wt.parent)
        _require_exact_clone_entry(wt)
        _require_clone_origin(repo, wt)
        if (_git_text(wt, "symbolic-ref", "--no-recurse", "-q", "HEAD") != f"refs/heads/{branch}"
                or schema._git_ref_oid(str(wt), "HEAD") != base):
            _reject("CLONE_BINDING_MISMATCH", f"Existing clone does not match the slice branch and base: {wt}")
        with locked_step_repo(wt) as step_git:
            config = {"runId": run_id, "sliceId": slice_id}
            if (_git_text(step_git, "symbolic-ref", "--no-recurse", "-q", "HEAD") != STEP_REF
                    or step_tip(step_git) != base or any(
                        _git_text(step_git, "config", "--local", "--get", f"bbx.{key}") != value
                        for key, value in config.items()
                    )):
                _reject("CLONE_BINDING_MISMATCH", f"Existing step repository does not belong to the slice: {wt}")
            scope_path = wt / ".task-tmp" / "scope.json"
            if not stat.S_ISREG(scope_path.lstat().st_mode) or json.loads(scope_path.read_bytes()) != (scope or {}):
                _reject("CLONE_BINDING_MISMATCH", f"Existing clone scope differs from the requested scope: {wt}")
            _install_wrapper(wt)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise schema.SchemaError("CLONE_BINDING_MISMATCH", f"Cannot resume existing slice clone: {wt}") from exc


def create_slice_clone(
    repo: Path | str,
    *,
    run_id: str,
    slice_id: str,
    base_sha: str,
    target_ref: str,
    scope: Optional[Dict[str, Any]] = None,
) -> Path:
    """Create isolated slice clone with APFS CoW step-repo.git and hooks; returns wt_real Path."""
    repo = _primary(repo)
    _oid(base_sha)
    run_id, slice_id = map(ledger._identifier, (run_id, slice_id))
    target_ref = branch_ref(repo, target_ref)
    schema.require_direct_branch(str(repo), target_ref)
    if _git_text(repo, "cat-file", "-t", base_sha) != "commit":
        _reject("BAD_SHA", f"Slice base is not a commit: {base_sha}")
    if scope is not None:
        git_fence.validate_scope(scope)
    wt = _managed_path(repo, _repo_runs(repo) / run_id / f"wt-{slice_id}")
    if run_id == "children":
        _reject("BAD_ID", "Run ID collides with the managed children directory")
    branch = f"work/{run_id}/{slice_id}"
    branch_ref(repo, branch)
    wt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require_exact_clone_entry(wt.parent)
    if wt.exists():
        _resume_slice_clone(repo, wt, branch, base_sha, run_id, slice_id, scope)
        return wt
    with tempfile.TemporaryDirectory(prefix=".slice-init-", dir=wt.parent) as scratch:
        clone = Path(scratch)
        _git(repo, "clone", "--no-local", "--no-checkout", "--quiet", "--template=",
             *(f"--config={key}={value}" for key, value in _worker_config().items()), str(repo), str(clone))
        _check_object_store(clone / ".git")
        _ensure_commit(clone, repo, base_sha)
        _git(clone, "-c", "core.hooksPath=" + os.devnull, "checkout", "--quiet", "-B", branch, base_sha)
        (clone / ".task-tmp").mkdir(mode=0o700)
        schema._atomic_write_json(str(clone / ".task-tmp" / "scope.json"), scope if scope is not None else {})
        _init_step_repo(repo, clone, clone / STEP_DIR, base_sha, run_id, slice_id)
        _install_wrapper(clone)
        try:
            os.rename(clone, wt)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            _resume_slice_clone(repo, wt, branch, base_sha, run_id, slice_id, scope)
    return wt


def update_step_round_config(
    wt: Path | str,
    *,
    run_id: str,
    slice_id: str,
    round_id: str,
    scope: Dict[str, Any],
) -> None:
    """Write active round metadata into step-repo.git/config and atomically sync .task-tmp/scope.json."""
    wt = Path(wt)
    for value in (run_id, slice_id, round_id):
        ledger._identifier(value)
    git_fence.validate_scope(scope)
    with locked_step_repo(wt) as step_git:
        for key, value in (("runId", run_id), ("sliceId", slice_id), ("roundId", round_id)):
            _git(step_git, "config", "--local", "--replace-all", f"bbx.{key}", value)
        schema._atomic_write_json(str(wt / ".task-tmp" / "scope.json"), scope)


@contextmanager
def locked_step_repo(wt: Path | str, *, blocking: bool = True) -> Iterator[Path]:
    """Short-lived exclusive flock over <wt>/.task-tmp/step-repo.git."""
    with _locked_step_repo(Path(wt), blocking=blocking) as step_git:
        yield step_git


@contextmanager
def _locked_step_repo(wt, *, blocking=True, create=True):
    step_git = wt / STEP_DIR
    if step_git.is_symlink() or step_git.parent.is_symlink() or not step_git.is_dir():
        _reject("STEP_REPO_UNAVAILABLE", f"Missing or unsafe step repository: {step_git}")
    with ExitStack() as stack:
        try:
            stack.enter_context(ledger._file_lock(step_git / ".bbx-step.lock", blocking=blocking, create=create))
        except OSError as exc:
            raise schema.SchemaError("STEP_REPO_UNAVAILABLE", f"Cannot lock {step_git}") from exc
        _check_object_store(step_git)
        yield step_git


def step_tip(step_git: Path | str) -> str:
    step_git = Path(step_git)
    _check_object_store(step_git)
    tip = schema._git_ref_oid(str(step_git), STEP_REF, is_bare=True)
    if not schema.HEX40_RE.fullmatch(tip) or _git_text(step_git, "cat-file", "-t", tip) != "commit":
        _reject("IMPORT_REJECT", "Missing refs/heads/step commit")
    return tip


def step_unimported_commits(wt: Path | str, expected_head_sha: str) -> dict | None:
    """Describe a step head that differs from the recorded slice head."""
    try:
        expected = _oid(expected_head_sha)
        with _locked_step_repo(Path(wt), create=False) as step_git:
            tip = step_tip(step_git)
            if tip != expected:
                ahead = _git(step_git, "rev-list", "--count", f"{expected}..{tip}",
                             capture_output=True, text=True)
                return {"step_tip": tip, "expected_head_sha": expected, "ahead_count": int(ahead.stdout)}
    except (schema.SchemaError, ledger.LedgerError, OSError, subprocess.CalledProcessError, ValueError):
        return None
    return None


def check_clean_against_step_tip(wt: Path | str, step_git: Path | str) -> List[str]:
    """Verify no uncommitted tracked or untracked source changes exist relative to step_tip."""
    wt, step_git = Path(wt), Path(step_git)
    if (wt / ".git").is_symlink() or not (wt / ".git").is_dir():
        _reject("WORKER_PATH_DENY", "Worker clone must have its own Git directory")
    flags = ("--no-optional-locks", "-c", "core.fsmonitor=false")
    step = (*flags, f"--git-dir={step_git}", f"--work-tree={wt}")
    diffs = ("--name-only", "--no-ext-diff", "--ignore-submodules=none", "--no-renames", "-z")
    outputs = (
        _git_bytes(wt, *flags, "diff", "--cached", *diffs, "HEAD", "--"),
        _git_bytes(wt, *step, "diff", "--cached", *diffs, step_tip(step_git), "--"),
        _git_bytes(wt, *step, "diff", *diffs, "--"),
        _git_bytes(wt, *step, "ls-files", "--others", "-z", "--", ".", ":(top,exclude).task-tmp"),
    )
    dirty = {os.fsdecode(path) for output in outputs for path in output.split(b"\0") if path}
    for entry in _git_bytes(wt, *step, "ls-files", "-v", "-z").split(b"\0"):
        if entry.startswith(b"S ") or entry[:1].islower():
            dirty.add(os.fsdecode(entry[2:]))
    return sorted(dirty)


def import_and_audit_round(
    repo: Path | str,
    wt: Path | str,
    *,
    run_id: str,
    slice_id: str,
    round_id: str,
    base_sha: str,
    expected_head_sha: str,
    scope: Dict[str, Any],
    allow_zero_delta: bool = False,
    require_zero_delta: bool = False,
) -> Dict[str, Any]:
    """Import step commits, verify trailers on expected_head..tip, full-chain git_fence (incl. 2 MiB), and clean tree.

    An audited commit chain can be retained even when a dirty worktree prevents verification.
    """
    return _audit_round(
        repo, wt, run_id, slice_id, round_id, base_sha, expected_head_sha, scope,
        allow_zero_delta=allow_zero_delta or require_zero_delta, require_clean=True, require_zero_delta=require_zero_delta,
    )


def _audit_round(
    repo, wt, run_id, slice_id, round_id, base, expected, scope, *,
    allow_zero_delta, require_clean, require_zero_delta=False,
):
    result = dict(ok=False, commits_audited=False, pinned_oid=None, delta_commits=[], full_commits=[], touched_paths=[],
                  violations=[], dirty_paths=[], smell_warnings=[])
    try:
        repo, wt = Path(repo), Path(wt)
        _oid(base)
        _oid(expected)
        git_fence.validate_scope(scope)
        ref = imported_ref(run_id, slice_id)
        with locked_step_repo(wt) as step_git:
            tip = step_tip(step_git)
            if require_zero_delta and tip != expected:
                result["reason"] = "STEP_HEAD_CONFLICT"
                _reject("STEP_HEAD_CONFLICT", f"Expected step tip {expected}, found {tip} in {wt}")
            result["pinned_oid"] = tip
            git_fence.verify_step_ancestry(str(step_git), expected, tip)
            if require_clean:
                result["dirty_paths"] = check_clean_against_step_tip(wt, step_git)
            git_fence.fetch_step_tip(str(repo), str(step_git), tip)
            full = git_fence.verify_single_parent_chain(str(repo), base, tip, allow_empty=True)
            delta = git_fence.verify_single_parent_chain(str(repo), expected, tip, allow_empty=allow_zero_delta)
            if not git_fence._is_ancestor(str(repo), base, expected):
                _reject("ROUND_BASE_MISMATCH", f"Expected head {expected} is outside slice base {base}")
            result.update(delta_commits=delta, full_commits=full)
            if full:
                audit = git_fence.audit_commit_chain(
                    str(repo), base, tip, scope["allowed"], scope["protected"], commits=full,
                    allow_root_files=scope.get("allow_root_files", False),
                    allow_large_assets=scope.get("allow_large_assets", []),
                )
                result.update((key, audit[key]) for key in ("touched_paths", "violations", "smell_warnings"))
            git_fence.verify_round_trailers(str(repo), delta, run_id=run_id, slice_id=slice_id, round_id=round_id)
            if not result["violations"]:
                clean = not result["dirty_paths"]
                if clean or delta or (full and tip != expected):
                    _git(repo, "update-ref", "--no-deref", ref, tip)
                    result["commits_audited"] = True
                result["ok"] = clean
    except (schema.SchemaError, ledger.LedgerError) as exc:
        result["violations"].append(f"{exc.code}: {exc.message}")
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        result["violations"].append(f"IMPORT_REJECT: {exc}")
    return result


def salvage_step_commits(
    repo: Path | str,
    wt: Path | str,
    *,
    run_id: str,
    slice_id: str,
    round_id: str,
    base_sha: str,
    expected_head_sha: str,
    scope: Dict[str, Any],
) -> Dict[str, Any]:
    """Safely audit and import valid committed progress after turn interruption.

    Returns {salvaged_count, previous_head_sha, salvaged_head_sha, rejected_reason}.
    """
    audit = _audit_round(
        repo, wt, run_id, slice_id, round_id, base_sha, expected_head_sha, scope,
        allow_zero_delta=True, require_clean=False,
    )
    return {
        "salvaged_count": len(audit["delta_commits"]) if audit["ok"] else 0,
        "previous_head_sha": expected_head_sha,
        "salvaged_head_sha": audit["pinned_oid"] if audit["ok"] else expected_head_sha,
        "rejected_reason": "; ".join(audit["violations"]) if not audit["ok"] else None,
    }


def _write_checkout(repo, oid, checkout):
    """Materialize Git objects without running checkout filters or repository hooks."""
    tree = _git_bytes(repo, "ls-tree", "-r", "-z", oid)
    command = ["git", "--no-replace-objects", "-C", str(repo), "cat-file", "--batch"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as blobs:
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            mode, _, blob = meta.split()
            rel = os.fsdecode(name)
            if git_fence.normalize_rel_repo_path(rel) != rel:
                _reject("VERIFY_CHECKOUT_REJECT", f"Unsafe checkout path: {rel!r}")
            path = checkout / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == b"160000":
                path.mkdir()
                continue
            blobs.stdin.write(blob + b"\n")
            blobs.stdin.flush()
            header = blobs.stdout.readline().split()
            if header[:2] != [blob, b"blob"] or len(header) != 3:
                _reject("VERIFY_CHECKOUT_REJECT", f"Missing blob for {rel!r}")
            size = int(header[2])
            if mode == b"120000":
                target = blobs.stdout.read(size)
                path.symlink_to(os.fsdecode(target))
            else:
                with path.open("xb") as output:
                    remaining = size
                    while remaining:
                        chunk = blobs.stdout.read(min(remaining, 64 * 1024))
                        if not chunk:
                            _reject("VERIFY_CHECKOUT_REJECT", f"Short object for {rel!r}")
                        output.write(chunk)
                        remaining -= len(chunk)
                if mode == b"100755":
                    path.chmod(0o755)
            if blobs.stdout.read(1) != b"\n":
                _reject("VERIFY_CHECKOUT_REJECT", f"Invalid object for {rel!r}")
        blobs.stdin.close()
    if blobs.returncode:
        raise subprocess.CalledProcessError(blobs.returncode, command)
    git_fence.check_checkout_symlinks(checkout)


def _verify_profile(repo, writable):
    denied = git_fence.verification_denied_paths(Path.home())
    repo = repo.resolve()
    common = schema._repo_common_git(str(repo))
    if common:
        denied.add(Path(common))
    denied.add(repo)
    worktrees = schema._worktree_records(str(repo))
    denied.update(Path(path) for path, _ in worktrees)
    denied.add(_repo_runs(worktrees[0][0] if worktrees else repo))
    paths = "\n".join(f"(deny file-read* (subpath {json.dumps(str(path), ensure_ascii=False)}))" for path in sorted(denied))
    basenames = "|".join(re.escape(name) for name in sorted(git_fence.VERIFY_CREDENTIAL_BASENAMES)).replace(r"\.", "[.]")
    return (
        "(version 1)\n(allow default)\n(deny network*)\n(deny file-write*)\n"
        f'(allow file-write* (subpath {json.dumps(str(writable), ensure_ascii=False)}) (literal "/dev/null"))\n'
        f'{paths}\n(deny file-read* (regex #"/({basenames})$"))\n'
    )


def _verify_was_vacuous(exit_code, output):
    return exit_code == 0 and any(ZERO_TESTS.search(ANSI_ESCAPE.sub(b"", line)) for line in output)


def run_verified_sandbox_cmd(
    repo: Path | str,
    *,
    pinned_oid: str,
    verify_cmd: str,
    timeout_sec: int = DEFAULT_VERIFY_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """Check out pinned_oid cleanly read-only and execute verify_cmd inside macOS sandbox-exec Seatbelt.

    Denies host credential, BBX internal and network access. The checkout is read-only.
    Writes are allowed to private TMPDIR and /dev/null. Detects successful zero-test runs.
    Returns {ok, exit_code, vacuous, command, output_tail, reason}.
    """
    result = dict(ok=False, exit_code=1, vacuous=False, command=verify_cmd, output_tail="", reason="")
    sandbox = Path("/usr/bin/sandbox-exec")
    if sys.platform != "darwin" or not sandbox.is_file():
        return {**result, "reason": "SEATBELT_UNAVAILABLE"}
    if not isinstance(verify_cmd, str) or not verify_cmd.strip():
        return {**result, "reason": "EMPTY_VERIFY_COMMAND"}
    try:
        repo = Path(repo)
        _oid(pinned_oid)
        if _git_text(repo, "cat-file", "-t", pinned_oid) != "commit":
            _reject("BAD_SHA", "Pinned verification object is not a commit")
        _check_casefold_tree(repo, pinned_oid)
        with tempfile.TemporaryDirectory(prefix="bbx-verify-") as scratch:
            root = Path(scratch).resolve()
            checkout, writable = root / "checkout", root / "tmp"
            checkout.mkdir()
            writable.mkdir(mode=0o700)
            _write_checkout(repo, pinned_oid, checkout)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "LANG": os.environ.get("LANG", "en_US.UTF-8"),
                "HOME": str(writable),
                "TMPDIR": str(writable),
                "PYTHONDONTWRITEBYTECODE": "1",
                "GIT_CEILING_DIRECTORIES": str(root),
            }
            profile = _verify_profile(repo, writable)
            timed_out = False
            with (root / "verify-output").open("w+b") as output:
                with subprocess.Popen(
                    [str(sandbox), "-p", profile, "/bin/sh", "-c", verify_cmd],
                    cwd=checkout, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    start_new_session=True,
                ) as proc:
                    try:
                        rc = proc.wait(timeout=timeout_sec)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
                        rc = 124
                output.seek(0)
                vacuous = _verify_was_vacuous(rc, output)
                length = output.seek(0, os.SEEK_END)
                output.seek(max(0, length - VERIFY_TAIL_BYTES))
                tail = output.read().decode("utf-8", errors="replace")
            if timed_out:
                reason = "VERIFY_TIMEOUT"
            elif rc == 71 and "sandbox-exec:" in tail:
                reason = "SEATBELT_UNAVAILABLE"
            elif rc != 0:
                reason = "VERIFY_NONZERO_EXIT"
            else:
                reason = "VERIFY_VACUOUS" if vacuous else ""
            result.update(ok=rc == 0 and not vacuous, exit_code=rc, vacuous=vacuous, output_tail=tail, reason=reason)
    except (OSError, ValueError, subprocess.CalledProcessError, schema.SchemaError) as exc:
        result.update(reason="VERIFY_SETUP_FAILED", output_tail=str(exc))
    return result


def pin_staged_ref(repo: Path | str, run_id: str, slice_id: str, pinned_oid: str) -> str:
    """Update refs/bbx/v9/staged/<run_id>/<slice_id> to pinned_oid and delete obsolete imported ref."""
    ref = staged_ref(run_id, slice_id)
    imported = imported_ref(run_id, slice_id)
    _oid(pinned_oid)
    if _git_text(repo, "cat-file", "-t", pinned_oid) != "commit":
        _reject("BAD_SHA", "Staged verification object is not a commit")
    current = schema._git_ref_oid(str(repo), imported)
    if current and current != pinned_oid:
        _reject("STAGE_SHA_MISMATCH", "Imported ref no longer points to the verified commit")
    transaction = f"update {ref} {pinned_oid}\n"
    if current:
        transaction += f"delete {imported} {pinned_oid}\n"
    else:
        transaction += f"verify {imported} {'0' * 40}\n"
    _git(repo, "update-ref", "--no-deref", "--stdin", input=transaction.encode("ascii"))
    return ref


def remove_clone(repo: Path | str, wt: Path | str, *, expected_tip: str | None = None) -> None:
    """Remove a clean managed clone under the step lock, optionally requiring a specific tip."""
    wt = Path(wt)
    _clone_binding(repo, wt)
    if not wt.exists():
        return
    with locked_step_repo(wt) as step_git:
        _require_clone_origin(repo, wt)
        tip = step_tip(step_git)
        if expected_tip is not None and tip != expected_tip:
            _reject("STEP_HEAD_CONFLICT", f"Expected step tip {expected_tip}, found {tip} in {wt}")
        if dirty := check_clean_against_step_tip(wt, step_git):
            _reject("CLONE_DIRTY", f"Clone has uncommitted changes: {', '.join(dirty)}")

        def reachable(oid):
            return bool(schema._git_ref_oid(str(repo), f"{oid}^{{commit}}") and _git_text(
                repo, "for-each-ref", f"--contains={oid}", "--count=1", "--format=%(refname)",
            ))

        blocked = _unimported_step_refs(step_git, tip, reachable)
        if blocked:
            _reject("UNIMPORTED_STEP_REFS", f"Step refs still have unimported commits: {', '.join(blocked)}")
        _remove_clone_directory(wt)


def cleanup_clone(repo, wt, oid):
    """Remove a leftover clone while still rejecting symlink aliases."""
    if wt.exists() or wt.is_symlink():
        remove_clone(repo, wt, expected_tip=oid)


def _remove_clone_directory(wt):
    shutil.rmtree(wt)
    try:
        wt.parent.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _require_clone_origin(repo, wt):
    git_dir = wt / ".git"
    _check_object_store(git_dir)
    if _git_text(wt, "config", "--local", "--get", "remote.origin.url") != str(_primary(repo)):
        _reject("WORKER_PATH_DENY", f"Clone origin does not match this repository: {wt}")


def read_recast_notes_excerpt(wt: Path | str, limit: int = 600) -> str:
    """Read a bounded excerpt from the task notes or checkout-root notes."""
    wt = Path(wt)
    if limit <= 0 or wt.is_symlink():
        return ""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    for directory in (wt / ".task-tmp", wt):
        try:
            directory_fd = os.open(directory, flags | os.O_DIRECTORY)
            try:
                fd = os.open(RECAST_NOTES_FILE, flags | os.O_NONBLOCK, dir_fd=directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                continue
            raise
        with os.fdopen(fd, encoding="utf-8", errors="replace") as stream:
            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return stream.read(limit).strip()
    return ""


def _recast_notes(root):
    def raise_walk_error(exc):
        raise exc

    notes = {}
    excluded = {root / STEP_DIR, root / ".task-tmp" / RECAST_NOTES_BACKUP}
    for directory, directories, files in os.walk(root, onerror=raise_walk_error):
        parent = Path(directory)
        directories[:] = [name for name in directories if name != ".git" and parent / name not in excluded]
        if RECAST_NOTES_FILE in files:
            path = parent / RECAST_NOTES_FILE
            mode = path.lstat().st_mode
            data = ledger._read_metadata(path)
            if not stat.S_ISREG(mode) or data is None:
                _reject("RECAST_NOTES_DENY", f"Recast notes must be a regular file: {path}")
            notes[path.relative_to(root)] = (data, stat.S_IMODE(mode))
    return notes


def _recast_note_destinations(wt, base, notes):
    tree = {}
    for entry in _git_bytes(wt, "ls-tree", "-r", "-t", "-z", base).split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            tree[Path(os.fsdecode(name))] = meta.split()[1]
    root_note = Path(RECAST_NOTES_FILE)
    if root_note in notes and root_note not in tree:
        root_data, root_mode = notes.pop(root_note)
        task_note = Path(".task-tmp") / RECAST_NOTES_FILE
        task_data, mode = notes.get(task_note, (root_data, root_mode))
        if task_data != root_data:
            task_data += b"\n\n" + root_data
        notes[task_note] = (task_data, mode)
    for rel in notes:
        if tree.get(rel) == b"tree" or any(tree.get(parent, b"tree") != b"tree" for parent in rel.parents):
            _reject("RECAST_NOTES_DENY", f"Baseline cannot restore notes at {rel}")
    return notes


def _write_recast_note(root, rel, data, mode):
    dest = root / rel
    if dest.parent.resolve() != dest.parent:
        _reject("RECAST_NOTES_DENY", f"Cannot restore notes through a symlink: {rel}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, dest)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _backup_recast_notes(wt, base, backup):
    saved = _recast_notes(private_dir(backup))
    current = _recast_notes(wt)
    # A partial reset can replace a note with its baseline contents.
    destinations = _recast_note_destinations(wt, base, current | saved)
    for rel, (data, mode) in current.items():
        if rel not in saved:
            _write_recast_note(backup, rel, data, mode)
    return destinations


def _pending_recast_archive(repo, path, base, tip, ref_prefix):
    pending = ledger._read_json_record(path)
    if not pending or pending.get("base_sha") != base:
        return None
    archived = pending.get("archived")
    if tip != base and tip != archived:
        return None
    _oid(archived)
    archive_ref = pending.get("archive_ref")
    if archived != base and (
        not isinstance(archive_ref, str) or not archive_ref.startswith(ref_prefix)
        or not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", archive_ref.removeprefix(ref_prefix))
        or schema._git_ref_oid(str(repo), archive_ref) != archived
    ):
        _reject("RECAST_ARCHIVE_DENY", f"Pending recast archive does not match its ref: {path}")
    return archived


def recast_slice_clone(repo: Path | str, wt: Path | str, *, slice_id: str, base_sha: str) -> str:
    """Archive old step tip, reset clone cleanly to base_sha while preserving recast-notes.md & scope.json."""
    wt = Path(wt)
    run_id, bound_slice = _clone_binding(repo, wt)
    if slice_id != bound_slice:
        _reject("WORKER_PATH_DENY", "Slice ID does not match clone")
    _require_clone_origin(repo, wt)
    _oid(base_sha)
    _ensure_commit(wt, repo, base_sha)
    task_tmp = wt / ".task-tmp"
    scope_path = task_tmp / "scope.json"
    notes_backup = task_tmp / RECAST_NOTES_BACKUP
    pending_path = task_tmp / RECAST_PENDING_FILE
    ref_prefix = f"{RECAST_REF_PREFIX}/{run_id}/{slice_id}/"
    with locked_step_repo(wt) as step_git:
        if not stat.S_ISREG(scope_path.lstat().st_mode):
            _reject("RECAST_SCOPE_DENY", "Scope must be a regular file")
        scope = json.loads(scope_path.read_bytes())
        if scope:
            git_fence.validate_scope(scope)
        tip = step_tip(step_git)
        archived = _pending_recast_archive(repo, pending_path, base_sha, tip, ref_prefix)
        if archived is not None and tip == base_sha and not os.path.lexists(notes_backup):
            return archived
        notes = _backup_recast_notes(wt, base_sha, notes_backup)
        if archived is None:
            archived, archive_ref = tip, None
            if tip != base_sha:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                archive_ref = ref_prefix + stamp
                git_fence.fetch_step_tip(str(repo), str(step_git), tip, archive_ref)
            schema._atomic_write_json(str(pending_path), {
                "base_sha": base_sha, "archived": archived, "archive_ref": archive_ref,
            })
        with tempfile.TemporaryDirectory(prefix="recast-", dir=task_tmp) as scratch:
            new_step = Path(scratch) / step_git.name
            _init_step_repo(_primary(repo), wt, new_step, base_sha, run_id, slice_id)
            _git(wt, "-c", "core.hooksPath=" + os.devnull, "reset", "--hard", "--quiet", base_sha)
            _git(wt, "clean", "-ffdx", "--quiet", "-e", "/.task-tmp/")
            for path in task_tmp.iterdir():
                if path not in (step_git, scope_path, notes_backup, pending_path, Path(scratch)):
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            _install_wrapper(wt)
            for rel, (data, mode) in notes.items():
                _write_recast_note(wt, rel, data, mode)
            old_step = Path(scratch) / "old-step.git"
            step_git.rename(old_step)
            try:
                new_step.rename(step_git)
            except OSError:
                old_step.rename(step_git)
                raise
            notes_backup.rename(Path(scratch) / notes_backup.name)
    return archived


def clear_pending_recast(wt: Path | str) -> None:
    """Remove durable pending-recast metadata once slice_recast is persisted to the ledger."""
    path = Path(wt) / ".task-tmp" / RECAST_PENDING_FILE
    if not path.is_symlink():
        path.unlink(missing_ok=True)


def prepare_and_replay_batch(
    repo: Path | str,
    *,
    run_id: str,
    target_ref: str,
    base_sha: str,
    slices: List[Dict[str, Any]],
    expected_instance_id: str | None = None,
) -> Dict[str, Any]:
    """Check cross-slice path/case-fold/dir-file conflicts and replay commits onto target_ref.

    Each slice item provides {slice_id, staged_oid, commits, touched_paths}.
    Returns {current_tip, landed_oid, commit_map: [{slice_id, source_oid, landed_oid}], slice_heads: {slice_id: oid}}.
    """
    if not slices:
        _reject("EMPTY_BATCH", "At least one staged slice is required to land a batch")
    ledger._identifier(run_id)
    _oid(base_sha)
    if branch_ref(repo, target_ref) != target_ref:
        _reject("BAD_BRANCH", "Batch target must be a full branch ref")
    with ledger.run_lock(repo, run_id), schema.acquire_shared_locks(str(repo)):
        schema.require_direct_branch(str(repo), target_ref)
        if expected_instance_id is not None:
            ledger.verify_branch_instance(repo, target_ref, expected_instance_id)
        current = _oid(schema._git_ref_oid(str(repo), target_ref))
    if not git_fence._is_ancestor(str(repo), base_sha, current):
        _reject("BATCH_CONFLICT", f"Batch base {base_sha} is not an ancestor of {target_ref}")

    used = {}
    _check_path_group(used, (path for _, _, path in git_fence._diff_trees_all_entries(str(repo), base_sha, current)))
    members = {}
    for item in slices:
        slice_id = ledger._identifier(item["slice_id"])
        pinned = _oid(item["staged_oid"])
        if slice_id in members or schema._git_ref_oid(str(repo), staged_ref(run_id, slice_id)) != pinned:
            _reject("STAGE_SHA_MISMATCH", f"Missing, changed or repeated staged slice {slice_id}")
        chain = git_fence.verify_single_parent_chain(str(repo), base_sha, pinned)
        if chain != item["commits"]:
            _reject("STAGED_CHAIN_MISMATCH", f"Staged history differs for slice {slice_id}")
        paths = set(item["touched_paths"])
        for parent, commit in zip([base_sha, *chain], chain):
            paths.update(path for _, _, path in git_fence._diff_trees_all_entries(str(repo), parent, commit))
        _check_path_group(used, paths)
        members[slice_id] = chain

    tip = current
    commit_map = []
    heads = {}
    for slice_id, chain in members.items():
        source_parent = base_sha
        for commit in chain:
            tip = commit if tip == source_parent else _replay_commit(repo, tip, source_parent, commit)
            _check_casefold_tree(repo, tip)
            commit_map.append({"slice_id": slice_id, "source_oid": commit, "landed_oid": tip})
            source_parent = commit
        heads[slice_id] = tip
    return {"current_tip": current, "landed_oid": tip, "commit_map": commit_map, "slice_heads": heads}


def _fold_path(path):
    return unicodedata.normalize("NFD", path).casefold()


def _check_path_group(used, paths):
    files = {_fold_path(path): path for path in sorted(paths)}
    directories = {
        _fold_path(str(parent)): str(parent) for path in files.values()
        for parent in Path(path).parents if parent != Path(".")
    }
    for path, spelling in files.items():
        if path in used:
            _reject("BATCH_CONFLICT", f"Overlapping file or directory {used[path]!r} and {spelling!r}")
    for path, spelling in directories.items():
        if path in used and (used[path][0] != "dir" or used[path][1] != spelling):
            _reject("BATCH_CONFLICT", f"Conflicting directory spelling or file {used[path][1]!r} and {spelling!r}")
    used.update((path, ("dir", name)) for path, name in directories.items())
    used.update((path, ("file", name)) for path, name in files.items())


def _check_casefold_tree(repo, tip):
    raw = _git_bytes(repo, "ls-tree", "-r", "-t", "--name-only", "-z", tip)
    seen = {}
    for name in raw.split(b"\0"):
        if not name:
            continue
        path = os.fsdecode(name)
        key = _fold_path(path)
        if key in seen:
            _reject("BATCH_CONFLICT", f"Case-folded path collision: {seen[key]!r}, {path!r}")
        seen[key] = path


def _replay_commit(repo, tip, parent, commit):
    merged = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), "merge-tree", "--write-tree",
         f"--merge-base={parent}", "--name-only", "--no-messages", "-z", tip, commit],
        env={**os.environ, "GIT_GRAFT_FILE": ""}, capture_output=True,
    )
    tree, _, conflicts = merged.stdout.partition(b"\0")
    if merged.returncode == 1:
        names = ", ".join(os.fsdecode(path) for path in conflicts.split(b"\0") if path)
        _reject("BATCH_CONFLICT", f"Could not replay {commit}: {names or 'tree conflict'}")
    merged.check_returncode()
    headers, _, message = _git_bytes(repo, "cat-file", "commit", commit).partition(b"\n\n")
    fields = dict(line.split(b" ", 1) for line in headers.split(b"\n") if not line.startswith(b" "))
    author, ident = fields[b"author"].rsplit(b" <", 1)
    email, date = ident.rsplit(b"> ", 1)
    encoding = os.fsdecode(fields.get(b"encoding", b"UTF-8"))
    git_ident = {
        "GIT_AUTHOR_NAME": os.fsdecode(author),
        "GIT_AUTHOR_EMAIL": os.fsdecode(email),
        "GIT_AUTHOR_DATE": os.fsdecode(date),
        "GIT_COMMITTER_NAME": _worker_config()["user.name"],
        "GIT_COMMITTER_EMAIL": _worker_config()["user.email"],
        "GIT_COMMITTER_DATE": os.fsdecode(fields[b"committer"].rsplit(b"> ", 1)[1]),
    }
    oid = _git(
        repo, "-c", f"i18n.commitEncoding={encoding}", "commit-tree", "--no-gpg-sign",
        _oid(os.fsdecode(tree).strip()), "-p", tip, input=message,
        stdout=subprocess.PIPE, env={**os.environ, **git_ident},
    ).stdout
    return _oid(os.fsdecode(oid).strip())


def advance_target_branch(
    repo: Path, target_ref: str, expected_old: str, new_tip: str, *, expected_instance_id: str | None = None,
) -> None:
    """CAS-advance a child and its checkout. Landing callers hold run_lock before entering."""
    if branch_ref(repo, target_ref) != target_ref:
        _reject("BAD_BRANCH", "Target must be a full branch ref")
    with schema.acquire_shared_locks(str(repo)):
        if expected_instance_id is not None:
            ledger.verify_branch_instance(repo, target_ref, expected_instance_id)
        schema.advance_branch(str(repo), target_ref, _oid(locals()["expected_" "old"]), _oid(new_tip))


def _clean_child_checkout(repo, ref, path):
    child = _managed_child(repo, ref, path)
    if child and _git_bytes(child, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"):
        _reject("DIRTY_CHILD_WORKTREE", f"Cannot clean up edited child checkout: {child}")
    return child


def _delete_child_branch(repo, ref, child, tip, instance_id):
    if child:
        _git(repo, "worktree", "remove", "--", str(child))
    if tip:
        _git(repo, "update-ref", "--no-deref", "-d", ref, tip)
        if instance_id is not None:
            ledger.remove_branch_instance(repo, ref, expected_instance_id=instance_id)


def merge_child_to_main(
    repo: Path | str, branch: str, verified_sha: str, *, cleanup: bool = False,
    expected_main_before: str | None = None, expected_instance_id: str | None = None,
) -> Dict[str, Any]:
    """Pure fast-forward merge of verified_sha on feat/* into main; returns {main_before, main_after, target_ref}."""
    repo = _primary(repo)
    verified = _oid(verified_sha)
    ref = branch_ref(repo, branch)
    path = _child_path(repo, ref)
    with schema.acquire_shared_locks(str(repo)):
        schema.require_direct_branch(str(repo), ref)
        instance_id = ledger.verify_branch_instance(repo, ref, expected_instance_id)
        current = _oid(schema._git_ref_oid(str(repo), schema.MAIN_REF))
        child_tip = schema._git_ref_oid(str(repo), ref)
        already_merged = git_fence._is_ancestor(str(repo), verified, current)
        if not already_merged and expected_main_before is not None and current != expected_main_before:
            _reject("MAIN_MOVED", f"main is at {current}, expected {expected_main_before}")
        if child_tip != verified and (child_tip or not already_merged):
            _reject("CHILD_SHA_MISMATCH", f"{ref} no longer points to {verified}")
        child = _clean_child_checkout(repo, ref, path) if cleanup else None
        if not already_merged:
            schema.advance_branch(str(repo), schema.MAIN_REF, current, verified)
        if cleanup:
            _delete_child_branch(repo, ref, child, child_tip, instance_id)
    return {"main_before": current, "main_after": current if already_merged else verified, "target_ref": ref}


@cache
def _review_clone_function():
    if sys.platform != "darwin":
        return None
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    clone = getattr(system, "fclonefileat", None)
    if clone is not None:
        clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
        clone.restype = ctypes.c_int
    return clone


def _entry_stat(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _check_review_entry(expected, actual, path):
    if actual is None or not os.path.samestat(expected, actual) or stat.S_IFMT(expected.st_mode) != stat.S_IFMT(actual.st_mode):
        raise ValueError(f"Source entry changed while building review sandbox: {path}")


def _copy_review_file(source, dest, name, expected, path):
    if not stat.S_ISREG(expected.st_mode):
        raise ValueError(f"Expected a regular file while building review sandbox: {path}")
    fd = os.open(name, git_fence.REGULAR_NOFOLLOW, dir_fd=source)
    try:
        info = os.fstat(fd)
        _check_review_entry(expected, info, path)
        clone = _review_clone_function()
        cloned = clone is not None and clone(fd, dest, os.fsencode(name), 0) == 0
        if not cloned:
            if clone is not None:
                error = ctypes.get_errno()
                if error not in (errno.EXDEV, errno.ENOTSUP, errno.ENOSYS):
                    raise OSError(error, os.strerror(error), path)
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dest)
            with os.fdopen(fd, "rb", closefd=False) as stream, os.fdopen(out, "wb") as output:
                shutil.copyfileobj(stream, output)
                output.flush()
                os.fchmod(out, stat.S_IMODE(info.st_mode))
                os.utime(out, ns=(info.st_atime_ns, info.st_mtime_ns))
        _check_review_entry(info, _entry_stat(source, name), path)
    finally:
        os.close(fd)


def _remove_review_directory(parent, name):
    fd = os.open(name, git_fence.DIRECTORY_NOFOLLOW, dir_fd=parent)
    try:
        os.fchmod(fd, stat.S_IMODE(os.fstat(fd).st_mode) | stat.S_IRWXU)
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    _remove_review_directory(fd, entry.name)
                else:
                    os.unlink(entry.name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)


def _remove_review_sandbox(root):
    with git_fence.open_git_admin_directory(root.parent) as parent:
        _remove_review_directory(parent, root.name)


class _ReviewTreeCopy:
    def __init__(self, source, dest, ignored_roots=(), *, git_objects=False):
        self.source = source
        self.dest = dest
        self.ignored_roots = ignored_roots
        self.git_objects = git_objects
        self.links = []
        self.source_escapes = []
        self.skipped = []
        self.directories = []

    def copy(self, source, dest, parent=Path(), *, prunable=False):
        with os.scandir(source) as entries:
            for entry in entries:
                name = entry.name
                if name.casefold() in git_fence.REVIEW_METADATA_NAMES or (
                    self.git_objects and name in git_fence.GIT_ALTERNATE_FILES
                ):
                    continue
                path = parent / name
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if not self._copy_directory(source, dest, name, path, info, prunable):
                        return False
                elif stat.S_ISLNK(info.st_mode):
                    if not self.git_objects and not self._copy_symlink(source, dest, name, path, info, prunable):
                        return False
                else:
                    _copy_review_file(source, dest, name, info, path)
        return True

    def _copy_directory(self, source, dest, name, path, info, prunable):
        prune_root = path in self.ignored_roots and not prunable
        links_before, escapes_before, dirs_before = len(self.links), len(self.source_escapes), len(self.directories)
        os.mkdir(name, 0o700, dir_fd=dest)
        with git_fence.open_checkout_directory(source, (name,)) as src:
            _check_review_entry(info, os.fstat(src), path)
            with git_fence.open_checkout_directory(dest, (name,)) as dst:
                copied = self.copy(src, dst, path, prunable=prunable or prune_root)
            _check_review_entry(info, _entry_stat(source, name), path)
        if copied:
            self.directories.append((path, info))
        elif prune_root:
            _remove_review_directory(dest, name)
            del self.links[links_before:]
            del self.source_escapes[escapes_before:]
            del self.directories[dirs_before:]
            self.skipped.append(path)
        return copied or prune_root

    def _copy_symlink(self, source, dest, name, path, info, prunable):
        target = os.readlink(name, dir_fd=source)
        escapes = git_fence.checkout_symlink_escapes(self.source, (path,))
        _check_review_entry(info, _entry_stat(source, name), path)
        if escapes:
            if prunable:
                return False
            self.source_escapes.append(path)
        os.symlink(target, name, dir_fd=dest)
        self.links.append(path)
        return True

    def restore_directory_modes(self):
        for path, info in self.directories:
            with git_fence.open_checkout_directory(self.dest, path.parts) as fd:
                os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.fchmod(fd, stat.S_IMODE(info.st_mode))


def _review_git_env(**extra):
    # Ignore caller-supplied Git plumbing and configuration overrides.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1", **extra)
    return env


def _review_git_run(repo, git_dir, *args, common=None, check=True, **kwargs):
    env = _review_git_env(**({"GIT_COMMON_DIR": str(common)} if common is not None else {}))
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", repo, f"--git-dir={git_dir}", f"--work-tree={repo}", *args],
        env={**env, "GIT_GRAFT_FILE": ""}, check=check, **kwargs,
    )


def _copy_review_index(admin_fd, common_fd, dest_fd):
    if (info := _entry_stat(admin_fd, "index")) is not None:
        _copy_review_file(admin_fd, dest_fd, "index", info, "index")
        with os.scandir(admin_fd) as entries:
            for entry in entries:
                if re.fullmatch(r"sharedindex\.[0-9a-f]{40}(?:[0-9a-f]{24})?", entry.name):
                    _copy_review_file(admin_fd, dest_fd, entry.name, entry.stat(follow_symlinks=False), entry.name)

    info = _entry_stat(common_fd, "info")
    if info is not None and stat.S_ISDIR(info.st_mode):
        with git_fence.open_checkout_directory(common_fd, ("info",)) as src:
            _check_review_entry(info, os.fstat(src), "info")
            exclude = _entry_stat(src, "exclude")
            if exclude is not None and stat.S_ISREG(exclude.st_mode):
                with git_fence.open_checkout_directory(dest_fd, ("info",)) as dst:
                    _copy_review_file(src, dst, "exclude", exclude, "info/exclude")


def _review_index_entries(repo, git_dir):
    raw = _review_git_run(repo, git_dir, "ls-files", "--stage", "--sparse", "-z", stdout=subprocess.PIPE).stdout
    for entry in raw.split(b"\0"):
        if entry:
            header, path = entry.split(b"\t", 1)
            mode, oid, _ = header.split()
            yield mode, oid, Path(os.fsdecode(path))


def _copy_review_git(repo, work, *, index_only=False, git_dir=None):
    if (paths := git_fence.review_git_admin_paths(repo)) is None:
        return None
    admin, common = paths
    git_dir = git_dir if index_only else work / ".git"

    def source(*args, **kwargs):
        return _review_git_run(repo, admin, *args, common=common, **kwargs)

    def read(*args):
        return source(*args, stdout=subprocess.PIPE).stdout.removesuffix(b"\n")

    def run(*args, **kwargs):
        return _review_git_run(work, git_dir, *args, **kwargs)

    with (git_fence.open_git_admin_directory(admin) as admin_fd,
          git_fence.open_git_admin_directory(common) as common_fd):
        for parent, name in ((admin_fd, "HEAD"), (common_fd, "config"), (common_fd, "shallow")):
            info = _entry_stat(parent, name)
            if (info is None and name != "shallow") or (info is not None and not stat.S_ISREG(info.st_mode)):
                raise ValueError(f"Unsafe Git administration file: {name}")
        with git_fence.open_checkout_directory(common_fd, ("objects",)) as objects:
            obj_format = read("rev-parse", "--show-object-format").decode("ascii")
            run("init", "--quiet", "--template=", f"--object-format={obj_format}")
            # An empty template still creates an objects directory. Keep an explicit info directory for excludes.
            (git_dir / "info").mkdir(exist_ok=True)
            with git_fence.open_git_admin_directory(git_dir) as dst:
                _copy_review_index(admin_fd, common_fd, dst)
                if index_only:
                    return git_dir
                if (shallow := _entry_stat(common_fd, "shallow")) is not None:
                    _copy_review_file(common_fd, dst, "shallow", shallow, "shallow")
                # Copy objects with the same no-follow file and directory operations as the worktree.
                _remove_review_directory(dst, "objects")
                os.mkdir("objects", 0o700, dir_fd=dst)
                with git_fence.open_checkout_directory(dst, ("objects",)) as target:
                    copy = _ReviewTreeCopy(objects, target, git_objects=True)
                    copy.copy(objects, target)
                alternates = _review_has_alternates(objects)

    refs = read("for-each-ref", "--format=update %(refname) %(objectname)",
                "refs/heads/", "refs/tags/", "refs/remotes/").splitlines()
    head = source("symbolic-ref", "-q", "HEAD", check=False, capture_output=True)
    if head.returncode == 1:
        refs.append(b"update HEAD " + read("rev-parse", "--verify", "HEAD"))
    else:
        head.check_returncode()
    if alternates:
        # Materialize reachable and staged objects without retaining the source alternate path.
        oids = {ref.rsplit(b" ", 1)[-1] for ref in refs}
        oids.update(oid for mode, oid, _ in _review_index_entries(work, git_dir) if mode != b"160000")
        with tempfile.TemporaryFile(dir=work.parent) as pack:
            source("pack-objects", "--stdout", "--revs", input=b"".join(oid + b"\n" for oid in sorted(oids)), stdout=pack)
            pack.seek(0)
            run("index-pack", "--stdin", stdin=pack, stdout=subprocess.DEVNULL)
    if refs:
        run("update-ref", "--no-deref", "--stdin", input=b"\n".join(refs) + b"\n")
    if not head.returncode:
        run("symbolic-ref", "HEAD", os.fsdecode(head.stdout.removesuffix(b"\n")))
    if run("rev-parse", "--shared-index-path", stdout=subprocess.PIPE).stdout.rstrip(b"\n"):
        run("update-index", "--no-split-index")
    return git_dir


def _review_has_alternates(objects):
    if _entry_stat(objects, "info") is None:
        return False
    with git_fence.open_checkout_directory(objects, ("info",)) as info:
        alternates = [_entry_stat(info, name) for name in git_fence.GIT_ALTERNATE_FILES]
    if any(entry is not None and not stat.S_ISREG(entry.st_mode) for entry in alternates):
        raise ValueError("Unsafe Git object alternates file")
    return any(entry is not None for entry in alternates)


class _ReviewIgnore:
    def __init__(self, repo, source, scratch, git_dir):
        self.repo = repo
        self.source = source
        self.scratch = scratch
        self.worktrees = {Path(): git_dir}
        self.tracked = set()
        self.ignored_roots = set()
        if git_dir is not None:
            self._scan(Path(), git_dir)

    def _scan(self, prefix, git_dir):
        repo = self.repo / prefix
        index = list(_review_index_entries(repo, git_dir))
        tracked = {path for _, _, path in index}
        self.tracked.update(prefix / path for path in tracked)
        tracked_dirs = tracked | {parent for path in tracked for parent in path.parents}
        sparse_dirs = {path for mode, _, path in index if mode == b"040000"}
        raw = _review_git_run(repo, git_dir, "ls-files", "--others", "--ignored", "--exclude-standard",
                              "--directory", "-z", stdout=subprocess.PIPE).stdout
        for name in raw.split(b"\0"):
            if name.endswith(b"/"):
                path = Path(os.fsdecode(name))
                if path not in tracked_dirs and sparse_dirs.isdisjoint(path.parents):
                    self.ignored_roots.add(prefix / path)

        for path in sorted({prefix / path for mode, _, path in index if mode == b"160000"}):
            self.worktrees[path] = None
            try:
                with git_fence.open_checkout_directory(self.source, path.parts) as fd:
                    initialized = _entry_stat(fd, ".git") is not None
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                continue
            if initialized:
                metadata = Path(tempfile.mkdtemp(dir=self.scratch))
                module = self.repo / path
                if (module_git := _copy_review_git(module, module, index_only=True, git_dir=metadata)) is not None:
                    self.worktrees[path] = module_git
                    self._scan(path, module_git)

    def ignored(self, work, paths):
        groups = {}
        for path in paths - self.tracked:
            owner = next((parent for parent in path.parents if parent in self.worktrees), None)
            if owner is not None and self.worktrees[owner] is not None:
                groups.setdefault(owner, set()).add(path.relative_to(owner))

        ignored = set()
        for owner, local in groups.items():
            payload = b"".join(os.fsencode(path) + b"\0" for path in sorted(local))
            result = _review_git_run(work / owner, self.worktrees[owner], "check-ignore", "-z", "--stdin",
                                     check=False, input=payload, capture_output=True)
            if result.returncode == 1:
                continue
            if result.returncode:
                detail = compact_line(os.fsdecode(result.stderr))
                raise ValueError(f"git check-ignore failed for {owner} ({result.returncode}): {detail}")
            matches = {Path(os.fsdecode(path)) for path in result.stdout.split(b"\0") if path}
            if not matches or not matches.issubset(local):
                raise ValueError(f"Unexpected git check-ignore output for {owner}")
            ignored.update(owner / match for match in matches)
        return ignored


def _build_review_checkout(repo, work):
    work.mkdir(mode=0o700)
    git_dir = _copy_review_git(repo, work)
    scratch = work.parent / "submodule-git"
    scratch.mkdir(mode=0o700)
    with (git_fence.open_git_admin_directory(repo) as source,
          git_fence.open_git_admin_directory(work) as dest):
        ignore = _ReviewIgnore(repo, source, scratch, git_dir)
        copy = _ReviewTreeCopy(source, dest, ignore.ignored_roots)
        copy.copy(source, dest)
        # Keep the source decisions since pruning can leave an escaping alias dangling in the copy.
        escapes = git_fence.checkout_symlink_escapes(dest, copy.links) | set(copy.source_escapes)
        ignored = ignore.ignored(work, escapes)
        if rejected := escapes - ignored:
            raise ValueError(f"Checkout symlink leaves the tree: {min(rejected)}")
        for path in sorted(ignored):
            with git_fence.open_checkout_directory(dest, path.parent.parts) as parent:
                os.unlink(path.name, dir_fd=parent)
        copy.restore_directory_modes()
    _remove_review_sandbox(scratch)
    skipped = sorted(ignored | set(copy.skipped))
    if skipped:
        paths = compact_line(", ".join(str(path) for path in skipped[:5]))
        logging.getLogger(__name__).warning("Review sandbox skipped %d ignored paths (%s)", len(skipped), paths)


@contextmanager
def review_cow_sandbox(repo_dir, *, config_dir, session_id=None):
    """Rebuild and remove a private review checkout, preserving its cwd across resumed turns."""
    repo = Path(repo_dir).resolve(strict=True)
    config = Path(config_dir)
    temporary = Path(tempfile.gettempdir()).resolve()
    root = temporary / f"{REVIEW_SANDBOX_PREFIX}{uuid4()}"
    if isinstance(session_id, str) and schema.UUID_RE.fullmatch(session_id):
        state = read_json(config / "pool-sessions" / f"{session_id.lower()}.json", {})
        if isinstance(state, dict) and isinstance(state.get("cwd"), str):
            work = Path(state["cwd"])
            if review_sandbox_cwd(work):
                root = work.parent
    if root.is_relative_to(repo):
        raise ValueError("The review sandbox must be outside the source checkout")

    locks = private_dir(config / "review-locks")
    with lock_file(locks / f"{root.name}.lock") as lock:
        binding = lock.read()
        if binding and binding != os.fsencode(repo):
            raise ValueError("Codex review session belongs to a different checkout")
        if root.is_symlink():
            raise ValueError("Invalid review sandbox path")
        if root.exists():
            info = root.stat()
            if not binding or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Invalid review sandbox directory")
            _remove_review_sandbox(root)
        if not binding:
            lock.write(os.fsencode(repo))
            lock.flush()
        root.mkdir(mode=0o700)
        try:
            work = root / "work"
            _build_review_checkout(repo, work)
            yield work
        except BaseException:
            try:
                _remove_review_sandbox(root)
            except Exception as cleanup:
                logging.getLogger(__name__).warning("Review sandbox cleanup failed: %s", compact_line(str(cleanup)))
            raise
        else:
            _remove_review_sandbox(root)


def review_tracked_snapshot(repo: Path | str) -> Tuple[str, str]:
    """Return HEAD (if present) and NUL-delimited status, plus JSON lines of per-path patch digests."""
    root = _git_text(repo, "rev-parse", "--show-toplevel")
    head = schema._git_ref_oid(root, "HEAD")
    flags = ("--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false")
    status = _git_bytes(root, *flags, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal")
    options = ("--no-ext-diff", "--no-textconv", "--binary", "--full-index", "--no-renames")
    cached = ("--cached", head) if head else ("--cached",)
    digests = []
    for entry in status.split(b"\0"):
        if not entry or entry.startswith(b"?? "):
            continue
        path = os.fsdecode(entry[3:])
        staged = _git_bytes(root, *flags, "diff", *options, *cached, "--", path)
        unstaged = _git_bytes(root, *flags, "diff", *options, "--", path)
        digests.append(json.dumps({"path": path, "staged": hashlib.sha256(staged).hexdigest(),
                                   "unstaged": hashlib.sha256(unstaged).hexdigest()}))
    return f"HEAD={head}\n{os.fsdecode(status)}", "\n".join(digests)


def _landed_source(run, slice_id, oid):
    landed = run["landed"]
    if landed:
        for entry in landed.get("commit_map", []):
            if entry.get("slice_id") == slice_id and entry.get("source_oid") == oid:
                return entry.get("landed_oid")
    return None


def _clean_reclaimable_clone(repo, wt, step_git, state, reachable):
    _require_clone_origin(repo, wt)
    pinned = step_tip(step_git)
    if pinned != state["head_sha"] or check_clean_against_step_tip(wt, step_git):
        return False
    if _unimported_step_refs(step_git, pinned, reachable):
        return False
    clone_head = schema._git_ref_oid(str(wt), "HEAD")
    return clone_head == pinned or reachable(clone_head)


def _unimported_step_refs(step_git, pinned, reachable):
    def preserved(oid):
        return git_fence._is_ancestor(str(step_git), oid, pinned) or reachable(oid)

    blocked = []
    has_stash = False
    for row in _git_text(step_git, "for-each-ref", "--format=%(refname) %(objectname) %(symref)").splitlines():
        ref, oid, symref = row.split(" ", 2)
        has_stash = has_stash or ref == "refs/stash"
        if ref != STEP_REF and (symref or not preserved(oid)):
            blocked.append(ref)
    if has_stash and "refs/stash" not in blocked and any(
        not preserved(oid) for oid in _git_text(step_git, "reflog", "show", "--format=%H", "refs/stash", "--").splitlines()
    ):
        blocked.append("refs/stash")
    return blocked


def gc_repo(repo: Path | str, *, apply: bool = False) -> Dict[str, Any]:
    """Inventory (and optionally prune with --apply) idle, clean, safely reachable V9 clones and refs."""
    inventory = {"clones": [], "refs": [], "removed_clones": [], "removed_refs": []}
    heads = {
        oid for oid, _, symref in (row.partition(" ") for row in _git_text(
            repo, "for-each-ref", "--format=%(objectname) %(symref)", "refs/heads/",
        ).splitlines()) if not symref
    }

    def reachable(oid):
        return isinstance(oid, str) and schema.HEX40_RE.fullmatch(oid) and any(
            git_fence._is_ancestor(str(repo), oid, tip) for tip in heads
        )

    refs = {}
    for row in _git_text(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                         STAGED_REF_PREFIX, IMPORTED_REF_PREFIX, RECAST_REF_PREFIX).splitlines():
        ref, oid, symref = row.split(" ", 2)
        entry = {"ref": ref, "oid": oid, "reclaimable": False}
        inventory["refs"].append(entry)
        if not symref:
            refs[ref] = entry
    for run_id in ledger.list_run_ids(repo):
        try:
            with ledger._open_log(ledger.run_log_path(repo, run_id)) as stream:
                run = ledger.project_run(ledger._read_lines(stream)[0])
        except (OSError, ledger.LedgerError):
            continue
        if not run:
            continue
        for slice_id, state in run["slices"].items():
            wt = Path(state["wt_real"])
            clone = {"wt_real": str(wt), "reclaimable": False}
            if wt.is_dir():
                inventory["clones"].append(clone)
            if not (run["landed"] or run["abandoned"]) or run["pending_landing"] or state["active_round_id"]:
                continue

            def preserved(oid):
                return reachable(oid) or reachable(_landed_source(run, slice_id, oid))

            lock_path = ledger._slice_lock_path(repo, run_id, slice_id, create_config=False)
            lock = ledger.slice_lock(repo, run_id, slice_id) if apply else (
                ledger._file_lock(lock_path, blocking=False, create=False) if lock_path.exists() else nullcontext()
            )
            try:
                with lock:
                    if apply and ledger.load_run_state(repo, run_id) != run:
                        continue
                    if wt.is_dir():
                        if _clone_binding(repo, wt) != (run_id, slice_id):
                            continue
                        step_lock = _locked_step_repo(wt, blocking=False, create=apply)
                        if not apply and not (wt / STEP_DIR / ".bbx-step.lock").exists():
                            # Inventory is read-only even before the first step operation.
                            step_lock = nullcontext(wt / STEP_DIR)
                        with step_lock as step_git:
                            clone["reclaimable"] = preserved(step_tip(step_git)) and _clean_reclaimable_clone(
                                repo, wt, step_git, state, reachable,
                            )
                            if apply and clone["reclaimable"]:
                                _remove_clone_directory(wt)
                                inventory["removed_clones"].append(str(wt))
                    archive_prefix = f"{RECAST_REF_PREFIX}/{run_id}/{slice_id}/"
                    for ref in (staged_ref(run_id, slice_id), imported_ref(run_id, slice_id),
                                *(name for name in refs if name.startswith(archive_prefix))):
                        entry = refs.get(ref)
                        if entry and preserved(entry["oid"]):
                            entry["reclaimable"] = True
                            if apply:
                                _git(repo, "update-ref", "--no-deref", "-d", ref, entry["oid"])
                                inventory["removed_refs"].append(ref)
            except (OSError, subprocess.CalledProcessError, schema.SchemaError, ledger.LedgerError):
                continue
    return inventory
