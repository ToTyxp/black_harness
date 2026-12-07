"""Branch instances, replay preparation and recoverable reference publication."""

from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
from uuid import uuid4

from vocab import BbxError, CHILD_WORKTREES_DIR, parse_branch_ref, parse_commit_oid

from . import _git as g
from ._clones import chain, changes, check_tree
from ._state import directory, read_json, sync_directory, write_json
from .hooks.rules import check_changes, fold


def child_ref(branch):
    if isinstance(branch, str) and "/" not in branch and branch.casefold() != "main" and branch != "HEAD":
        branch = f"feat/{branch}"
    target = parse_branch_ref(branch, phase="child")
    if not target.startswith("refs/heads/feat/"):
        raise BbxError("child", "BAD_CHILD_BRANCH", "Child branches use feat/*")
    return target


def diff_summary(repo, base_sha, head_sha):
    if base_sha == head_sha:
        return {"changed_files": [], "diff_stat": ""}
    names = g.output(repo, "diff", "--no-ext-diff", "--name-only", "-z", base_sha, head_sha, "--")
    stat = g.line(repo, "diff", "--no-ext-diff", "--stat", base_sha, head_sha, "--")
    return {"changed_files": [os.fsdecode(path) for path in names.removesuffix(b"\0").split(b"\0") if path],
            "diff_stat": stat}


def _instance_path(state, target, *, create=False):
    key = sha256(os.fsencode(target)).hexdigest()[:24]
    return state.subdir("instances", create=create) / f"{key}.json"


def instance(state, target):
    record = read_json(_instance_path(state, target))
    return record["instance_id"] if record is not None else None


def _child_path(state, target):
    key = sha256(os.fsencode(target)).hexdigest()[:16]
    stem = target.rsplit("/", 1)[-1][:48]
    return state.workspace_root / CHILD_WORKTREES_DIR / f"{stem}-{key}"


def child(repo, state, target):
    path = _child_path(state, target)
    short = target.removeprefix("refs/heads/")
    with state.policy_lock():
        current = g.ref_oid(repo, target)
        directories = [current_path for current_path, ref in g.worktrees(repo) if ref == target]
        if directories and (directories != [path] or not path.is_dir() or path.resolve() != path):
            raise BbxError("child", "CHILD_PATH_OCCUPIED", target)
        if directories and current is None:
            raise BbxError("child", "TARGET_BRANCH_MISSING", target)
        if not directories:
            directory(state.workspace_root, create=True)
            directory(path.parent, create=True)
            if os.path.lexists(path):
                raise BbxError("child", "CHILD_PATH_OCCUPIED", str(path))
            if current is None:
                _instance_path(state, target).unlink(missing_ok=True)
                g.git(repo, "worktree", "add", "--quiet", "-b", short, "--", str(path), g.MAIN_REF)
            else:
                g.git(repo, "worktree", "add", "--quiet", "--", str(path), short)
            current = g.ref_oid(repo, target)
        identity = instance(state, target)
        if identity is None:
            identity = f"inst_{uuid4().hex}"
            write_json(_instance_path(state, target, create=True), {"target_ref": target, "instance_id": identity})
        return str(path), short, target, current, identity


def _check_instance(state, target, expected):
    if instance(state, target) != expected:
        raise BbxError("land", "BRANCH_INSTANCE_MISMATCH", target)


def _path_group(used, paths):
    files = {fold(path): path for path in paths}
    dirs = {fold(str(parent)): str(parent) for path in paths
            for parent in Path(path).parents if parent != Path(".")}
    for key, path in files.items():
        if key in used and used[key][0] == "directory":
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    for key, path in dirs.items():
        if key in used and used[key] != ("directory", path):
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    used.update((key, ("directory", path)) for key, path in dirs.items())
    used.update((key, ("file", path)) for key, path in files.items())


