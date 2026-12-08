"""Independent slice repositories, committed-chain audit and CoW checkouts."""

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from vocab import BbxError, CHILD_WORKTREES_DIR

from . import _git as g
from ._state import directory, sync_directory, write_json
from .hooks.rules import body_lines, check_changes, fold, raw_changes, repo_path

_HERE = Path(__file__).resolve().parent
_STEP = Path(".task-tmp/step-repo.git")
_GIT_POINTER = f"gitdir: {_STEP}\n"
_WORKER_EXCLUDE = b"/.task-tmp/\n"
_DIFF = ("--no-renames", "--no-ext-diff", "--no-textconv")
_LOCAL_KEYS = {
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates", "core.ignorecase",
    "core.precomposeunicode", "core.symlinks", "core.hookspath", "extensions.objectformat",
    "bbx.runid", "bbx.sliceid", "bbx.roundid", "user.name", "user.email",
    "commit.gpgsign", "maintenance.auto", "gc.auto",
}


def _plain_objects(objects, *, independent=False):
    if not objects.is_dir() or objects.is_symlink():
        return False
    for parent, dirs, files in os.walk(objects):
        for name in dirs:
            if (Path(parent) / name).is_symlink():
                return False
        for name in files:
            path = Path(parent) / name
            entry = path.lstat()
            if (not stat.S_ISREG(entry.st_mode) or name in ("alternates", "http-alternates")
                    or independent and entry.st_nlink != 1):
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
        shutil.rmtree(destination / ".git")
    g.git(repo, "clone", "--quiet", "--no-hardlinks", "--no-local", "--no-checkout", "--template=",
          "--", str(repo), str(destination))
    if g.git(destination, "cat-file", "-e", f"{base}^{{commit}}", check=False).returncode:
        g.git(destination, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", str(repo), base)
    g.git(destination, "remote", "remove", "origin")


@contextmanager
def cow_sandbox(repo):
    """Pin committed HEAD and main for diagnostics; require a clean delivery worktree."""
    repo = Path(repo).resolve()
    _, state = g.repository(repo)
    delivery_child = repo.parent == state.workspace_root / CHILD_WORKTREES_DIR
    lock = state.policy_lock() if delivery_child else nullcontext()
    with lock:
        head_sha = g.head(repo)
        main_base_sha = g.ref_oid(repo, g.MAIN_REF)
        if delivery_child and (not g.clean(repo, expected=head_sha) or g.head(repo) != head_sha):
            raise BbxError("exec", "DIRTY_CHILD_WORKTREE", f"Commit or clear pending changes before CoW: {repo}")
    with cow_sandbox_at(repo, head_sha, main_base_sha) as checkout:
        yield checkout


@contextmanager
def cow_sandbox_at(repo, head_sha, main_base_sha):
    """Yield a detached checkout with the supplied HEAD and main commits."""
    with tempfile.TemporaryDirectory(prefix="bbx-cow-") as scratch:
        checkout = Path(scratch).resolve() / "work"
        checkout.mkdir()
        _clone_objects(repo, head_sha, checkout)
        g.git(checkout, "checkout", "--quiet", "--detach", head_sha)
        if main_base_sha is not None:
            if g.git(checkout, "cat-file", "-e", f"{main_base_sha}^{{commit}}", check=False).returncode:
                g.git(checkout, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--",
                      str(repo), main_base_sha)
            g.git(checkout, "update-ref", g.MAIN_REF, main_base_sha)
        elif main := g.ref_oid(checkout, g.MAIN_REF):
            g.git(checkout, "update-ref", "--no-deref", "-d", g.MAIN_REF, main)
        yield checkout


def worker_path(state, run_id, slice_id):
    return state.workspace_root / run_id / f"wt-{slice_id}"


def _work_directory(path, *, create=False):
    for parent in (path.parent.parent, path.parent, path):
        directory(parent, create=create and parent != path)
    if path.resolve() != path:
        raise BbxError("clone", "WORKER_PATH_DENY", str(path))
    return path


def _read_config(store):
    raw = g.output(store.anchor, "config", "--file", str(store / "config"), "--no-includes", "--null", "--list")
    items = [entry.split(b"\n", 1) for entry in raw.split(b"\0") if entry]
    if any(len(item) != 2 or os.fsdecode(item[0]) not in _LOCAL_KEYS for item in items):
        raise BbxError("clone", "WORKER_GIT_CONFIG_DENY", str(store))
    config = {os.fsdecode(key): os.fsdecode(value) for key, value in items}
    if len(config) != len(items):
        raise BbxError("clone", "WORKER_GIT_CONFIG_DENY", str(store))
    return config


def inspect_worker(path, run_id, slice_id, fence):
    _work_directory(path)
    store = path / _STEP
    try:
        directory(path / ".task-tmp")
        directory(store)
        pointer = path / ".git"
        if not stat.S_ISREG(pointer.lstat().st_mode) or pointer.read_text(encoding="ascii") != _GIT_POINTER:
            raise ValueError("Unexpected worker .git pointer")
        if not _plain_objects(store / "objects", independent=True):
            raise ValueError("Worker object store must be self-contained")
        for name in ("commondir", "gitdir", "shallow", "info/grafts"):
            if os.path.lexists(store / name):
                raise ValueError(f"Unexpected worker Git metadata: {name}")
        for root, dirs, files in os.walk(store):
            if Path(root) == store:
                dirs.remove("objects")
            if (any((Path(root) / name).is_symlink() for name in dirs)
                    or any(not stat.S_ISREG((Path(root) / name).lstat().st_mode) for name in files)):
                raise ValueError("Worker Git metadata must contain only regular files and directories")
        config = _read_config(store)
        if (config.get("bbx.runid"), config.get("bbx.sliceid")) != (run_id, slice_id):
            raise ValueError("Worker Git binding does not match the slice")
        if fence is not None:
            fence(store)
    except (OSError, ValueError) as exc:
        raise BbxError("clone", "WORKER_GIT_DENY", f"{path}: {exc}") from exc
    return store


def _ensure_worker_exclude(store):
    info = directory(store / "info", create=True)
    exclude = info / "exclude"
    try:
        existing = exclude.read_bytes()
    except FileNotFoundError:
        existing = b""
    if _WORKER_EXCLUDE.rstrip(b"\n") in existing.splitlines():
        return
    separator = b"\n" if existing and not existing.endswith(b"\n") else b""
    with tempfile.TemporaryDirectory(dir=info, prefix=".exclude-") as scratch:
        new = Path(scratch) / "exclude"
        new.write_bytes(existing + separator + _WORKER_EXCLUDE)
        new.chmod(0o600)
        new.replace(exclude)


def create_worker(repo, path, base, run_id, slice_id, hooks, fence):
    _work_directory(path, create=True)
    if path.exists():
        _ensure_worker_exclude(inspect_worker(path, run_id, slice_id, fence))
        return
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".slice-init-") as scratch:
        worker = Path(scratch) / "work"
        worker.mkdir()
        _clone_objects(repo, base, worker)
        g.git(worker, "checkout", "--quiet", "-B", f"work/{run_id}/{slice_id}", base)
        metadata = worker / ".task-tmp"
        metadata.mkdir(mode=0o700)
        (worker / ".git").rename(worker / _STEP)
        (worker / ".git").write_text(_GIT_POINTER, encoding="ascii")
        shutil.copytree(hooks, metadata / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
        (metadata / "hooks").chmod(0o700)
        for hook_entry in (metadata / "hooks").rglob("*"):
            if not hook_entry.is_symlink():
                hook_entry.chmod(0o700 if hook_entry.is_dir() or (hook_entry.stat().st_mode & 0o111) else 0o600)
        config = {**g.IDENTITY_CONFIG, "core.hooksPath": ".task-tmp/hooks",
                  "bbx.runId": run_id, "bbx.sliceId": slice_id}
        for key, value in config.items():
            g.git(worker, "config", "--local", key, value)
        wrapper = metadata / "bbx-step-git"
        shutil.copyfile(_HERE / "step-git.sh", wrapper)
        wrapper.chmod(0o755)
        _ensure_worker_exclude(inspect_worker(worker, run_id, slice_id, fence))
        worker.rename(path)
        sync_directory(path.parent)


def configure_round(path, run_id, slice_id, round_id, scope, fence):
    _ensure_worker_exclude(inspect_worker(path, run_id, slice_id, fence))
    g.git(path, "config", "--local", "--replace-all", "bbx.roundId", round_id)
    g.git(path, "config", "--local", "--replace-all", "core.hooksPath", ".task-tmp/hooks")
    write_json(path / ".task-tmp" / "scope.json", scope)


def reclaimable(worker, run_id, sid, fence, *, expected=None):
    store = inspect_worker(worker, run_id, sid, fence)
    head = g.head(worker)
    if (expected is not None and expected != head or not g.clean(worker, expected=head, worker=True)
            or any((store / name).exists() for name in
                   ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"))):
        return False
    refs = g.line(worker, "for-each-ref", "--format=%(objectname) %(symref) %(refname)").splitlines()
    return all(not symref and ref != "refs/stash" and g.ancestor(worker, oid, head)
               for oid, symref, ref in (row.split(" ", 2) for row in refs))


def remove_worker(wt: Path) -> None:
    task_tmp = wt / ".task-tmp"
    if task_tmp.is_dir() and not task_tmp.is_symlink():
        task_tmp.chmod(0o700)
        for entry in task_tmp.rglob("*"):
            if not entry.is_symlink():
                entry.chmod(0o700 if entry.is_dir() else 0o600)
    shutil.rmtree(wt)


def cleanup_staged_worker(item, run_id, sid, fence):
    wt = Path(item["wt_real"])
    try:
        if not wt.exists():
            return None
        staged = item["staged_oid"]
        if not staged or not reclaimable(wt, run_id, sid, fence, expected=staged):
            raise BbxError("cleanup", "UNPRESERVED_WORKTREE", str(wt))
        remove_worker(wt)
    except (BbxError, OSError) as exc:
        return {"slice_id": sid, "detail": str(exc)}
    return None


def changes(repo, parent, commit):
    return list(raw_changes(g.output(repo, "diff-tree", "-r", "--raw", "--no-commit-id", "--no-abbrev",
                                     "-z", *_DIFF, parent, commit)))


def chain(repo, base, tip):
    rows = g.line(repo, "rev-list", "--reverse", "--first-parent", "--parents", f"{base}..{tip}")
    parent = base
    commits = []
    for row in rows.splitlines():
        oid, *parents = row.split()
        if parents != [parent]:
            raise BbxError("audit", "NON_LINEAR_HISTORY", oid)
        commits.append(oid)
        parent = oid
    if parent != tip:
        raise BbxError("audit", "NON_LINEAR_HISTORY", tip)
    return commits


def check_tree(repo, tip):
    spellings = {}
    paths = g.output(repo, "ls-tree", "-r", "-t", "--name-only", "-z", tip).split(b"\0")[:-1]
    for name in paths:
        path = repo_path(os.fsdecode(name))
        key = fold(path)
        if key in spellings or any(fold(part) == ".git" for part in path.split("/")):
            raise BbxError("audit", "UNSAFE_TREE", path)
        spellings[key] = path


def import_head(repo, store, run_id, slice_id, tip):
    g.git(repo, "-c", "fetch.fsckObjects=true", "fetch", "--quiet", "--no-tags",
          "--no-write-fetch-head", "--", str(store), tip)
    g.publish_ref(repo, g.imported_ref(run_id, slice_id), tip)


def audit(repo, worker, run, item, attempt, fence, *, clean=True, import_objects=True):
    run_id, slice_id = run["run_id"], item["slice_id"]
    store = inspect_worker(worker, run_id, slice_id, fence)
    expected = attempt["expected_head_sha"]
    base = attempt.get("base_sha") or item.get("base_sha") or run["base_sha"]
    if g.line(worker, "symbolic-ref", "--no-recurse", "HEAD") != f"refs/heads/work/{run_id}/{slice_id}":
        raise BbxError("audit", "WORKER_BRANCH_MISMATCH", str(worker))
    tip = g.head(worker)
    if attempt.get("dispatch_kind") == "reverify" and tip != expected:
        raise BbxError("audit", "STEP_HEAD_CONFLICT", tip)
    delta = chain(worker, expected, tip)
    commits = chain(worker, base, tip)
    touched = set()
    check_tree(worker, tip)
    try:
        for parent, commit in zip([base, *commits], commits):
            entries = changes(worker, parent, commit)
            if not entries:
                raise ValueError(f"Empty commit: {commit}")
            check_changes(entries, attempt["spec"]["scope"], lambda *args, **kwargs: g.output(worker, *args, **kwargs))
            touched.update(path for path, _, _ in entries)
        for commit in delta:
            message = g.output(worker, "cat-file", "commit", commit).partition(b"\n\n")[2]
            body_lines(message.decode("utf-8", errors="surrogateescape"), (run_id, slice_id, attempt["round_id"]))
    except ValueError as exc:
        raise BbxError("audit", "GIT_FENCE_DENY", str(exc)) from exc
    if import_objects and tip != base:
        import_head(repo, store, run_id, slice_id, tip)
    result = {"head_sha": tip, "pinned_oid": tip, "full_commits": commits, "delta_commits": delta,
              "touched_paths": sorted(touched), "fence_ok": True,
              "clean": clean and g.clean(worker, expected=tip, worker=True)}
    if clean and not result["clean"]:
        paths, total = g.dirty_paths(worker, expected=tip, worker=True)
        result["dirty_paths"] = paths
        if total > len(paths):
            result["dirty_paths_total"] = total
    return result
