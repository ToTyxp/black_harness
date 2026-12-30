"""Reverse inventory of OCC resources. Only the apply pass mutates owned paths."""

from collections import defaultdict
from contextlib import ExitStack, nullcontext
from functools import cache
import os
from pathlib import Path
import re
import stat
from time import time

from contracts.ports.worktree_contract import CONSULT_ARCHIVE_DIR, REVIEW_ARCHIVE_DIR, STATUS_RUNS_LIMIT
from contracts.primitives.atomic_io import rmtree_owned, try_lock_existing
from contracts.primitives.runtime_env import resolve_cache_dir, resolve_canonical_path, sandbox_prefix
from vocab import (
    BbxError, CHILD_WORKTREES_DIR, COLD_ARCHIVE_RETENTION_SEC, DELEGATION_BRANCH_SEP,
    DELEGATION_BRANCHES_SUBDIR, DELEGATION_WORKTREES_DIR, LEASES_SUBDIR, MERGES_SUBDIR, POLICY_LOCK_FILE,
    DELEGATIONS_SUBDIR, RUN_LOCKS_SUBDIR, WORKTREE_ROOT_PREFIX, SLICE_LOCKS_SUBDIR, parse_run_id, parse_slice_id,
)
from vocab.protocol import JJ_LOCKS_SUBDIR, LOCKS_SUBDIR, RUN_NAMES_SUBDIR, WORKSPACE_BINDING_FILE

from . import _candidate_tree as candidate, _delegations, _journals, _landing, _snapshots, _git as g
from . import _legacy_jj_gc as jj, _lease_state as leases, _records
from ._spec import latest, pending_rebase
from ._state import State, directory, pending_landing, read_json, scan, sync_directory, write_json


def _dirs(root, pattern="*"):
    return [p for p in scan(root, pattern) if p.is_dir() and p.resolve() == p]


def _path(out, kind, path, eligible, apply, remove=rmtree_owned):
    out[kind].append({"path": str(path), "reclaimable": eligible})
    if eligible and apply:
        remove(path)
        out["removed_" + kind].append(str(path))


def _cows(out, callback, apply, config_dir):
    root = resolve_cache_dir("bbx-cow")
    candidates = [path for kind in ("bbx-cow", ".staging-cow")
                  for path in _dirs(root, sandbox_prefix(kind, config_dir) + "*")]
    with ExitStack() as locks:
        unlocked = {}
        for path in candidates:
            try:
                entry = path.lstat()
                status = locks.enter_context(try_lock_existing(path / ".cow.lock"))
                if status != "busy" and (not path.name.startswith(".") or time() - entry.st_mtime > 60):
                    unlocked[path] = entry
            except (OSError, ValueError) as exc:
                out["warnings"].append({"path": str(path), "detail": str(exc)})
        live = callback() if callback and unlocked else None
        active = None if live is None else {resolve_canonical_path(cwd) for cwd in live}
        for path in candidates:
            safe = (active is not None and path in unlocked
                    and resolve_canonical_path(path / "work") not in active
                    and resolve_canonical_path(path) not in active
                    and path.exists() and os.path.samestat(unlocked[path], path.lstat()))
            _path(out, "cows", path, safe, apply)


def _reviews(out, sealed_instances, apply):
    cutoff = time() - COLD_ARCHIVE_RETENTION_SEC
    for path in _dirs(resolve_cache_dir(REVIEW_ARCHIVE_DIR), "inst_*"):
        cold = path.name in sealed_instances and path.stat().st_mtime <= cutoff
        if cold:
            cold = all(p.lstat().st_mtime <= cutoff for p in scan(path, recursive=True))
        _path(out, "reviews", path, cold, apply)


def _probes(out, apply):
    cutoff = time() - 3600
    for path in _dirs(resolve_cache_dir("bbx-guard"), "bbx-merge-probe-*"):
        cold = path.stat().st_mtime <= cutoff and all(
            entry.lstat().st_mtime <= cutoff for entry in scan(path, recursive=True))
        _path(out, "probes", path, cold, apply)


