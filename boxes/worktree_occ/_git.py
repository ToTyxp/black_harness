"""Git plumbing for shared repositories and checked-out compare-and-swap."""

from hashlib import sha256
from io import BytesIO
from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import NamedTuple
from uuid import uuid4

from contracts.ports.worktree_contract import DIRTY_PATHS_LIMIT
from contracts.primitives.source_metrics import hotspot_paths
from contracts.primitives.runtime_env import clean_git_env, resolve_canonical_path, resolve_config_dir
from vocab import (
    CHILD_WORKTREES_DIR, DELEGATION_WORKTREES_DIR, MAIN_REF, RUN_LOCKS_SUBDIR, BbxError, WORKTREE_ROOT_PREFIX,
    is_ordinary_branch, parse_commit_oid, parse_run_id, parse_slice_id,
)
from vocab.protocol import WORKSPACE_BINDING_FILE, WORKSPACE_ID_FILE

from . import _locators
from ._state import State, directory, read_json, scan, sync_directory, write_bytes_atomic, write_json

REF_ROOT = "refs/bbx/v10"
_MAX_BATCH_STDERR_BYTES = 65536
_WORKER_PATHS = (".", ":(top,exclude).task-tmp", ":(top,exclude).jj")
_TRACKED_DIFF = ("--no-ext-diff", "--ignore-submodules=none")
IDENTITY_CONFIG = {
    "user.name": "BBX Worker",
    "user.email": "bbx-worker@localhost",
}


class WorktreeEntry(NamedTuple):
    path: Path
    branch: str
    locked: bool


def git_env(extra=None):
    env = clean_git_env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_GRAFT_FILE=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    env.update(extra or {})
    return env


def git_command(repo, *args):
    return ["git", "--no-replace-objects", "-C", str(repo), "-c", f"core.hooksPath={os.devnull}",
            "-c", "core.fsmonitor=false", *args]


def _git_io_error(exc):
    return BbxError("git", "GIT_FAILED", str(exc))


def _require_git_success(command, code, stderr):
    if code:
        raise BbxError("git", "GIT_FAILED", os.fsdecode(stderr).strip() or command, exit_code=code)


def _git_failure(result, command):
    return BbxError("git", "GIT_FAILED", os.fsdecode(result.stderr).strip() or command,
                    exit_code=result.returncode)


def git(repo, *args, input=None, check=True, env=None):
    try:
        result = subprocess.run(git_command(repo, *args), input=input, capture_output=True, env=git_env(env))
    except OSError as exc:
        raise _git_io_error(exc) from exc
    if check:
        _require_git_success(args[0], result.returncode, result.stderr)
    return result


def _check_batch_exit(process, diagnostics):
    if process.returncode:
        try:
            diagnostics.seek(0)
            stderr = diagnostics.read(_MAX_BATCH_STDERR_BYTES)
        except OSError as exc:
            raise _git_io_error(exc) from exc
        _require_git_success("cat-file", process.returncode, stderr)


def _close_batch_process(process, *, abort=False):
    try:
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        if abort and process.stdout is not None:
            with suppress(OSError):
                process.stdout.close()
        if process.poll() is None:
            if not abort:
                process.wait()
            else:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    with suppress(OSError):
                        process.kill()
                    process.wait()
    finally:
        if process.stdout is not None:
            with suppress(OSError):
                process.stdout.close()


