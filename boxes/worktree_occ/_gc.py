"""Reverse inventory of OCC resources. Only the apply pass mutates owned paths."""

from collections import defaultdict
from contextlib import ExitStack
import os
from pathlib import Path
import stat
from time import time

from contracts.ports.worktree_contract import CONSULT_ARCHIVE_DIR, REVIEW_ARCHIVE_DIR
from contracts.primitives.atomic_io import rmtree_owned, try_lock_existing
from contracts.primitives.runtime_env import resolve_cache_dir, resolve_canonical_path, sandbox_prefix
from vocab import (
    BbxError, CHILD_WORKTREES_DIR, COLD_ARCHIVE_RETENTION_SEC, DELEGATIONS_SUBDIR, DELEGATION_BRANCH_SEP,
    DELEGATION_BRANCHES_SUBDIR, DELEGATION_WORKTREES_DIR, LEASES_SUBDIR, MERGES_SUBDIR, POLICY_LOCK_FILE,
    RUN_LOCKS_SUBDIR, SLICE_LOCKS_SUBDIR, parse_run_id, parse_slice_id,
)

from . import _candidate_tree, _delegations, _delivery as delivery, _git as g
from . import _jj_backend as jj, _lease_state as leases, _records
from ._spec import latest
from ._state import directory, read_json


def _dirs(root, pattern="*"):
    return [p for p in root.glob(pattern) if p.is_dir() and p.resolve() == p]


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


def _reviews(out, active, apply):
    cutoff = time() - COLD_ARCHIVE_RETENTION_SEC
    for path in _dirs(resolve_cache_dir(REVIEW_ARCHIVE_DIR), "inst_*"):
        cold = path.name not in active and path.stat().st_mtime <= cutoff
        if cold:
            cold = all(p.lstat().st_mtime <= cutoff for p in path.rglob("*"))
        _path(out, "reviews", path, cold, apply)


def _consults(out, apply):
    root = resolve_cache_dir(CONSULT_ARCHIVE_DIR)
    if root.is_symlink():
        return
    cutoff = time() - COLD_ARCHIVE_RETENTION_SEC
    for path in root.glob("consult_*"):
        if not path.name.endswith((".md", ".md.partial")):
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                _path(out, "consults", path, info.st_mtime <= cutoff, apply, Path.unlink)
        except FileNotFoundError:
            continue


def _stable(item):
    return (item["ready"] and (latest(item) or {}).get("state") != "started"
            and not any(item.get(key) for key in ("pending_stage", "pending_rebase", "pending_recast")))


def _locks(state, runs):
    bindings = {f"{run['run_id']}__{sid}": run["run_id"] for run in runs for sid in run["slices"]}
    # A held slice can outlive the policy transaction that started it.
    busy = set()
    files = []
    for name in (RUN_LOCKS_SUBDIR, SLICE_LOCKS_SUBDIR):
        for path in sorted(state.subdir(name).glob("*.lock")):
            run_id = path.stem if name == RUN_LOCKS_SUBDIR else bindings.get(path.stem, path.stem.partition("__")[0])
            if run_id in busy:
                continue
            with try_lock_existing(path) as status:
                if status == "busy":
                    busy.add(run_id)
                elif status == "acquired" and path.lstat().st_size == 0:
                    files.append((run_id, path))
    return busy, [(rid, path) for rid, path in files if rid not in busy]


def _pending(state):
    return {r["instance_id"] for p in state.subdir(MERGES_SUBDIR).glob(".*.pending") if (r := read_json(p))}


def _ownership(repo, state, runs, busy):
    main = g.ref_oid(repo, g.MAIN_REF)
    receipts = {r["instance_id"]: r for r in state.records(MERGES_SUBDIR)}
    merged = {key: r for key, r in receipts.items() if main and g.ancestor(repo, r["main_after"], main)}
    active = set(receipts) - merged.keys()
    active.update(_pending(state))
    snapshots = list(delivery.branch_snapshots(state))
    targets = {w.branch for w in g.worktrees(repo)}
    targets.update(g.line(repo, "for-each-ref", "--format=%(refname)", "refs/heads/").splitlines())
    active.update(s.instance_id for s in snapshots if s.instance_id not in merged and s.target_ref in targets)
    active.update(run["instance_id"] for run in runs if _protected(run, busy, merged, targets))
    delegations = [_records.decode(r) for r in state.records(DELEGATIONS_SUBDIR)]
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


def _worker(repo, state, run, item, fence, out, eligible, apply):
    wt = jj.validate_worker_directory(state, run, item)
    if not wt.exists():
        return eligible
    with ExitStack() as locks:
        if eligible and apply:
            rid, sid = parse_run_id(run["run_id"]), parse_slice_id(item["slice_id"])
            locks.enter_context(state.run_lock(rid))
            locks.enter_context(state.slice_lock(rid, sid))
            if state.run(rid) != run:
                raise BbxError("gc", "RUN_CHANGED", rid)
        clean = eligible and _candidate_tree.reclaimable(repo, jj.inspect_worker(state, run, item, fence), item)
        if clean and apply:
            jj.remove_worker(state, run, item, fence)
    out["clones"].append({"wt_real": str(wt), "reclaimable": clean})
    if clean and apply:
        out["removed_clones"].append(str(wt))
    return clean


def _imported_heads(item):
    heads = {item["head_sha"]}
    heads.update(row["previous_head_sha"] for row in item.get("recasts", ())
                 if row.get("previous_head_source") == "imported_ref")
    return heads


