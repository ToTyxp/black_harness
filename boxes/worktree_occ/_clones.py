"""Independent Git CoW copies for diagnostics and review."""

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from contracts.primitives import atomic_io
from contracts.primitives.runtime_env import resolve_cache_dir, resolve_config_dir, sandbox_prefix
from contracts.ports.worktree_contract import CowHandle
from vocab import DELEGATION_WORKTREES_DIR, BbxError, CHILD_WORKTREES_DIR

from . import _git as g


_config = ContextVar("cow_config", default=None)


@contextmanager
def configured_sandbox(manager, config_dir):
    """Bind the pool identity during checkout creation, including nested reviews."""
    with ExitStack() as stack:
        token = _config.set(config_dir)
        try:
            handle = stack.enter_context(manager)
        finally:
            _config.reset(token)
        yield handle


def _plain_objects(objects):
    if not objects.is_dir() or objects.is_symlink():
        return False
    for parent, dirs, files in os.walk(objects):
        for name in dirs:
            if (Path(parent) / name).is_symlink():
                return False
        for name in files:
            path = Path(parent) / name
            entry = path.lstat()
            if not stat.S_ISREG(entry.st_mode) or name in ("alternates", "http-alternates"):
                return False
    return True


def _clone_objects(repo, base, destination):
    common = Path(g.line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    objects = common / "objects"
    if sys.platform == "darwin" and _plain_objects(objects):
        object_format = g.line(repo, "rev-parse", "--show-object-format")
        g.git(destination, "init", "--quiet", "--template=", f"--object-format={object_format}")
        copied = subprocess.run(["/bin/cp", "-cR", str(objects), str(destination / ".git")], capture_output=True)
        if copied.returncode == 0 and not g.git(destination, "cat-file", "-e", f"{base}^{{commit}}", check=False).returncode:
            return
        atomic_io.rmtree_owned(destination / ".git")
    g.git(repo, "clone", "--quiet", "--no-hardlinks", "--no-local", "--no-checkout", "--template=",
          "--", str(repo), str(destination))
    if g.git(destination, "cat-file", "-e", f"{base}^{{commit}}", check=False).returncode:
        g.git(destination, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", str(repo), base)
    g.git(destination, "remote", "remove", "origin")


@contextmanager
def cow_sandbox(repo):
    """Pin committed HEAD and main for diagnostics; require a clean delivery worktree."""
    repo = Path(repo).resolve()
    _, state = g.repository(repo, config_dir=_config.get())
    children = state.workspace_root / CHILD_WORKTREES_DIR
    delivery_child = repo.parent in (children, children / DELEGATION_WORKTREES_DIR)
    lock = state.policy_lock() if delivery_child else nullcontext()
    with lock:
        head_sha = g.head(repo)
        main_base_sha = g.ref_oid(repo, g.MAIN_REF)
        if delivery_child and (not g.clean(repo, expected=head_sha) or g.head(repo) != head_sha):
            raise BbxError("exec", "DIRTY_CHILD_WORKTREE", f"Commit or clear pending changes before CoW: {repo}")
    with cow_sandbox_at(repo, head_sha, main_base_sha) as handle:
        yield handle


@contextmanager
def cow_sandbox_at(repo, head_sha, base_sha, *, base_ref=g.MAIN_REF):
    """Yield a detached checkout with the supplied HEAD and frozen base.

    After handoff the launcher calls mark_stopped on preparation failure or
    confirmed shutdown. An exceptional exit alone cannot establish either.
    """
    root = resolve_cache_dir("bbx-cow")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix = sandbox_prefix(".staging-cow", _config.get() or resolve_config_dir())
    staging = Path(tempfile.mkdtemp(prefix=prefix, dir=root)).resolve()
    scratch = staging.with_name("bbx-cow-" + staging.name.removeprefix(".staging-cow-"))
    with atomic_io.file_lock(staging / ".cow.lock", blocking=True):
        os.rename(staging, scratch)
        with _checkout(repo, head_sha, base_sha, base_ref, scratch) as handle:
            yield handle


@contextmanager
def _checkout(repo, head_sha, base_sha, base_ref, scratch):
    identity = scratch.lstat()
    stopped = False
    closed = False

    def mark_stopped():
        nonlocal stopped
        if not stopped and closed:
            with atomic_io.try_lock_existing(scratch / ".cow.lock") as status:
                if status == "acquired" and os.path.samestat(identity, scratch.lstat()):
                    atomic_io.rmtree_owned(scratch)
        stopped = True

    checkout = scratch / "work"
    try:
        checkout.mkdir()
        _clone_objects(repo, head_sha, checkout)
        g.git(checkout, "checkout", "--quiet", "--detach", head_sha)
        if base_sha is not None:
            if g.git(checkout, "cat-file", "-e", f"{base_sha}^{{commit}}", check=False).returncode:
                g.git(checkout, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--",
                      str(repo), base_sha)
            g.git(checkout, "update-ref", base_ref, base_sha)
        elif previous := g.ref_oid(checkout, base_ref):
            g.git(checkout, "update-ref", "--no-deref", "-d", base_ref, previous)
        if base_ref != g.MAIN_REF and (main := g.ref_oid(repo, g.MAIN_REF)):
            if (g.git(checkout, "cat-file", "-e", f"{main}^{{commit}}", check=False).returncode == 0
                    or g.git(checkout, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--",
                             str(repo), main, check=False).returncode == 0):
                g.git(checkout, "update-ref", g.MAIN_REF, main)
    except BaseException:
        atomic_io.rmtree_owned(scratch)
        raise
    try:
        yield CowHandle(checkout, mark_stopped)
    finally:
        closed = True
        if stopped:
            try:
                atomic_io.rmtree_owned(scratch)
            except OSError as exc:
                logging.warning("CoW cleanup failed for %s: %s", scratch, exc)