def _consults(out, apply):
    root = resolve_cache_dir(CONSULT_ARCHIVE_DIR)
    if root.is_symlink():
        return
    cutoff = time() - COLD_ARCHIVE_RETENTION_SEC
    for path in scan(root, "consult_*"):
        if not path.name.endswith((".md", ".md.partial")):
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                _path(out, "consults", path, info.st_mtime <= cutoff, apply, Path.unlink)
        except FileNotFoundError:
            continue


def _stopped(lease, attempt):
    return lease == "ABORTED" and "owner_pid" not in attempt and bool(attempt.get("ended_at"))


def _stable(item):
    attempt = latest(item) or {}
    lease = item.get("lease", {}).get("state")
    stopped = _stopped(lease, attempt)
    released = lease in ("ABORTED", "ESCALATED", "ABSORBED") and (not attempt or stopped)
    return ((item["ready"] or released) and (attempt.get("state") != "started" or stopped)
            and not (item.get("pending_stage") or pending_rebase(item) or item.get("pending_recast")))


def _locks(state, runs):
    bindings = defaultdict(set)
    sharded = {}
    graph_runs = defaultdict(set)
    for run in runs:
        rid = run["run_id"]
        graph_runs[run["instance_id"]].add(rid)
        for sid in run["slices"]:
            bindings[f"{rid}__{sid}"].add(rid)
            sharded[state.lock_path(rid, sid)] = rid
    # A held slice can outlive the policy transaction that started it.
    busy = set()
    files = []
    names = (RUN_LOCKS_SUBDIR, SLICE_LOCKS_SUBDIR)
    roots = [(name, state.subdir(name), False) for name in (*names, JJ_LOCKS_SUBDIR)]
    roots.extend((name, directory(state.subdir(LOCKS_SUBDIR) / name), True) for name in names)
    for name, root, recursive in roots:
        for path in sorted(scan(root, "*.lock", recursive=recursive)):
            if name == JJ_LOCKS_SUBDIR:
                ids = graph_runs[path.stem]
            elif name == RUN_LOCKS_SUBDIR:
                ids = {path.stem}
            elif path in sharded:
                ids = {sharded[path]}
            else:
                ids = bindings.get(path.stem, {path.stem.partition("__")[0]})
            with try_lock_existing(path) as status:
                if status == "busy":
                    busy.update(ids)
                elif status == "acquired" and path.lstat().st_size == 0:
                    files.append((ids, path))
    return busy, [(ids, path) for ids, path in files if ids.isdisjoint(busy)]


def _pending(state):
    return {r["instance_id"] for p in scan(state.subdir(MERGES_SUBDIR), ".*.pending") if (r := read_json(p))}


def _ownership(repo, state, runs, busy):
    main = g.ref_oid(repo, g.MAIN_REF)
    receipts = {r["instance_id"]: r for r in state.records(MERGES_SUBDIR)}
    if main and len(receipts) > 3:
        reachable = set(g.line(repo, "rev-list", main, "--").splitlines())
        merged = {key: r for key, r in receipts.items() if r["main_after"] in reachable}
    else:
        merged = {key: r for key, r in receipts.items() if main and g.ancestor(repo, r["main_after"], main)}
    active = set(receipts) - merged.keys()
    active.update(_pending(state))
    snapshots = list(_snapshots.branch_snapshots(state))
    targets = {w.branch for w in g.worktrees(repo)}
    targets.update(g.line(repo, "for-each-ref", "--format=%(refname)", "refs/heads/").splitlines())
    active.update(s.instance_id for s in snapshots if s.instance_id not in merged and s.target_ref in targets)
    active.update(run["instance_id"] for run in runs if _protected(run, busy, merged, targets))
    delegations = _records.effective_delegations(state)
    for lease in delegations:
        if lease.state == "ACTIVE":
            active.update((lease.parent_instance_id, lease.child_instance_id))
    return snapshots, active, merged, delegations, (main, receipts)


