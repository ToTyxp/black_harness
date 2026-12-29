"""Ownership checks and disposal of legacy workspaces during GC only."""

from contextlib import nullcontext
import os
from pathlib import Path
import stat
import subprocess

from contracts.primitives.atomic_io import rmtree_owned
from contracts.primitives.runtime_env import resolve_canonical_path
from vocab import JJ_SUBDIR, BbxError, parse_commit_oid

from . import _git as g
from ._candidate_tree import temporary_index
from ._git import worker_path
from ._state import directory, read_json, sync_directory


def _jj(cwd, *args):
    env = {key: value for key, value in g.git_env().items() if not key.startswith("JJ_")}
    env.update(JJ_CONFIG=os.devnull, JJ_USER=g.IDENTITY_CONFIG["user.name"], JJ_EMAIL=g.IDENTITY_CONFIG["user.email"])
    try:
        result = subprocess.run(["jj", *args], cwd=cwd, env=env, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise BbxError("worktree", "JJ_FAILED", os.fsdecode(getattr(exc, "stderr", None) or b"") or str(exc)) from exc
    return os.fsdecode(result.stdout).strip()


def _draft(item):
    """Only the original checkout can authorize collection after a virtual rebuild."""
    if "retired_workspace" not in item:
        return item
    draft = item["retired_workspace"]
    if (not isinstance(draft, dict) or draft.keys() != {"generation", "base_sha", "head_sha"}
            or type(draft["generation"]) is not int
            or not 1 <= draft["generation"] <= item["generation"]
            or "workspace_generation" not in item or item["workspace_generation"] is not None):
        raise BbxError("gc", "WORKER_GIT_DENY", item["slice_id"])
    for field in ("base_sha", "head_sha"):
        parse_commit_oid(draft[field], phase="gc")
    return draft


def physical_workspace_generation(item):
    draft = _draft(item)
    return draft.get("workspace_generation", draft["generation"])


def workspace_name(run, item):
    # Neither identifier admits '+', so only separators contain underscores.
    run_id = run["run_id"].replace("_", "+")
    sid = item["slice_id"].replace("_", "+")
    generation = physical_workspace_generation(item)
    return f"{run_id}__{sid}__g{generation}"


def _graph(state, run):
    identity = run["instance_id"]
    if not identity or Path(identity).name != identity or identity in (".", ".."):
        raise BbxError("worktree", "BAD_BRANCH_SNAPSHOT", identity)
    return state.workspace_root / ".branches" / identity / "branch_jj"


def validate_worker_directory(state, run, item, *, create=False):
    path = worker_path(state, run["run_id"], item["slice_id"])
    recorded = Path(item["wt_real"])
    if (path.resolve() != path or resolve_canonical_path(path) != resolve_canonical_path(recorded)
            or recorded.is_symlink() or recorded.parent.is_symlink() or recorded.parent.parent.is_symlink()):
        raise BbxError("worktree", "WORKER_PATH_DENY", str(path))
    directory(path.parent, create=create)
    return directory(path)


def _file(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected regular file: {path}")
    return os.fsdecode(path.read_bytes()).removesuffix("\n")


def _check_store(graph, fence):
    store = graph / ".git"
    if (graph.resolve() != graph or store.is_symlink() or (graph / ".jj").is_symlink()
            or (graph / ".jj/repo/store/git_target").resolve().parent != graph / ".jj/repo/store"
            or _file(graph / ".jj/repo/store/git_target") != "../../../.git"):
        raise ValueError("Unexpected colocated repository")
    if (any(os.path.lexists(store / name) for name in ("commondir", "objects/info/alternates",
                                                        "objects/info/http-alternates", "info/grafts"))
            or (store / "objects").is_symlink() or (store / "config").is_symlink()):
        raise ValueError("Unexpected Git store indirection")
    if fence:
        fence(store)
    config = g.output(store.anchor, "config", "--file", str(store / "config"), "--no-includes",
                      "--null", "--name-only", "--list")
    if set(config.split(b"\0")) - {
        b"", b"core.repositoryformatversion", b"core.filemode", b"core.bare", b"core.logallrefupdates",
        b"core.ignorecase", b"core.precomposeunicode", b"core.symlinks", b"extensions.objectformat",
        b"extensions.relativeworktrees",
    }:
        raise BbxError("worktree", "WORKER_GIT_CONFIG_DENY", str(store))
    return store


def inspect_worker(state, run, item, fence):
    """Check both directions of the linked checkout without trusting its HEAD or index."""
    path = validate_worker_directory(state, run, item)
    graph = _graph(state, run)
    try:
        store = _check_store(graph, fence)
        pointer = _file(path / ".git")
        admin = resolve_canonical_path(path / pointer.removeprefix("gitdir: "))
        if (not pointer.startswith("gitdir: ") or admin.parent != store / "worktrees"
                or _file(admin / "commondir") != "../.."
                or resolve_canonical_path(admin / _file(admin / "gitdir")) != path / ".git"
                or (path / ".jj").is_symlink()
                or resolve_canonical_path(path / ".jj" / _file(path / ".jj/repo")) != graph / ".jj/repo"
                or resolve_canonical_path(_jj(graph, "--ignore-working-copy", "workspace", "root",
                                              "--name", workspace_name(run, item))) != path):
            raise ValueError("Workspace binding mismatch")
    except (OSError, ValueError) as exc:
        raise BbxError("worktree", "WORKER_GIT_DENY", f"{path}: {exc}") from exc
    return path


def _operation(graph):
    return _jj(graph, "--ignore-working-copy", "op", "log", "--no-graph", "-n1", "-T", "id")


def _require_operation(graph, journal):
    record = read_json(journal) or {}
    expected = record.get("expected_op_id")
    pending = record.get("pending_op")
    if not expected or not (current := _operation(graph)):
        raise BbxError("worktree", "JJ_OP_CONFLICT", str(graph))
    if pending is None and current == expected:
        return current
    if (not isinstance(pending, dict) or pending.get("parent_op_id") != expected
            or not isinstance(pending.get("args"), list) or not pending["args"]
            or not all(isinstance(arg, str) for arg in pending["args"])):
        raise BbxError("worktree", "JJ_OP_CONFLICT", str(graph))
    if current != expected:
        chain = _jj(graph, "--ignore-working-copy", "op", "log", "--no-graph", "-n2",
                    "-T", 'id ++ "\\n"').splitlines()
        if chain != [current, expected]:
            raise BbxError("worktree", "JJ_OP_CONFLICT", str(graph))
    return current


def _journal(state, run, *, create=False):
    return state.subdir(JJ_SUBDIR, create=create) / f"{run['instance_id']}.json"


def _workspace_names(graph):
    return set(_jj(graph, "--ignore-working-copy", "workspace", "list", "-T", 'name ++ "\\n"').splitlines())


def _superseded(graph, journal, fence, primary_graph):
    # The journal belongs to the primary graph after relocation.
    if primary_graph is None or not os.path.lexists(primary_graph):
        return False
    _check_store(primary_graph, fence)
    _require_operation(primary_graph, journal)
    if not _operation(graph):
        raise BbxError("worktree", "JJ_OP_CONFLICT", str(graph))
    return True


def verify_operation(state, run, fence, primary_graph):
    graph = _graph(state, run)
    journal = _journal(state, run)
    if not _superseded(graph, journal, fence, primary_graph):
        _require_operation(graph, journal)


def reclaimable(repo, worker, item):
    """Only collect drafts whose files still match the frozen candidate."""
    item = _draft(item)
    if g.head(worker) != item["base_sha"] or g.git(worker, "diff", "--quiet", "--cached", check=False).returncode:
        return False
    tip = item["head_sha"]
    with temporary_index(repo, tip, work_tree=worker) as env:
        if g.git(repo, "diff", "--quiet", "--no-ext-diff", tip, "--", env=env, check=False).returncode:
            return False
        if next(g._untrusted_ignored(repo, tip, env=env), None) is not None:
            return False
        return not g.output(repo, "ls-files", "-z", "--others", "--exclude-per-directory=.gitignore",
                            "--", *g._WORKER_PATHS, env=env)


def remove_worker(repo, state, run, item, fence, primary_graph=None):
    with state.instance_jj_lock(run["instance_id"]):
        path = inspect_worker(state, run, item, fence)
        verify_operation(state, run, fence, primary_graph)
        if not reclaimable(repo, path, item):
            raise BbxError("gc", "DIRTY_WORKTREE", str(path))
        rmtree_owned(path)


def collect_graph(state, runs, fence, inventory, *, eligible, apply, last=True, primary_graph=None):
    owner = runs[0]
    identity = owner["instance_id"]
    graph = _graph(state, owner)
    journal = _journal(state, owner)
    if graph.resolve() != graph:
        raise BbxError("gc", "WORKER_PATH_DENY", str(graph))
    if not directory(graph).exists() and not journal.exists():
        return True
    lock = state.instance_jj_lock(identity) if eligible and apply else nullcontext()
    with lock:
        return _collect_graph(state, runs, fence, inventory, graph, journal, eligible, apply, last, primary_graph)


def _collect_graph(state, runs, fence, inventory, graph, journal, eligible, apply, last, primary_graph):
    identity = runs[0]["instance_id"]
    if eligible and graph.exists():
        _check_store(graph, fence)
        if not _superseded(graph, journal, fence, primary_graph):
            _require_operation(graph, journal)
        # Read-only jj queries leave registrations for removed drafts in the graph.
        # Accept only names and worktree paths owned by this exact set of runs.
        paths = {graph}
        names = {"default"}
        required_paths = {graph}
        required_names = {"default"}
        for run in runs:
            for item in run["slices"].values():
                path = validate_worker_directory(state, run, item)
                name = workspace_name(run, item)
                paths.add(path)
                names.add(name)
                if path.exists():
                    required_paths.add(path)
                    required_names.add(name)
        registered = {entry.path for entry in g.worktrees(graph)}
        eligible = ((not apply or required_paths == {graph})
                    and required_names <= _workspace_names(graph) <= names
                    and required_paths <= registered <= paths
                    and not any(p.name not in (".jj", ".git") for p in graph.iterdir()))
    inventory["graphs"].append({"instance_id": identity, "graph": str(graph), "journal": str(journal),
                                "reclaimable": eligible})
    if apply and eligible:
        if graph.exists():
            rmtree_owned(graph)
            sync_directory(graph.parent)
            inventory["removed_graphs"].append(str(graph))
        if last:
            journal.unlink(missing_ok=True)
            sync_directory(journal.parent)
    return eligible