def _replay(repo, tip, parent, commit, scope):
    if tip == parent:
        tree = g.line(repo, "rev-parse", f"{commit}^{{tree}}")
    else:
        merged = g.git(repo, "-c", "merge.renormalize=false", "merge-tree", "--write-tree", "--no-messages",
                       f"--merge-base={parent}", tip, commit, check=False)
        if merged.returncode == 1:
            raise BbxError("land", "BATCH_CONFLICT", os.fsdecode(merged.stderr).strip() or
                           f"Replay of {commit} conflicts with {tip}")
        if merged.returncode:
            raise BbxError("git", "GIT_FAILED", os.fsdecode(merged.stderr).strip() or "merge-tree",
                           exit_code=merged.returncode)
        tree = os.fsdecode(merged.stdout).splitlines()[0]
    try:
        check_changes(changes(repo, tip, tree), scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs))
        check_tree(repo, tree)
    except ValueError as exc:
        raise BbxError("land", "GIT_FENCE_DENY", str(exc)) from exc
    if tip == parent:
        return commit
    raw = g.output(repo, "cat-file", "commit", commit)
    headers, _, message = raw.partition(b"\n\n")
    fields = dict(row.split(b" ", 1) for row in headers.splitlines() if not row.startswith(b" "))
    author, ident = fields[b"author"].rsplit(b" <", 1)
    email, date = ident.rsplit(b"> ", 1)
    env = {"GIT_AUTHOR_NAME": os.fsdecode(author), "GIT_AUTHOR_EMAIL": os.fsdecode(email),
           "GIT_AUTHOR_DATE": os.fsdecode(date), "GIT_COMMITTER_NAME": g.IDENTITY_CONFIG["user.name"],
           "GIT_COMMITTER_EMAIL": g.IDENTITY_CONFIG["user.email"],
           "GIT_COMMITTER_DATE": os.fsdecode(fields[b"committer"].rsplit(b"> ", 1)[1])}
    encoding = os.fsdecode(fields.get(b"encoding", b"UTF-8"))
    return g.line(repo, "-c", f"i18n.commitEncoding={encoding}", "commit-tree",
                  "--no-gpg-sign", tree, "-p", tip, input=message, env=env)


def _round_chain(repo, run, sid):
    item = run["slices"][sid]
    pinned = item["staged_oid"]
    round_id = item["staged_round_id"]
    attempt = next((row for row in item["rounds"] if row["round_id"] == round_id), None)
    if attempt is None:
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid)
    base = attempt.get("base_sha") or item.get("base_sha") or run["base_sha"]
    commits = chain(repo, base, pinned)
    if not commits or commits != attempt["full_commits"]:
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid)
    return list(zip([base, *commits], commits)), attempt["spec"]["scope"]


def _prepare(repo, run, current, *, handoff):
    base = run["base_sha"]
    prior = run.get("partial_landed") or {}
    if not g.ancestor(repo, prior.get("landed_oid", base), current):
        raise BbxError("land", "BATCH_CONFLICT", "Target no longer contains the batch base or prior landing")
    heads = dict(prior.get("slice_heads", {}))
    commit_map = list(prior.get("commit_map", []))
    pending = [sid for sid in run["planned_slices"] if sid not in heads and (
        not run["slices"][sid]["staged_oid"] or run["slices"][sid].get("pending_rebase")
        or run["slices"][sid].get("pending_race")
    )]
    if pending and not handoff:
        raise BbxError("land", "SLICES_NOT_STAGED", ", ".join(pending))
    used, slice_paths, checks, conflicts = {}, set(), [], []
    shared = set(prior.get("shared_paths_merged", []))
    _path_group(used, {path for path, _, _ in changes(repo, base, current)})
    for row in commit_map:
        for path, _, _ in changes(repo, row["landed_oid"] + "^", row["landed_oid"]):
            slice_paths.add(fold(path))
    tip = current
    for sid in run["planned_slices"]:
        if sid in heads or sid in pending:
            continue
        pinned = run["slices"][sid]["staged_oid"]
        ref = g.staged_ref(run["run_id"], sid)
        if g.ref_oid(repo, ref) != pinned:
            raise BbxError("land", "STAGE_SHA_MISMATCH", ref)
        history, scope = _round_chain(repo, run, sid)
        paths = {path for parent, commit in history for path, _, _ in changes(repo, parent, commit)}
        candidate, mapping, candidate_paths = tip, [], dict(used)
        try:
            _path_group(candidate_paths, paths)
            for parent, commit in history:
                candidate = _replay(repo, candidate, parent, commit, scope)
                mapping.append({"slice_id": sid, "source_oid": commit, "landed_oid": candidate})
        except BbxError as exc:
            if not handoff or exc.code != "BATCH_CONFLICT":
                raise
            conflicts.append(sid)
            continue
        # Publish the candidate's paths and commit mapping only when the entire slice replays.
        tip, used = candidate, candidate_paths
        heads[sid] = tip
        commit_map.extend(mapping)
        checks.append([ref, pinned])
        shared.update(path for path in paths if fold(path) in slice_paths)
        slice_paths.update(map(fold, paths))
    partial = bool(pending or conflicts)
    advanced = tip != current
    return {"target_ref": run["target_ref"], "current_tip": current, "landed_oid": tip if advanced else None,
            "mode": "handoff" if handoff else "full", "commit_map": commit_map, "slice_heads": heads,
            "shared_paths_merged": sorted(shared), "partial": partial, "advanced": advanced,
            "pending_slices": pending, "conflicted_slices": conflicts, "staged_checks": checks}