def _protected(run, busy, merged, targets):
    if run["run_id"] in busy or any(leases.open_in_run(run)):
        return True
    merge = merged.get(run["instance_id"])
    if merge is None:
        return run["target_ref"] in targets or bool(run.get("merged_verified_sha"))
    return (merge["target_ref"] != run["target_ref"] or
            run["run_id"] in merge["run_ids"] and run.get("merged_verified_sha") != merge["verified_sha"])


def _disposed(run, sid, merge):
    if not merge or run["run_id"] not in merge["run_ids"]:
        return True
    if "slice_dispositions" in merge:
        row = merge["slice_dispositions"].get(run["run_id"], {})
        return row.get(sid) in ("engine_landed", "coordinator_resolved")
    return bool(run["landed"] and sid in run["landed"]["slice_heads"])


def _worker(repo, state, run, item, fence, out, eligible, locks, primary_graph):
    wt = jj.validate_worker_directory(state, run, item)
    if not wt.exists():
        return eligible, None
    if eligible and locks is not None:
        sid = parse_slice_id(item["slice_id"])
        locks.enter_context(state.slice_lock(run["run_id"], sid))
    clean = False
    if eligible:
        worker = jj.inspect_worker(state, run, item, fence)
        jj.verify_operation(state, run, fence, primary_graph)
        clean = jj.reclaimable(repo, worker, item)
    out["clones"].append({"wt_real": str(wt), "reclaimable": clean})
    return clean, wt


def _inspect_batch(repo, state, run, fence, out, stable, merge, apply, primary_graph):
    clean = {}
    start = len(out["clones"])
    rid = run["run_id"]
    with ExitStack() as locks:
        try:
            paths = []
            for sid, item in run["slices"].items():
                if item["slice_id"] != parse_slice_id(sid):
                    raise BbxError("gc", "WORKER_PATH_DENY", sid)
                paths.append(jj.validate_worker_directory(state, run, item))
            remove = apply and stable and any(path.exists() for path in paths)
            if remove:
                locks.enter_context(state.run_lock(rid))
                if state.run(rid) != run:
                    raise BbxError("gc", "RUN_CHANGED", rid)
            for sid, item in run["slices"].items():
                eligible = stable and _disposed(run, sid, merge)
                safe, wt = _worker(repo, state, run, item, fence, out, eligible,
                                   locks if remove else None, primary_graph)
                if safe:
                    clean[sid] = wt
            # Keep the inspected workspaces locked through the entire batch decision.
            if primary_graph is not None and len(clean) != len(run["slices"]):
                for row in out["clones"][start:]:
                    row["reclaimable"] = False
                return None
            if remove:
                for sid, wt in clean.items():
                    if wt is not None:
                        jj.remove_worker(repo, state, run, run["slices"][sid], fence, primary_graph)
                        out["removed_clones"].append(str(wt))
        except (OSError, ValueError, BbxError) as exc:
            detail = f"{exc.code}: {exc}" if isinstance(exc, BbxError) else str(exc)
            out["warnings"].append({"run_id": rid, "detail": detail})
            for row in out["clones"][start:]:
                row["reclaimable"] = False
            return None
    return clean


def _aborted_import(repo, run, item, attempt):
    lease = leases.require_owner(run, item, attempt["lease_id"], "ABORTED")
    if (attempt["round_id"] != f"r{len(item['rounds'])}" or attempt["generation"] != lease["generation"]
            or attempt["budget"]["attempt_id"] != lease["attempt_id"] or attempt["spec_version"] != item["spec_version"]
            or attempt["spec"] != item["spec"]):
        raise BbxError("gc", "CANDIDATE_MISMATCH", item["slice_id"])
    return candidate.audit_interrupted_export(repo, run, item, attempt, phase="gc")


def _imported_heads(repo, run, item, ref, disposed, out):
    heads = {item["head_sha"], *candidate.retired_imports(item)}
    attempt = latest(item)
    if (disposed and attempt and attempt["state"] == "started" and attempt.get("pinned_oid")
            and _stopped(item.get("lease", {}).get("state"), attempt)):
        try:
            if g.ref_oid(repo, ref) == attempt["pinned_oid"]:
                heads.add(_aborted_import(repo, run, item, attempt))
        except (BbxError, KeyError, TypeError, ValueError, OSError) as exc:
            out["warnings"].append({"ref": ref, "detail": str(exc)})
    return heads