def _batch(repo, state, run, fence, out, eligible, merge, apply, owners):
    rid = parse_run_id(run["run_id"])
    identity = run["instance_id"]
    stable = eligible and not run["pending_landing"] and all(map(_stable, run["slices"].values()))
    merged_run = merge is not None and rid in merge["run_ids"]
    cleared = stable
    for sid, item in run["slices"].items():
        ready = stable and _disposed(run, sid, merge)
        try:
            clean = _worker(repo, state, run, item, fence, out, ready, apply)
        except (OSError, ValueError, BbxError) as exc:
            out["warnings"].append({"slice_id": sid, "detail": str(exc)})
            clean = False
        cleared &= clean
        disposed = clean or (ready and merged_run)
        owners[g.staged_ref(rid, sid)] = identity, (item["staged_oid"],), disposed
        owners[g.imported_ref(rid, sid)] = identity, _imported_heads(item), disposed
    owners[delivery.prepared_ref(run)] = identity, (delivery.prepared_oid(run),), stable and (cleared or bool(merge))
    if stable and merged_run:
        for path in _dirs(state.workspace_root / rid, ".recast-*"):
            _path(out, "archives", path, True, apply)
    return cleared


def _graphs(repo, state, groups, cleared, before, fence, out, apply):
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
            jj.collect_graph(state, runs, fence, out, eligible=eligible, apply=apply)
        except (OSError, ValueError, BbxError) as exc:
            out["warnings"].append({"instance_id": key, "detail": str(exc)})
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
    reserved = {delivery.child_path(state, s.target_ref) for s in snapshots}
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
    for rid, path in files:
        if rid in settled or (not selected and rid not in known):
            with try_lock_existing(path) as status:
                if status == "acquired" and path.lstat().st_size == 0:
                    _path(out, "locks", path, True, apply, Path.unlink)
    _indexes(state, runs, settled, selected, out, apply)
    _directories(state, known, settled, selected, active, out, apply)


def _indexes(state, runs, settled, selected, out, apply):
    live = {f"{row.run_id}+{row.slice_id}.json" for run in runs for row in leases.open_in_run(run)}
    for path in state.subdir(LEASES_SUBDIR).glob("*.json"):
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
            _path(out, "directories", graph, True, apply, Path.rmdir)
        # Even without run records, require the journal and verify no linked workspaces remain.
        owner = {"instance_id": path.name, "slices": {}}
        try:
            jj.collect_graph(state, [owner], fence, out, eligible=True, apply=apply)
        except (OSError, ValueError, BbxError) as exc:
            out["warnings"].append({"instance_id": path.name, "detail": str(exc)})


def _retain_changed(groups, changed, settled, owners):
    # The graph recheck also vetoes ref and lock deletion for a changed instance.
    for key in changed:
        settled.difference_update(r["run_id"] for r in groups[key])
    for ref, (key, expected, _) in owners.items():
        if key in changed:
            owners[ref] = key, expected, False


def _inventory(repo, state, runs, busy, files, fence, selected, out, apply):
    snapshots, active, merged, delegations, before = _ownership(repo, state, runs, busy)
    if selected:
        # A sealed trunk may no longer have a branch snapshot on cleanup replay.
        parents = selected.intersection(merged)
        selected.update(key for key, row in merged.items() if row.get("parent_instance_id") in parents)
    owners = {}
    for lease in delegations:
        keep = (lease.state == "ACTIVE" or lease.state == "ESCALATED" and not lease.takeover_oid
                and lease.parent_instance_id in active)
        owners[_delegations.draft_ref(lease)] = lease.child_instance_id, (lease.frozen_draft_sha,), not keep
    groups = defaultdict(list)
    settled = set()
    for run in runs:
        key = run["instance_id"]
        if selected and key not in selected:
            continue
        groups[key].append(run)
        if _batch(repo, state, run, fence, out, key not in active, merged.get(key), apply, owners):
            settled.add(run["run_id"])
    cleared = {key for key, group in groups.items() if all(r["run_id"] in settled for r in group)}
    changed = _graphs(repo, state, groups, cleared, before, fence, out, apply)
    _retain_changed(groups, changed, settled, owners)
    deputies = _unbound_deputies(repo, snapshots, active)
    _refs(repo, owners, selected, {g.ref_oid(repo, name) for name in deputies}, out, apply)
    if not selected:
        out["sealed_instances"] = sorted(merged.keys() - active - changed)
        # Relay mirrors span branches, including checkouts already removed by cleanup.
        history = {str(delivery.child_path(state, row["target_ref"])) for row in merged.values()}
        history.update(run["child_wt"] for run in runs)
        out["historical_worktrees"] = sorted(history)
        _orphan_graphs(state, groups, active, fence, out, apply)
        _children(repo, state, snapshots, deputies, out, apply)
        _reviews(out, active, apply)
    _residue(state, runs, settled, files, selected, active, out, apply)


def _branches(repo, state, out, apply):
    # Leave interrupted merges and published delegation leases to their recovery owners.
    if _pending(state):
        return
    if apply:
        for path in state.subdir(DELEGATION_BRANCHES_SUBDIR).glob("*.pending"):
            row = read_json(path)
            if row and _records.delegation_path(state, row["delegation_id"]).exists():
                out["warnings"].append({"path": str(path), "detail": "Pending delegation registration"})
                return
    delivery.collect_branch_snapshots(repo, state, out, apply=apply)


def collect(repo, fence, callback, apply, instance_ids, config_dir):
    repo, state = g.repository(repo)
    kinds = ("clones", "graphs", "refs", "branches", "children", "directories", "locks",
             "leases", "archives", "cows", "reviews", "consults")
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
    return out