def prepared_ref(run):
    return f"{g.REF_ROOT}/prepared/{run['run_id']}"


def prepared_oid(run):
    last = run["landed"] or run.get("partial_landed") or {}
    return run.get("prepared_oid") or last.get("landed_oid")


def _clear_prepared(repo, run):
    ref, oid = prepared_ref(run), prepared_oid(run)
    if oid and g.ref_oid(repo, ref) == oid:
        g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)


def _finish_landing(repo, state, run, prepared):
    if prepared.get("partial"):
        run["partial_landed"] = prepared
    else:
        run.update(landed=prepared, partial_landed=None)
    run["pending_landing"] = None
    state.save_run(run)
    _clear_prepared(repo, run)


def land(repo, state, run_id, *, handoff=False):
    with state.run_lock(run_id):
        run = state.run(run_id)
        if run["landed"] is not None:
            _clear_prepared(repo, run)
            return run["landed"]
        if run.get("merged_verified_sha"):
            raise BbxError("land", "RUN_CLOSED", run_id)
        target = run["target_ref"]
        prepared = run["pending_landing"]
        if prepared:
            handoff = prepared.get("mode") == "handoff"
        for _ in range(3):
            _check_instance(state, target, run["instance_id"])
            current = g.ref_oid(repo, target)
            if current is None:
                raise BbxError("land", "TARGET_BRANCH_MISSING", target)
            with state.policy_lock():
                _check_instance(state, target, run["instance_id"])
                if g.ref_oid(repo, target) != current:
                    continue
                if prepared and g.ancestor(repo, prepared["landed_oid"], current):
                    _finish_landing(repo, state, run, prepared)
                    return prepared
            recovering = prepared is not None and prepared["current_tip"] == current
            if not recovering:
                prepared = _prepare(repo, run, current, handoff=handoff)

            def record():
                run.update(pending_landing=prepared, prepared_oid=prepared["landed_oid"])
                state.save_run(run)
                g.publish_ref(repo, prepared_ref(run), prepared["landed_oid"])

            try:
                with state.policy_lock():
                    _check_instance(state, target, run["instance_id"])
                    if g.ref_oid(repo, target) != current:
                        raise BbxError("land", "BRANCH_CAS_FAILED", target)
                    if prepared["landed_oid"] is None:
                        if run["pending_landing"] is not None:
                            run["pending_landing"] = None
                            state.save_run(run)
                        _clear_prepared(repo, run)
                        return prepared
                    checks = prepared.get("staged_checks")
                    if checks is None:
                        checks = [(g.staged_ref(run_id, sid), item["staged_oid"])
                                  for sid, item in run["slices"].items()]
                    g.advance(repo, target, current, prepared["landed_oid"], verify=checks, recovering=recovering,
                              record=None if recovering else record)
                    _finish_landing(repo, state, run, prepared)
                    return prepared
            except BbxError as exc:
                if exc.code != "BRANCH_CAS_FAILED" or g.ref_oid(repo, target) == current:
                    raise
                prepared = run["pending_landing"]
        raise BbxError("land", "BRANCH_CAS_FAILED", target)


def _branch_runs(state, target):
    return {run["run_id"]: run for run in state.records("runs") if run["target_ref"] == target}