def _batch(repo, state, run, fence, out, eligible, merge, apply, owners, *, primary_graph=None, owned=True):
    rid = parse_run_id(run["run_id"])
    identity = run["instance_id"]
    stable = eligible and pending_landing(run) is None and all(map(_stable, run["slices"].values()))
    merged_run = merge is not None and rid in merge["run_ids"]
    clean = _inspect_batch(repo, state, run, fence, out, stable, merge, apply and owned, primary_graph)
    if clean is None:
        stable = False
        clean = {}
    cleared = stable and len(clean) == len(run["slices"])
    # A missing legacy workspace can settle a run, but cannot authorize ref deletion.
    disposable = stable and owned
    for sid, item in run["slices"].items():
        disposed = disposable and (sid in clean or (merged_run and _disposed(run, sid, merge)))
        owners[g.staged_ref(rid, sid)] = identity, (item["staged_oid"],), disposed
        ref = g.imported_ref(rid, sid)
        owners[ref] = identity, _imported_heads(repo, run, item, ref, disposed, out), disposed
    owners[_landing.prepared_ref(run)] = identity, (_landing.prepared_oid(run),), disposable and (cleared or bool(merge))
    if owned and cleared and merged_run:
        for path in _dirs(state.workspace_root / rid, ".recast-*"):
            _path(out, "archives", path, True, apply)
    return cleared


def _legacy_absent(state, legacy, run, child):
    """Absence permits accounting only. Never add this root to the deletion inventory."""
    rid = parse_run_id(run["run_id"])
    for path in (legacy.workspace_root / WORKSPACE_BINDING_FILE, child, jj._graph(legacy, run),
                 jj._graph(state, run), jj._journal(state, run), state.workspace_root / rid):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return False
    return not any(scan(directory(legacy.workspace_root / rid)))


def _batch_state(state, run, batches):
    roots = set()
    raw_parents = set()
    for item in run["slices"].values():
        raw = Path(item["wt_real"])
        root = raw.parent.parent
        if root.is_symlink() or root.resolve() != root:
            raise BbxError("gc", "WORKER_PATH_DENY", str(raw))
        roots.add(resolve_canonical_path(root))
        raw_parents.add(root.parent)
    if not roots or roots == {state.workspace_root}:
        return state, True
    root = next(iter(roots))
    key = root.name.removeprefix(WORKTREE_ROOT_PREFIX)
    if (len(roots) != 1 or len(raw_parents) != 1 or root.parent != state.workspace_root.parent
            or key == root.name or not re.fullmatch("[0-9a-f]{16}", key)):
        raise BbxError("gc", "WORKER_PATH_DENY", str(root))
    legacy = next((local for local in batches if local.workspace_root == root), State(state.common, root))
    child = _snapshots.child_path(legacy, run["target_ref"])
    if _legacy_absent(state, legacy, run, child):
        return legacy, False
    g.check_workspace_binding(legacy, key, legacy_child=child, raw_parent=raw_parents.pop())
    return legacy, True


def _collect_graphs(primary, batches, runs, fence, out, eligible, apply):
    identity = runs[0]["instance_id"]
    locations = []
    for state in batches:
        graph = jj._graph(state, runs[0])
        if os.path.lexists(graph):
            locations.append(state)
        if eligible and apply and any(jj.worker_path(state, run["run_id"], sid).exists()
                                      for run in runs for sid in run["slices"]):
            eligible = False
    # Keep the journal owner available until all older graphs are gone.
    locations.sort(key=lambda local: local is primary)
    # With no graph left, the journal alone may remain after interrupted cleanup.
    locations = locations or [primary]
    for index, state in enumerate(locations):
        local = [run for run in runs if run["run_id"] in batches[state]]
        owner = {"instance_id": identity, "slices": {}}
        collected = jj.collect_graph(state, local or [owner], fence, out, eligible=eligible, apply=apply,
                                     primary_graph=jj._graph(primary, owner) if state is not primary else None,
                                     last=index == len(locations) - 1)
        if not collected:
            eligible = False
    return eligible