@contextmanager
def blob_batch(repo):
    """Stream frozen Git blobs from one cat-file --batch process with isolated stderr diagnostics."""
    with ExitStack() as files:
        try:
            diagnostics = files.enter_context(tempfile.TemporaryFile())
            process = subprocess.Popen(
                git_command(repo, "cat-file", "--batch"), env=git_env(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
            )
        except OSError as exc:
            raise _git_io_error(exc) from exc
        try:
            yield process
        except BaseException as exc:
            _close_batch_process(process, abort=True)
            if isinstance(exc, BrokenPipeError):
                _check_batch_exit(process, diagnostics)
                raise _git_io_error(exc) from exc
            if isinstance(exc, BbxError) and exc.phase == "git" and exc.code == "GIT_FAILED":
                _check_batch_exit(process, diagnostics)
            raise
        _close_batch_process(process)
        _check_batch_exit(process, diagnostics)


def output(repo, *args, **kwargs):
    return git(repo, *args, **kwargs).stdout


def line(repo, *args, **kwargs):
    return os.fsdecode(output(repo, *args, **kwargs)).removesuffix("\n")


def ref_oid(repo, ref):
    # Read identity and target together. A pattern may also match a descendant.
    record = line(repo, "for-each-ref", "--count=1", "--format=%(refname)%00%(symref)%00%(objectname)", "--", ref)
    if record:
        name, symbolic, oid = record.split("\0")
        if name == ref:
            if symbolic:
                raise BbxError("git", "SYMBOLIC_REF_DENY", ref)
            return parse_commit_oid(oid, phase="git")
    # Git omits dangling symbolic refs from the enumeration.
    if git(repo, "symbolic-ref", "--no-recurse", "-q", ref, check=False).returncode == 0:
        raise BbxError("git", "SYMBOLIC_REF_DENY", ref)
    return None


def head(repo):
    return parse_commit_oid(line(repo, "rev-parse", "--verify", "HEAD^{commit}"), phase="git")


def commit_exists(repo, oid):
    result = git(repo, "rev-parse", "--verify", "--quiet", f"{oid}^{{commit}}", check=False)
    if result.returncode not in (0, 1):
        raise _git_failure(result, "rev-parse")
    return result.returncode == 0


def ancestor(repo, older, newer):
    result = git(repo, "merge-base", "--is-ancestor", older, newer, check=False)
    if result.returncode not in (0, 1):
        raise _git_failure(result, "merge-base")
    return result.returncode == 0


def optional_ancestor(repo, older, newer):
    """Check ancestry for optional historical evidence without hiding Git failures."""
    return commit_exists(repo, older) and commit_exists(repo, newer) and ancestor(repo, older, newer)


def merge_tree(repo, *args, replay=False):
    config = ("-c", "merge.renormalize=false") if replay else ()
    return git(repo, *config, "-c", "diff.algorithm=histogram", "merge-tree", "--write-tree", "--no-messages",
               *args, check=False)


def diff_paths(repo, *revisions):
    """Count a rename at both endpoints, including paths with embedded newlines."""
    names = output(repo, "diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none",
                   "--name-only", "-z", *revisions, "--")
    return tuple(os.fsdecode(path) for path in names.split(b"\0") if path)


def worktrees(repo):
    records = output(repo, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    for record in records:
        fields = {key: value for key, _, value in (field.partition(b" ") for field in record.split(b"\0"))}
        if b"worktree" in fields:
            yield WorktreeEntry(resolve_canonical_path(os.fsdecode(fields[b"worktree"])),
                                os.fsdecode(fields.get(b"branch", b"")), b"locked" in fields)


def _path_workspace_id(common):
    return sha256(os.fsencode(common)).hexdigest()[:16]


def _workspace_id(common):
    path = directory(common / "bbx") / WORKSPACE_ID_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return _path_workspace_id(common)
    except OSError as exc:
        raise BbxError("state", "BAD_STATE_RECORD", str(path)) from exc
    try:
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Expected regular workspace identifier")
            value = stream.read(66).removesuffix(b"\n")
            if not re.fullmatch(rb"[A-Za-z0-9_-]{16,64}", value):
                raise ValueError("Invalid workspace identifier")
            return value.decode("ascii")
    except (OSError, ValueError) as exc:
        raise BbxError("state", "BAD_STATE_RECORD", str(path)) from exc


def child_path(state, target):
    root = state.workspace_root / CHILD_WORKTREES_DIR
    if not is_ordinary_branch(target):
        root /= DELEGATION_WORKTREES_DIR
    key = sha256(os.fsencode(target)).hexdigest()[:16]
    stem = target.rsplit("/", 1)[-1][:48]
    return root / f"{stem}-{key}"


def worker_path(state, run_id, sid):
    return state.workspace_root / run_id / f"wt-{sid}"


def _relocate_worker(previous, state, rid, sid, item):
    old = worker_path(previous, rid, sid)
    if item["slice_id"] != sid or item["wt_real"] != str(old):
        raise BbxError("state", "WORKER_PATH_DENY", item["wt_real"])
    new = worker_path(state, rid, sid)
    item["wt_real"] = str(new)
    for pending in (item.get("pending_rebase"), item.get("pending_recast")):
        if pending and pending["archive"] and Path(pending["archive"]).parent == old.parent:
            pending["archive"] = str(new.parent / Path(pending["archive"]).name)


def _relocate_runs(state, old_common):
    previous = State(state.common, Path(old_common).parent.parent / state.workspace_root.name)
    if previous.workspace_root == state.workspace_root:
        return
    # Only rebase exact managed paths. Other hashes require separate ownership proof.
    for mtime, run in state.iter_runs_with_mtime():
        rid = parse_run_id(run["run_id"])
        target = run["target_ref"]
        if run["child_wt"] != str(child_path(previous, target)):
            continue
        with state.run_lock(rid), ExitStack() as locks:
            for sid in sorted(run["slices"]):
                locks.enter_context(state.slice_lock(rid, parse_slice_id(sid)))
            if run != state.run(rid):
                raise BbxError("state", "RUN_CHANGED", rid)
            run["child_wt"] = str(child_path(state, target))
            for sid, item in run["slices"].items():
                _relocate_worker(previous, state, rid, sid, item)
            # Relocation neither promotes archived runs nor changes the recent window.
            path = state.record_path(RUN_LOCKS_SUBDIR, rid)
            write_json(path, run)
            os.utime(path, ns=(path.stat().st_atime_ns, mtime), follow_symlinks=False)


def _repair_worktrees(repo, state):
    children = directory(state.workspace_root / CHILD_WORKTREES_DIR)
    for parent in (children, directory(children / DELEGATION_WORKTREES_DIR)):
        for child in scan(parent):
            if child.resolve() == child and (child / ".git").is_file() and not (child / ".git").is_symlink():
                git(repo, "worktree", "repair", "--", str(child))
    for owner in scan(directory(state.workspace_root / ".branches"), "inst_*"):
        graph = owner / "branch_jj"
        if graph.resolve() == graph and directory(graph / ".git").is_dir():
            with state.instance_jj_lock(owner.name):
                git(graph, "worktree", "repair")


def check_workspace_binding(state, key, *, legacy_child=None, raw_parent=None):
    path = directory(state.workspace_root) / WORKSPACE_BINDING_FILE
    info = state.common.stat()
    expected = dict(version=1, workspace_id=key, common_git=str(state.common),
                    common_dev=info.st_dev, common_ino=info.st_ino)
    record = read_json(path)
    if record is not None:
        old = record.get("common_git")
        if (not isinstance(old, str) or not Path(old).is_absolute()
                or record != {**expected, "common_git": old}
                or old != str(state.common) and Path(old).exists() and not state.common.samefile(old)):
            raise BbxError("state", "WORKSPACE_ROOT_CONFLICT", str(path))
    elif key != _path_workspace_id(state.common):
        if legacy_child is not None:
            if not _same_workspace_alias(state, key, raw_parent):
                _check_renamed_workspace(state, key, legacy_child)
        elif any(scan(state.workspace_root)):
            # An identifier copied before binding cannot claim an occupied root.
            raise BbxError("state", "WORKSPACE_ROOT_CONFLICT", str(path))
    return path, record, expected


def _same_workspace_alias(state, key, raw_parent):
    if raw_parent is None or not state.common.is_relative_to(state.workspace_root.parent):
        return False
    alias = raw_parent / state.common.relative_to(state.workspace_root.parent)
    return alias.resolve() == alias and _path_workspace_id(alias) == key and state.common.samefile(alias)


def _check_renamed_workspace(state, key, child):
    """An unbound root needs evidence outside the copyable OCC records."""
    # A rename leaves the child's absolute pointer stale, but the reciprocal
    # registration moves with the common directory. A live old owner vetoes GC.
    pointer = child / ".git"
    if child.resolve() != child or not pointer.is_file() or pointer.is_symlink():
        raise BbxError("gc", "WORKSPACE_ROOT_CONFLICT", str(child))
    prefix, _, value = os.fsdecode(pointer.read_bytes()).removesuffix("\n").partition(": ")
    admin = Path(value)
    old = admin.parent.parent
    if (prefix != "gitdir" or not admin.is_absolute() or admin.name == ".." or admin.parent.name != "worktrees"
            or old.name != ".git" or old.parent.parent != state.workspace_root.parent
            or old.resolve() != old or _path_workspace_id(old) != key):
        raise BbxError("gc", "WORKSPACE_ROOT_CONFLICT", str(pointer))
    try:
        old.lstat()
    except FileNotFoundError:
        local = directory(directory(state.common / "worktrees") / admin.name)
        backlink = local / "gitdir"
        if (backlink.is_file() and not backlink.is_symlink()
                and resolve_canonical_path(os.fsdecode(backlink.read_bytes()).removesuffix("\n")) == pointer):
            return
    raise BbxError("gc", "WORKSPACE_ROOT_CONFLICT", str(old))


def _publish_once(path, writer, value):
    pending = path.with_name(f".{path.name}-{uuid4().hex}")
    writer(pending, value)
    try:
        os.link(pending, path)
    finally:
        pending.unlink()
        sync_directory(path.parent)


def ensure_workspace_identity(repo, state):
    key = _workspace_id(state.common)
    state.workspace_root = repo.parent / f"{WORKTREE_ROOT_PREFIX}{key}"
    directory(state.workspace_root, create=True)
    path, record, expected = check_workspace_binding(state, key)
    identifier = state.root / WORKSPACE_ID_FILE
    if not identifier.exists():
        try:
            _publish_once(identifier, write_bytes_atomic, key.encode())
        except FileExistsError:
            if _workspace_id(state.common) != key:
                raise BbxError("state", "WORKSPACE_ROOT_CONFLICT", str(identifier))
    if record is None:
        # Copies have independent policy locks. Only one may claim an empty root.
        try:
            _publish_once(path, write_json, expected)
        except FileExistsError:
            check_workspace_binding(state, key)
    elif record != expected:
        _repair_worktrees(repo, state)
        _relocate_runs(state, record["common_git"])
        _locators.relocate(state.config_dir, state, record["common_git"])
        write_json(path, expected)


class _RepositoryState(State):
    def __init__(self, common, primary, config_dir):
        key = _workspace_id(common)
        super().__init__(common, primary.parent / f"{WORKTREE_ROOT_PREFIX}{key}")
        check_workspace_binding(self, key)
        self.primary = primary
        self.config_dir = config_dir

    @contextmanager
    def policy_lock(self):
        with super().policy_lock():
            ensure_workspace_identity(self.primary, self)
            yield


def repository(repo, *, config_dir=None):
    repo = resolve_canonical_path(repo)
    common = resolve_canonical_path(line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    primary = next(worktrees(repo)).path
    return primary, _RepositoryState(common, primary, config_dir or resolve_config_dir())


def staged_ref(run_id, slice_id):
    return f"{REF_ROOT}/staged/{run_id}/{slice_id}"


def imported_ref(run_id, slice_id):
    return f"{REF_ROOT}/imported/{run_id}/{slice_id}"


def hidden_tracked(repo):
    return (entry[2:] for entry in output(repo, "ls-files", "-v", "-z").split(b"\0")
            if entry.startswith(b"S ") or entry[:1].islower())


def _untracked(repo, worker):
    ignores = ("--exclude-per-directory=.gitignore",) if worker else ("--exclude-standard",)
    paths = _WORKER_PATHS if worker else (".",)
    return output(repo, "ls-files", "--others", "--directory", "--no-empty-directory", *ignores, "-z", "--", *paths)


def base_sources(repo, base, changed):
    """Read only changed production blobs from the pinned base tree."""
    wanted = {os.fsencode(path) for path in hotspot_paths(changed)}
    if not wanted:
        return {}
    blobs = {}
    for entry in output(repo, "ls-tree", "-r", "-z", base).split(b"\0"):
        metadata, _, name = entry.partition(b"\t")
        if name in wanted and metadata.startswith((b"100644 ", b"100755 ")):
            blobs[os.fsdecode(name)] = metadata.split()[2]
    if not blobs:
        return {}
    requests = b"".join(oid + b"\n" for oid in blobs.values())
    stream = BytesIO(output(repo, "cat-file", "--batch", input=requests))
    sources = {}
    for name, oid in blobs.items():
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise BbxError("git", "GIT_FAILED", f"Missing base blob for {name}")
        raw = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise BbxError("git", "GIT_FAILED", f"Incomplete base blob for {name}")
        try:
            sources[name] = raw.decode().replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            continue
    return sources


def _committed_gitignores(repo, tip):
    for entry in output(repo, "ls-tree", "-r", "-z", tip).split(b"\0"):
        metadata, _, path = entry.partition(b"\t")
        if metadata.startswith((b"100644 ", b"100755 ")) and path.rsplit(b"/", 1)[-1] == b".gitignore":
            yield path


def _untrusted_ignored(repo, tip, *, changed=(), env=None):
    # Matching status reports ignored leaves or directly ignored directories.
    # ls-files --ignored --directory can collapse either to an unmatched ancestor.
    status = output(repo, "-c", f"core.excludesFile={os.devnull}", "status", "--porcelain=v1", "-z",
                    "--no-renames", "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=all",
                    "--", *_WORKER_PATHS, env=env)
    paths = [entry[3:] for entry in status.split(b"\0")
             if entry.startswith(b"!! ") and not entry[3:].startswith(b".task-tmp/") and entry[3:] != b".task-tmp"]
    if not paths:
        return
    trusted = set(_committed_gitignores(repo, tip)) - set(changed)
    matches = git(repo, "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-v", "-n", "-z", "--no-index",
                  "--stdin", input=b"\0".join(paths) + b"\0", check=False, env=env)
    if matches.returncode not in (0, 1):
        raise BbxError("git", "GIT_FAILED", os.fsdecode(matches.stderr).strip() or "check-ignore",
                       exit_code=matches.returncode)
    fields = matches.stdout.split(b"\0")[:-1]
    for offset in range(0, len(fields), 4):
        source, _, pattern, path = fields[offset:offset + 4]
        if source not in trusted or pattern.startswith(b"!"):
            yield path


def clean(repo, *, expected=None, worker=False):
    if worker:
        if (next(hidden_tracked(repo), None) is not None or output(repo, "ls-files", "--unmerged", "-z")
                or _untracked(repo, worker=True)):
            return False
        if expected is None:
            expected = head(repo)
    else:
        # One index walk: only H denotes a normal cached file. M, S, lowercase
        # tags and ? denote unmerged, skipped, assume-unchanged and extra paths.
        entries = output(repo, "ls-files", "-v", "-z", "--cached", "--others", "--exclude-standard",
                         "--directory", "--no-empty-directory")
        if any(entry and not entry.startswith(b"H ") for entry in entries.split(b"\0")):
            return False
    if expected is not None and git(repo, "diff", "--cached", "--quiet", *_TRACKED_DIFF,
                                    expected, "--", check=False).returncode:
        return False
    if git(repo, "diff", "--quiet", *_TRACKED_DIFF, "--", check=False).returncode:
        return False
    return not worker or next(_untrusted_ignored(repo, expected), None) is None


def dirty_paths(repo, *, expected=None, worker=False, limit=DIRTY_PATHS_LIMIT):
    tip = head(repo) if expected is None else expected
    paths = set(hidden_tracked(repo))
    for args in ((), ("--cached", tip)):
        changed = output(repo, "diff", "--name-only", "--no-renames", "-z", *_TRACKED_DIFF, *args, "--")
        paths.update(path for path in changed.split(b"\0") if path)
    untracked = set(_untracked(repo, worker).split(b"\0"))
    if worker:
        untracked.update(_untrusted_ignored(repo, tip, changed=paths))
    untracked.discard(b"")
    # Sorted byte paths place each folded directory directly before its descendants.
    folded_dir = b""
    for path in sorted(untracked):
        if folded_dir and path.startswith(folded_dir):
            continue
        paths.add(path)
        if path.endswith(b"/"):
            folded_dir = path
    sample = sorted(map(os.fsdecode, paths))[:limit]
    return sample, len(paths)


def publish_ref(repo, ref, oid):
    previous = ref_oid(repo, ref)
    if previous != oid:
        git(repo, "update-ref", "--no-deref", ref, oid, previous or "0" * len(oid))


def checkout_for_update(repo, ref, *, required):
    checkouts = [entry.path for entry in worktrees(repo) if entry.branch == ref]
    if len(checkouts) > 1 or (required and not checkouts):
        raise BbxError("land", "WORKTREE_MISMATCH", ref)
    return checkouts[0] if checkouts else None


def needs_checkout_update(checkout, ref, old, new, *, recovering):
    if line(checkout, "symbolic-ref", "--no-recurse", "HEAD") != ref:
        raise BbxError("land", "WORKTREE_MISMATCH", str(checkout))
    if clean(checkout, expected=old):
        return new != old
    if recovering and new != old and clean(checkout, expected=new):
        return False
    raise BbxError("land", "DIRTY_WORKTREE", str(checkout))


@contextmanager
def _prepared_transaction(repo, ref, commands):
    with subprocess.Popen(git_command(repo, "update-ref", "--no-deref", "--stdin"),
                          env=git_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as transaction:
        def request(commands, response):
            try:
                transaction.stdin.write(commands)
                transaction.stdin.flush()
                if transaction.stdout.readline().strip() == response:
                    return
            except BrokenPipeError:
                pass
            raise BbxError("land", "BRANCH_CAS_FAILED", f"{ref}: {transaction.stderr.read().strip()}")

        try:
            request("start\n", "start: ok")
            request(commands + "prepare\n", "prepare: ok")
            yield request
        finally:
            transaction.stdin.close()


def restore_checkout(repo, checkout, ref, tip, prepared):
    """Undo only the exact unpublished checkout while Git holds the target ref lock."""
    with _prepared_transaction(repo, ref, f"verify {ref} {tip}\n") as request:
        if not needs_checkout_update(checkout, ref, tip, prepared, recovering=True) and tip != prepared:
            git(checkout, "read-tree", "-m", "-u", prepared, tip)
        request("abort\n", "abort: ok")


def advance(repo, ref, old, new, *, verify=(), recovering=False, require_checkout=False, record=None):
    """Prepare and hold the ref CAS while updating its linked checkout."""
    if ref_oid(repo, ref) != old:
        raise BbxError("land", "BRANCH_CAS_FAILED", ref)
    if not ancestor(repo, old, new):
        raise BbxError("land", "NON_FAST_FORWARD", ref)
    checkout = checkout_for_update(repo, ref, required=require_checkout)
    checks = "".join(f"verify {name} {oid}\n" for name, oid in verify)
    with _prepared_transaction(repo, ref, f"update {ref} {new} {old}\n{checks}") as request:
        needs_checkout = checkout is not None and needs_checkout_update(
            checkout, ref, old, new, recovering=recovering,
        )
        if record is not None:
            record()
        if needs_checkout:
            git(checkout, "read-tree", "-m", "-u", old, new)
        try:
            request("commit\n", "commit: ok")
        except BbxError:
            if checkout is not None and old != new and ref_oid(repo, ref) == old:
                git(checkout, "read-tree", "-m", "-u", new, old)
            raise