def merge(repo, state, branch, verified_sha, *, cleanup=False):
    target = child_ref(branch)
    verified = parse_commit_oid(verified_sha, phase="merge")
    while True:
        with ExitStack() as locks:
            run_ids = sorted(_branch_runs(state, target))
            for run_id in run_ids:
                locks.enter_context(state.run_lock(run_id))
            with state.policy_lock():
                runs = _branch_runs(state, target)
                # Run creation can add a run while merge acquires its locks.
                if runs.keys() == set(run_ids):
                    return _merge(repo, state, target, verified, runs, cleanup=cleanup)


def _merge(repo, state, target, verified, runs, *, cleanup):
    records = state.subdir("merges", create=True)
    path = records / f"{verified}.json"
    pending_path = records / f".{verified}.pending"
    previous = read_json(path)
    pending = read_json(pending_path)
    record = previous or pending
    if record and record["target_ref"] != target:
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    current = g.ref_oid(repo, g.MAIN_REF)
    if current is None:
        raise BbxError("merge", "MAIN_BRANCH_MISSING", g.MAIN_REF)
    included = g.ancestor(repo, verified, current)
    if previous and not included:
        raise BbxError("merge", "MAIN_MOVED", verified)
    if not record or not included:
        if g.ref_oid(repo, target) != verified:
            raise BbxError("merge", "CHILD_SHA_MISMATCH", target)
        identity = instance(state, target)
        if record and record["instance_id"] != identity:
            raise BbxError("merge", "BRANCH_INSTANCE_MISMATCH", target)
        if not included and not g.ancestor(repo, current, verified):
            raise BbxError("merge", "NON_FAST_FORWARD", verified)
        if cleanup:
            _clean_child_checkout(repo, state, target, verified)
        if not record or record["main_before"] != current:
            dispositions = {}
            for run_id, run in runs.items():
                if run["instance_id"] != identity:
                    continue
                interrupted = run["pending_landing"]
                if interrupted and g.ancestor(repo, interrupted["landed_oid"], verified):
                    _finish_landing(repo, state, run, interrupted)
                landed = run["landed"] or run.get("partial_landed")
                if landed and landed.get("landed_oid") and g.ancestor(repo, landed["landed_oid"], verified):
                    dispositions[run_id] = {
                        sid: "engine_landed" if sid in landed["slice_heads"] else "coordinator_resolved"
                        for sid in run["planned_slices"]
                    }
            record = {"target_ref": target, "instance_id": identity, "main_before": current,
                      "main_after": verified, "verified_sha": verified, "run_ids": sorted(dispositions),
                      "slice_dispositions": dispositions}
        if not included or current == verified:
            g.advance(repo, g.MAIN_REF, current, verified, verify=((target, verified),),
                      recovering=bool(pending and pending["main_before"] == current), require_checkout=True,
                      record=lambda: write_json(pending_path, record))
    if previous is None:
        write_json(path, record)
    for run_id in record["run_ids"]:
        run = runs.get(run_id)
        if run is not None and not run.get("merged_verified_sha"):
            run["merged_verified_sha"] = verified
            state.save_run(run)
    if pending_path.exists():
        pending_path.unlink()
        sync_directory(records)
    if cleanup and instance(state, target) == record["instance_id"] and g.ref_oid(repo, target) == verified:
        _cleanup_child(repo, state, target, verified)
    return {**record, "merge_record": str(path)}


def _clean_child_checkout(repo, state, target, tip):
    checkouts = []
    records = g.output(repo, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    for record in records:
        fields = {key: value for key, _, value in (field.partition(b" ") for field in record.split(b"\0"))}
        if fields.get(b"branch") == os.fsencode(target):
            path = Path(os.fsdecode(fields[b"worktree"])).resolve()
            checkouts.append((path, b"locked" in fields))
    if checkouts:
        expected = _child_path(state, target)
        path, locked = checkouts[0]
        if len(checkouts) == 1 and path == expected and not expected.is_symlink():
            if locked:
                raise BbxError("merge", "CHILD_WORKTREE_LOCKED", str(path))
            if g.clean(expected, expected=tip):
                return expected
        raise BbxError("merge", "DIRTY_CHILD_WORKTREE", str(path))
    return None


def _cleanup_child(repo, state, target, tip):
    if path := _clean_child_checkout(repo, state, target, tip):
        g.git(repo, "worktree", "remove", "--", str(path))
    g.git(repo, "update-ref", "--no-deref", "-d", target, tip)
    _instance_path(state, target).unlink(missing_ok=True)