def _graphs(repo, state, groups, cleared, before, fence, out, apply, batches):
    main = g.ref_oid(repo, g.MAIN_REF)
    receipts = {r["instance_id"]: r for r in state.records(MERGES_SUBDIR)}
    pending = _pending(state)
    current = defaultdict(list)
    for run in leases.runs(state):
        current[run["instance_id"]].append(run)
    changed = set()
    previous_main, previous_receipts = before
    for key, runs in groups.items():
        if (current[key] != runs or key in pending or main != previous_main
                or receipts.get(key) != previous_receipts.get(key)):
            changed.add(key)
        eligible = key in cleared and key not in changed
        try:
            if not _collect_graphs(state, batches, runs, fence, out, eligible, apply):
                cleared.discard(key)
        except (OSError, ValueError, BbxError) as exc:
            cleared.discard(key)
            detail = f"{exc.code}: {exc}" if isinstance(exc, BbxError) else str(exc)
            out["warnings"].append({"instance_id": key, "detail": detail})
    return changed


def _refs(repo, owners, selected, deputies, out, apply):
    counts = out["orphan_ref_buckets"]
    reachable = None
    rows = g.line(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(objectname)", "refs/bbx/")
    for row in rows.splitlines():
        ref, symbolic, oid = row.split("\0")
        if ref in owners:
            key, expected, disposed = owners[ref]
            if selected and key not in selected:
                continue
            bucket = "disposed" if disposed and oid in expected else "active"
        elif selected:
            continue
        else:
            if reachable is None:
                reachable = set(g.line(repo, "rev-list", "--branches", "--tags").splitlines())
            bucket = "orphan_reachable" if oid in reachable else "orphan_unreachable"
        if symbolic or (ref.startswith("refs/bbx/drafts/") and oid in deputies):
            bucket = "active"
        counts[bucket] += 1
        remove = bucket != "active"
        out["refs"].append(dict(ref=ref, oid=oid, bucket=bucket, reclaimable=remove))
        if remove and apply:
            g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)
            out["removed_refs"].append(ref)


def _unbound_deputies(repo, snapshots, active):
    # An active parent may still own a reserved branch whose registration is incomplete.
    parents = {s.target_ref for s in snapshots if s.instance_id in active}
    registered = {s.target_ref for s in snapshots}
    return {w.branch for w in g.worktrees(repo) if w.branch not in registered
            and w.branch.partition(DELEGATION_BRANCH_SEP)[0] in parents}


def _children(repo, state, snapshots, deputies, out, apply):
    root = state.workspace_root / CHILD_WORKTREES_DIR
    parents = (root, root / DELEGATION_WORKTREES_DIR)
    reserved = {_snapshots.child_path(state, s.target_ref) for s in snapshots}
    for entry in g.worktrees(repo):
        path = entry.path
        if entry.branch in deputies or path.parent not in parents or path in reserved or path == repo or entry.locked:
            continue
        safe = not path.exists()
        if path.is_dir() and path.resolve() == path:
            head = g.head(path)
            anchored = bool(g.line(repo, "for-each-ref", "--count=1", "--contains", head,
                                   "refs/heads/", "refs/tags/"))
            safe = anchored and g.clean(path, expected=head) and not g.output(
                path, "ls-files", "--others", "-z")
        _path(out, "children", path, safe, apply,
              lambda p: g.git(repo, "worktree", "remove", "--", str(p)))


def _residue(state, runs, settled, files, selected, active, out, apply):
    known = {run["run_id"] for run in runs}
    for ids, path in files:
        if (ids and ids <= settled) or (not selected and ids.isdisjoint(known) and
                                        (path.parent.name != JJ_LOCKS_SUBDIR or path.stem not in active)):
            with try_lock_existing(path) as status:
                if status == "acquired" and path.lstat().st_size == 0:
                    _path(out, "locks", path, True, apply, Path.unlink)
    _indexes(state, runs, settled, selected, out, apply)
    _directories(state, known, settled, selected, active, out, apply)


