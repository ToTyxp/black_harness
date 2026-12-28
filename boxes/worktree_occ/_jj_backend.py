"""Branch-local colocated jj graphs and generation-bound draft workspaces."""

from contextlib import nullcontext
import os
from pathlib import Path
import re
import stat
import subprocess
from time import monotonic

from contracts.primitives.atomic_io import rmtree_owned
from contracts.primitives.runtime_env import resolve_canonical_path
from vocab import HEADS_PREFIX, JJ_SUBDIR, MIN_JJ_VERSION, BbxError

from . import _git as g, _lease_state as leases, _records
from ._git import worker_path
from ._state import directory, read_json, sync_directory, write_json


def _jj(cwd, *args):
    env = {key: value for key, value in g.git_env().items() if not key.startswith("JJ_")}
    env.update(JJ_CONFIG=os.devnull, JJ_USER=g.IDENTITY_CONFIG["user.name"], JJ_EMAIL=g.IDENTITY_CONFIG["user.email"])
    try:
        result = subprocess.run(["jj", *args], cwd=cwd, env=env, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        code = "JJ_VERSION_UNSUPPORTED" if args == ("--version",) else "JJ_FAILED"
        raise BbxError("worktree", code, os.fsdecode(getattr(exc, "stderr", None) or b"") or str(exc)) from exc
    return os.fsdecode(result.stdout).strip()


def require_version():
    version = _jj(None, "--version")
    match = re.match(r"jj (\d+)\.(\d+)(?:\.|\s|$)", version)
    if not match or tuple(map(int, match.groups())) < MIN_JJ_VERSION:
        minimum = ".".join(map(str, MIN_JJ_VERSION))
        raise BbxError("worktree", "JJ_VERSION_UNSUPPORTED", f"Expected jj >= {minimum}, found {version!r}")


def physical_workspace_generation(item):
    """Manual recovery retains the workspace even when the lease generation advances."""
    return item.get("workspace_generation", item["generation"])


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


def inspect_worker_binding(state, run, item, fence) -> tuple[Path, Path]:
    path = inspect_worker(state, run, item, fence)
    return path, _graph(state, run)


def _operation(graph):
    return _jj(graph, "--ignore-working-copy", "op", "log", "--no-graph", "-n1", "-T", "id")


def _require_operation(graph, journal, *, recover=True):
    record = read_json(journal) or {}
    expected = record.get("expected_op_id")
    pending = record.get("pending_op")
    current = _operation(graph)
    if not expected or not current:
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
    if recover:
        write_json(journal, {"expected_op_id": current})
    return current


def _mutate(graph, journal, *args):
    before = _require_operation(graph, journal)
    write_json(journal, {"expected_op_id": before, "pending_op": {"parent_op_id": before, "args": list(args)}})
    _jj(graph, *args)
    write_json(journal, {"expected_op_id": _operation(graph)})


def _journal(state, run, *, create=False):
    return state.subdir(JJ_SUBDIR, create=create) / f"{run['instance_id']}.json"


def _owns_creation(run, item, expected):
    if run.get("merged_verified_sha") or item["generation"] != expected["generation"]:
        return False
    if "request" not in run:
        return True
    row = item.get("lease")
    if (not row or row["state"] != "ACTIVE" or row["generation"] != item["generation"]
            or row["lease_id"] != expected["lease"]["lease_id"]
            or not item.get("claimed") or row["job_pid"] != os.getpid()):
        return False
    leases.require_owner(run, item, expected["lease"]["lease_id"])
    return True


def create_worker(repo, state, run, item, fence, *, rebuilding=False):
    started = monotonic()
    if rebuilding:
        # Rebuild already owns the complete transaction, including the graph lock.
        return _create_workspace(repo, state, run, item, fence, started, 0)
    run_id, sid = run["run_id"], item["slice_id"]
    identity = run["instance_id"]
    with state.slice_transaction(run_id, sid, blocking=True):
        current = state.run(run_id)
        if current["instance_id"] != identity or _records.instance(state, current["target_ref"]) != identity:
            raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", current["target_ref"])
        draft = current["slices"][sid]
        if not _owns_creation(current, draft, item):
            return None
        if draft["ready"]:
            return draft["workspace_timing"]
        # The durable not-ready record binds this creation to its generation.
        _records.require_active_branch(state, current["target_ref"], run=current)

    with state.slice_lock(run_id, sid, blocking=True), state.instance_jj_lock(identity):
        # Cancellation can win the gap between transactions.
        latest = state.run(run_id)
        candidate = latest["slices"][sid]
        if latest["instance_id"] != identity or not _owns_creation(latest, candidate, draft):
            return None
        if candidate["ready"]:
            return candidate["workspace_timing"]
        timing = _create_workspace(repo, state, current, draft, fence, started, (monotonic() - started) * 1000)

    with state.slice_transaction(run_id, sid, blocking=True):
        latest = state.run(run_id)
        candidate = latest["slices"][sid]
        if (latest["instance_id"] != identity or not _owns_creation(latest, candidate, draft)
                or _records.instance(state, current["target_ref"]) != identity):
            # Never remove a replacement which has already claimed the same path.
            if not candidate["ready"]:
                remove_worker(state, current, draft, fence)
            return None
        if not candidate["ready"]:
            candidate.update(ready=True, workspace_timing=timing)
            leases.save_run(state, latest)
        return candidate["workspace_timing"]


def prepare_worker(repo, state, run, item, fence):
    """Manual escalation recovery already holds the slice transaction."""
    if not item["ready"]:
        with state.instance_jj_lock(run["instance_id"]):
            timing = _create_workspace(repo, state, run, item, fence, monotonic(), 0)
        item.update(ready=True, workspace_timing=timing)
        leases.save_run(state, run)
    return item["workspace_timing"]


def _create_workspace(repo, state, run, item, fence, started, lock_ms):
    path = validate_worker_directory(state, run, item, create=True)
    graph = _graph(state, run)
    cold_ms = add_ms = 0
    journal = _journal(state, run, create=True)
    directory(graph.parent.parent, create=True)
    directory(graph.parent, create=True)
    if not directory(graph).exists():
        cold = monotonic()
        object_format = g.line(repo, "rev-parse", "--show-object-format")
        _jj(graph.parent, "git", "init", "--colocate", "--object-hash", object_format, str(graph))
        write_json(journal, {"expected_op_id": _operation(graph)})
        cold_ms = (monotonic() - cold) * 1000
    try:
        _check_store(graph, fence)
    except (OSError, ValueError) as exc:
        raise BbxError("worktree", "WORKER_GIT_DENY", str(exc)) from exc
    _require_operation(graph, journal)
    if not path.exists():
        base = item["base_sha"]
        # A damaged draft may have lost its .git pointer before workspace forget.
        if item["generation"] > 1 and any(entry.path == path for entry in g.worktrees(graph)):
            g.git(graph, "worktree", "remove", "--", str(path))
        # A new landing can introduce objects absent from the branch graph.
        g.git(graph, "fetch", "--quiet", "--no-tags", "--no-auto-gc", "--no-write-fetch-head",
              "--", str(repo), f"+{base}:{HEADS_PREFIX}bbx-base")
        _mutate(graph, journal, "--ignore-working-copy", "git", "import")
        adding = monotonic()
        _mutate(graph, journal, "workspace", "add", "--colocate", "-r", base,
                "--name", workspace_name(run, item), str(path))
        add_ms = (monotonic() - adding) * 1000
    inspect_worker(state, run, item, fence)
    if g.head(path) != item["base_sha"]:
        raise BbxError("worktree", "STEP_HEAD_CONFLICT", str(path))
    return {"cold_init_ms": cold_ms, "workspace_add_ms": add_ms, "lock_wait_ms": lock_ms,
            "worker_ready_ms": (monotonic() - started) * 1000}


def _workspace_names(graph):
    return set(_jj(graph, "--ignore-working-copy", "workspace", "list", "-T", 'name ++ "\\n"').splitlines())


def _forget(state, run, item, fence, primary_graph=None):
    graph = _graph(state, run)
    name = workspace_name(run, item)
    # All callers hold the graph lock.
    _check_store(graph, fence)
    journal = _journal(state, run)
    superseded = _superseded(graph, journal, fence, primary_graph)
    if name in _workspace_names(graph):
        args = ("--ignore-working-copy", "workspace", "forget", name)
        if superseded:
            _jj(graph, *args)
        else:
            _mutate(graph, journal, *args)


def rebuild(repo, state, run, item, pending, fence):
    """Archive the previous draft once, including undeclared files, before changing generation."""
    require_version()
    with state.instance_jj_lock(run["instance_id"]):
        return _rebuild(repo, state, run, item, pending, fence)


def _rebuild(repo, state, run, item, pending, fence):
    path = validate_worker_directory(state, run, item)
    if pending["archive"]:
        archive = Path(pending["archive"])
        if archive.parent != path.parent or not archive.name.startswith(".recast-"):
            raise BbxError("recast", "WORKER_PATH_DENY", str(archive))
        if not directory(archive).exists():
            _forget(state, run, item, fence)
            path.rename(archive)
            sync_directory(path.parent)
    else:
        _forget(state, run, item, fence)
    replacement = {**item, "generation": item["generation"] + 1,
                   "base_sha": pending.get("target_tip", item["base_sha"])}
    replacement["workspace_generation"] = replacement["generation"]
    timings = create_worker(repo, state, run, replacement, fence, rebuilding=True)
    return {"generation": replacement["generation"], "workspace_generation": replacement["generation"],
            "workspace_timing": timings}


def _superseded(graph, journal, fence, primary_graph):
    # The caller checks the local store. Only the primary graph may advance its journal.
    if primary_graph is None or not os.path.lexists(primary_graph):
        return False
    _check_store(primary_graph, fence)
    _require_operation(primary_graph, journal, recover=False)
    if not _operation(graph):
        raise BbxError("worktree", "JJ_OP_CONFLICT", str(graph))
    return True


def verify_operation(state, run, fence, primary_graph):
    graph = _graph(state, run)
    journal = _journal(state, run)
    if not _superseded(graph, journal, fence, primary_graph):
        _require_operation(graph, journal, recover=False)


def remove_worker(state, run, item, fence, primary_graph=None):
    path = validate_worker_directory(state, run, item)
    with state.instance_jj_lock(run["instance_id"]):
        _forget(state, run, item, fence, primary_graph)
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
            _require_operation(graph, journal, recover=apply)
        paths = {graph}
        names = {"default"}
        for run in runs:
            for item in run["slices"].values():
                path = validate_worker_directory(state, run, item)
                if path.exists():
                    paths.add(path)
                    names.add(workspace_name(run, item))
        eligible = ((not apply or paths == {graph}) and _workspace_names(graph) == names
                    and {entry.path for entry in g.worktrees(graph)} == paths)
    inventory["graphs"].append({"instance_id": identity, "graph": str(graph), "journal": str(journal),
                                "reclaimable": eligible})
    if apply and eligible:
        if graph.exists():
            rmtree_owned(graph)
            sync_directory(graph.parent)
        if last:
            journal.unlink(missing_ok=True)
            sync_directory(journal.parent)
        inventory["removed_graphs"].append(str(graph))
    return eligible
