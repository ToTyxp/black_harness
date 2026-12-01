"""Branch instances, replay preparation and recoverable reference publication."""

from hashlib import sha256
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from vocab import BbxError, parse_branch_ref, parse_commit_oid

from . import _git as g
from ._clones import chain, changes, check_tree
from ._state import directory, read_json, sync_directory, write_json
from .hooks.rules import fold


def child_ref(branch):
    target = parse_branch_ref(branch, phase="child")
    if not target.startswith("refs/heads/feat/"):
        raise BbxError("child", "BAD_CHILD_BRANCH", "Child branches use feat/*")
    return target


def _instance_path(state, target, *, create=False):
    key = sha256(os.fsencode(target)).hexdigest()[:24]
    return state.subdir("instances", create=create) / f"{key}.json"


def instance(state, target):
    record = read_json(_instance_path(state, target))
    return record["instance_id"] if record is not None else None


def _child_path(state, target):
    key = sha256(os.fsencode(target)).hexdigest()[:16]
    stem = target.rsplit("/", 1)[-1][:48]
    return state.workspace_root / "children" / f"{stem}-{key}"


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
        if key in used:
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    for key, path in dirs.items():
        if key in used and used[key] != ("directory", path):
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    used.update((key, ("directory", path)) for key, path in dirs.items())
    used.update((key, ("file", path)) for key, path in files.items())


def _replay(repo, tip, parent, commit):
    if tip == parent:
        return commit
    patch = g.output(repo, "diff-tree", "-r", "--no-commit-id", "-p", "--binary", "--no-renames",
                     "--no-ext-diff", "--no-textconv", parent, commit)
    with tempfile.TemporaryDirectory(prefix="bbx-replay-") as scratch:
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        g.git(repo, "read-tree", tip, env=env)
        applied = g.git(repo, "apply", "--cached", "--binary", "--whitespace=nowarn", "-",
                        input=patch, env=env, check=False)
        if applied.returncode:
            raise BbxError("land", "BATCH_CONFLICT", os.fsdecode(applied.stderr).strip())
        tree = g.line(repo, "write-tree", env=env)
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


def _prepare(repo, run, current):
    base = run["base_sha"]
    if not g.ancestor(repo, base, current):
        raise BbxError("land", "BATCH_CONFLICT", "Target no longer descends from the batch base")
    used, commit_map, heads = {}, [], {}
    _path_group(used, {path for path, _, _ in changes(repo, base, current)})
    tip = current
    for sid in run["planned_slices"]:
        item = run["slices"][sid]
        pinned = item["staged_oid"]
        commits = chain(repo, base, pinned)
        if not commits or commits != item["rounds"][-1]["full_commits"]:
            raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid)
        _path_group(used, {path for parent, commit in zip([base, *commits], commits)
                           for path, _, _ in changes(repo, parent, commit)})
        for parent, commit in zip([base, *commits], commits):
            tip = _replay(repo, tip, parent, commit)
            check_tree(repo, tip)
            commit_map.append({"slice_id": sid, "source_oid": commit, "landed_oid": tip})
        heads[sid] = tip
    return {"target_ref": run["target_ref"], "current_tip": current, "landed_oid": tip,
            "commit_map": commit_map, "slice_heads": heads}


def land(repo, state, run_id):
    with state.run_lock(run_id):
        run = state.run(run_id)
        keep = f"{g.REF_ROOT}/prepared/{run_id}"
        if run["landed"] is not None:
            if g.ref_oid(repo, keep) == run["landed"]["landed_oid"]:
                g.git(repo, "update-ref", "--no-deref", "-d", keep, run["landed"]["landed_oid"])
            return run
        target = run["target_ref"]
        items = run["slices"]
        missing = [sid for sid in run["planned_slices"] if not items.get(sid, {}).get("staged_oid")]
        if missing:
            raise BbxError("land", "SLICES_NOT_STAGED", ", ".join(missing))
        checks = [(g.staged_ref(run_id, sid), items[sid]["staged_oid"]) for sid in run["planned_slices"]]
        prepared = run["pending_landing"]
        for _ in range(3):
            _check_instance(state, target, run["instance_id"])
            current = g.ref_oid(repo, target)
            if current is None:
                raise BbxError("land", "TARGET_BRANCH_MISSING", target)
            recovering = prepared is not None and prepared["current_tip"] == current
            if prepared and current != prepared["current_tip"] and g.ancestor(repo, prepared["landed_oid"], current):
                break
            if not recovering:
                for ref, oid in checks:
                    if g.ref_oid(repo, ref) != oid:
                        raise BbxError("land", "STAGE_SHA_MISMATCH", ref)
                prepared = _prepare(repo, run, current)
                g.publish_ref(repo, keep, prepared["landed_oid"])

            def record():
                run["pending_landing"] = prepared
                state.save_run(run)

            try:
                with state.policy_lock():
                    _check_instance(state, target, run["instance_id"])
                    g.advance(repo, target, current, prepared["landed_oid"], verify=checks, recovering=recovering,
                              record=None if recovering else record)
            except BbxError as exc:
                if exc.code != "BRANCH_CAS_FAILED" or g.ref_oid(repo, target) == current:
                    raise
                prepared = run["pending_landing"]
            else:
                break
        else:
            raise BbxError("land", "BRANCH_CAS_FAILED", target)
        run["landed"], run["pending_landing"] = prepared, None
        state.save_run(run)
        g.git(repo, "update-ref", "--no-deref", "-d", keep, prepared["landed_oid"])
        return run


def merge(repo, state, branch, verified_sha, *, cleanup=False):
    target = child_ref(branch)
    verified = parse_commit_oid(verified_sha, phase="merge")
    with state.policy_lock():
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
            if not record or record["main_before"] != current:
                run_ids = [run["run_id"] for run in state.records("runs")
                           if run["target_ref"] == target and run["instance_id"] == identity
                           and run["landed"] and g.ancestor(repo, run["landed"]["landed_oid"], verified)]
                record = {"target_ref": target, "instance_id": identity, "main_before": current,
                          "main_after": verified, "verified_sha": verified, "run_ids": run_ids}
            if not included or current == verified:
                g.advance(repo, g.MAIN_REF, current, verified, verify=((target, verified),),
                          recovering=bool(pending and pending["main_before"] == current), require_checkout=True,
                          record=lambda: write_json(pending_path, record))
        if previous is None:
            write_json(path, record)
        if pending_path.exists():
            pending_path.unlink()
            sync_directory(records)
        if cleanup and instance(state, target) == record["instance_id"] and g.ref_oid(repo, target) == verified:
            _cleanup_child(repo, state, target, verified)
        return {**record, "merge_record": str(path)}


def _cleanup_child(repo, state, target, tip):
    for path, branch in g.worktrees(repo):
        if branch == target:
            if path != _child_path(state, target) or not g.clean(path, expected=tip):
                raise BbxError("merge", "DIRTY_CHILD_WORKTREE", str(path))
            g.git(repo, "worktree", "remove", "--", str(path))
    g.git(repo, "update-ref", "--no-deref", "-d", target, tip)
    _instance_path(state, target).unlink(missing_ok=True)