def _indexes(state, runs, settled, selected, out, apply):
    live = {f"{row.run_id}+{row.slice_id}.json" for run in runs for row in leases.open_in_run(run)}
    for path in scan(state.subdir(LEASES_SUBDIR), "*.json"):
        if path.name not in live and (not selected or path.name.partition("+")[0] in settled):
            _path(out, "leases", path, path.is_file() and not path.is_symlink(), apply, Path.unlink)


def _directories(state, known, settled, selected, active, out, apply):
    for path in _dirs(state.workspace_root):
        if path.name in settled or (not selected and path.name not in known
                                    and path.name != CHILD_WORKTREES_DIR and not path.name.startswith(".")):
            if not any(path.iterdir()):
                _path(out, "directories", path, True, apply, Path.rmdir)
    for path in _dirs(state.workspace_root / ".branches", "inst_*"):
        if path.name not in active and (not selected or path.name in selected) and not any(path.iterdir()):
            _path(out, "directories", path, True, apply, Path.rmdir)


def _orphan_graphs(state, known, active, fence, out, apply):
    for path in _dirs(state.workspace_root / ".branches", "inst_*"):
        if path.name in active or path.name in known:
            continue
        graph = path / "branch_jj"
        if graph.is_dir() and not graph.is_symlink() and not any(graph.iterdir()):
            if apply:
                with state.instance_jj_lock(path.name):
                    _path(out, "directories", graph, True, apply, Path.rmdir)
            else:
                _path(out, "directories", graph, True, apply, Path.rmdir)
        # Even without run records, require the journal and verify no linked workspaces remain.
        owner = {"instance_id": path.name, "slices": {}}
        try:
            jj.collect_graph(state, [owner], fence, out, eligible=True, apply=apply)
        except (OSError, ValueError, BbxError) as exc:
            detail = f"{exc.code}: {exc}" if isinstance(exc, BbxError) else str(exc)
            out["warnings"].append({"instance_id": path.name, "detail": detail})


def _retain_changed(groups, changed, settled, owners):
    # The graph recheck also vetoes ref and lock deletion for a changed instance.
    for key in changed:
        settled.difference_update(r["run_id"] for r in groups[key])
    for ref, (key, expected, _) in owners.items():
        if key in changed:
            owners[ref] = key, expected, False


def _empty_legacy(state, runs, settled, out, apply):
    root = state.workspace_root
    branches = directory(root / ".branches")
    paths = [root / rid for rid in runs if rid in settled]
    paths.extend(branches / key for key in sorted(set(runs.values())) if key.startswith("inst_")
                 and Path(key).name == key)
    children = directory(root / CHILD_WORKTREES_DIR)
    delegations = directory(children / DELEGATION_WORKTREES_DIR)
    for path in (*paths, branches, delegations, children, root):
        if path.resolve() == path and path.is_dir() and not any(path.iterdir()):
            _path(out, "directories", path, True, apply, Path.rmdir)


def _move_cold(state, name, key):
    source = state.subdir(name) / f"{key}.json"
    dest = state.archive(name, create=True) / source.name
    source.replace(dest)
    sync_directory(dest.parent)
    sync_directory(source.parent)


def _archive_run(state, run):
    rid = run["run_id"]
    with state.run_lock(rid), ExitStack() as locks:
        for sid in sorted(run["slices"]):
            locks.enter_context(state.slice_lock(rid, sid))
        if state.run(rid) != run or any(leases.open_in_run(run)):
            return
        if any(item.get("lease", {}).get("state") == "ESCALATED" and not item.get("reported")
               for item in run["slices"].values()):
            return
        if request := run.get("request"):
            state.index_request(request)
        path = state.archive(RUN_NAMES_SUBDIR, create=True) / f"{rid.casefold()}.json"
        record = read_json(path)
        if record is None:
            write_json(path, {"run_id": rid})
        elif record.get("run_id") != rid:
            raise BbxError("gc", "RUN_ID_CASE_CONFLICT", rid)
        _move_cold(state, RUN_LOCKS_SUBDIR, rid)


def _archive_bindings(state, snapshots, settled):
    # Retain the canonical name for rollback readers and their GC. A hard link
    # pins the immutable version without introducing another snapshot writer.
    root = state.subdir(DELEGATION_BRANCHES_SUBDIR)
    archive = state.archive(DELEGATION_BRANCHES_SUBDIR)
    for path in scan(archive, "*.json"):
        if not _records.archived_binding(root / path.name, path):
            path.unlink()
            sync_directory(archive)
    for snapshot in snapshots:
        if snapshot.merged_verified_sha and snapshot.contract.delegation_id in settled:
            source = _records.instance_path(state, snapshot.target_ref)
            dest = state.archive(DELEGATION_BRANCHES_SUBDIR, create=True) / source.name
            if not _records.archived_binding(source, dest):
                os.link(source, dest, follow_symlinks=False)
                sync_directory(dest.parent)


def _archive(state, eligible, sealed, delegations, snapshots):
    hot = sorted(state.iter_records_with_mtime(RUN_LOCKS_SUBDIR),
                 key=lambda row: (row[0], row[1]["run_id"]), reverse=True)
    for _, run in hot[STATUS_RUNS_LIMIT:]:
        if run["instance_id"] in eligible:
            _archive_run(state, run)
    settled = set()
    for lease in delegations:
        if lease.state == "ACTIVE" or lease.parent_instance_id not in sealed or lease.child_instance_id not in sealed:
            continue
        if _records.delegation_path(state, lease.delegation_id).parent == state.subdir(DELEGATIONS_SUBDIR):
            _move_cold(state, DELEGATIONS_SUBDIR, lease.delegation_id)
        settled.add(lease.delegation_id)
    _archive_bindings(state, snapshots, settled)


def _keep_delegation(lease, parent_active):
    # Takeover resolves the frozen draft through its original child binding.
    return (lease.state == "ACTIVE" or lease.state == "ESCALATED" and not lease.takeover_oid
            and parent_active(lease.parent_instance_id))


def _inventory(repo, state, runs, busy, files, fence, selected, out, apply):
    snapshots, active, merged, delegations, before = _ownership(repo, state, runs, busy)
    if selected:
        # A sealed trunk may no longer have a branch snapshot on cleanup replay.
        parents = selected.intersection(merged)
        selected.update(key for key, row in merged.items() if row.get("parent_instance_id") in parents)
    owners = {}
    for pending in scan(state.subdir(MERGES_SUBDIR), ".*.pending"):
        record = read_json(pending)
        if record:
            path = _journals.receipt_path(pending)
            owners[_journals.pending_merge_ref(path)] = record["instance_id"], (record["main_after"],), False
    for lease in delegations:
        keep = _keep_delegation(lease, active.__contains__)
        owners[_delegations.draft_ref(lease)] = lease.child_instance_id, (lease.frozen_draft_sha,), not keep
    groups = defaultdict(list)
    settled = set()
    batches = {state: {}}
    for run in runs:
        key = run["instance_id"]
        if selected and key not in selected:
            continue
        groups[key].append(run)
        eligible = key not in active
        try:
            local, owned = _batch_state(state, run, batches)
            if owned:
                batches.setdefault(local, {})[run["run_id"]] = key
        except (OSError, ValueError, BbxError) as exc:
            out["warnings"].append({"run_id": run["run_id"], "detail": str(exc)})
            local, eligible, owned = state, False, False
        if _batch(repo, local, run, fence, out, eligible, merged.get(key), apply, owners,
                  primary_graph=jj._graph(state, run) if local is not state else None, owned=owned):
            settled.add(run["run_id"])
    cleared = {key for key, group in groups.items() if all(r["run_id"] in settled for r in group)}
    changed = _graphs(repo, state, groups, cleared, before, fence, out, apply, batches)
    _retain_changed(groups, changed, settled, owners)
    deputies = _unbound_deputies(repo, snapshots, active)
    _refs(repo, owners, selected, {g.ref_oid(repo, name) for name in deputies}, out, apply)
    if not selected:
        out["sealed_instances"] = sorted(merged.keys() - active - changed)
        # Relay mirrors span branches, including checkouts already removed by cleanup.
        history = {str(_snapshots.child_path(state, row["target_ref"])) for row in merged.values()}
        history.update(run["child_wt"] for run in runs)
        out["historical_worktrees"] = sorted(history)
        _orphan_graphs(state, groups, active, fence, out, apply)
        _children(repo, state, snapshots, deputies, out, apply)
        _reviews(out, set(out["sealed_instances"]), apply)
    for local, records in batches.items():
        if local is not state:
            _empty_legacy(local, records, settled, out, apply)
    if apply and not selected:
        retained = {owners[row["ref"]][0] for row in out["refs"]
                    if row["ref"] in owners and not row["reclaimable"]}
        sealed = set(out["sealed_instances"])
        _archive(state, cleared.intersection(sealed) - retained, sealed, delegations, snapshots)
    _residue(state, runs, settled, files, selected, active, out, apply)


def _branches(repo, state, out, apply):
    # Leave interrupted merges and published delegation leases to their recovery owners.
    pending_targets = set()
    pending = list(scan(state.subdir(MERGES_SUBDIR), ".*.pending"))
    with state.policy_lock() if apply and pending else nullcontext():
        for path in pending:
            if record := read_json(path):
                dest = record.get("dest_ref", g.MAIN_REF)
                if apply and _journals.discard_stale(repo, path, record, g.ref_oid(repo, dest)):
                    continue
                pending_targets.update((record["target_ref"], dest))
    if apply:
        for path in scan(state.subdir(DELEGATION_BRANCHES_SUBDIR), "*.pending"):
            row = read_json(path)
            if row and _records.delegation_path(state, row["delegation_id"]).exists():
                out["warnings"].append({"path": str(path), "detail": "Pending delegation registration"})
                return

    def active_instances():
        runs = leases.runs(state)
        busy, _ = _locks(state, runs)
        _, active, _, _, _ = _ownership(repo, state, runs, busy)
        return active

    discovered = cache(active_instances)

    def keep_delegation(lease, *, recheck):
        # Only discovery shares a scan. Deletion requires fresh ownership under the policy lock.
        scan_active = active_instances if recheck else discovered
        return _keep_delegation(lease, lambda identity: identity in scan_active())

    _journals.collect_branch_snapshots(repo, state, out, apply=apply, pending_targets=pending_targets,
                                       keep_delegation=keep_delegation)


def collect(repo, fence, callback, apply, instance_ids, config_dir):
    repo, state = g.repository(repo, config_dir=config_dir)
    kinds = ("clones", "graphs", "refs", "branches", "children", "directories", "locks",
             "leases", "archives", "cows", "reviews", "consults", "probes")
    out = {prefix + kind: [] for kind in kinds for prefix in ("", "removed_")}
    out["sealed_instances"] = []
    out["historical_worktrees"] = []
    out["warnings"] = []
    out["orphan_ref_buckets"] = dict(active=0, disposed=0, orphan_reachable=0, orphan_unreachable=0)
    directory(state.root)
    directory(state.workspace_root)
    if not instance_ids and apply:
        _branches(repo, state, out, apply)
    with ExitStack() as stack:
        lock = state.policy_lock() if apply else try_lock_existing(state.root / POLICY_LOCK_FILE)
        if stack.enter_context(lock) == "busy":
            out["warnings"].append({"detail": "Policy lock busy"})
            return out
        runs = leases.runs(state)
        busy, files = _locks(state, runs)
        if not apply:
            stack.close()
            if not instance_ids:
                _branches(repo, state, out, apply)
        _inventory(repo, state, runs, busy, files, fence, set(instance_ids), out, apply)
    if not instance_ids:
        _cows(out, callback, apply, config_dir)
        _consults(out, apply)
        _probes(out, apply)
    return out
