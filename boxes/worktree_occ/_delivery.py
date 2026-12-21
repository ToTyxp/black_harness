"""Branch instances, replay preparation and recoverable reference publication."""

from collections import Counter
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
import os
from pathlib import Path
from uuid import uuid4

from contracts.ports.worktree_contract import (
    BRANCH_COORDINATORS, DEFAULT_COORDINATOR, BranchContract, BranchInstanceSnapshot,
    BranchReviewRecord, MergedChildRecord, MergeReceipt, MergeTiming, ReadPin,
)
from contracts.primitives.path_rules import fold, repo_path, scope_patterns
from vocab import (
    BbxError, CHILD_WORKTREES_DIR, DELEGATIONS_SUBDIR, DELEGATION_BRANCHES_SUBDIR, DELEGATION_BRANCH_SEP,
    DELEGATION_WORKTREES_DIR, INSTANCES_SUBDIR, MERGES_SUBDIR, is_ordinary_branch, parse_run_id, short_branch_name,
)

from . import _git as g, _lease_state as leases, _records, _verify
from ._candidate_tree import audit, changes, check_tree
from ._records import (
    _DELEGATION_FIELDS, child_ref, instance_path as _instance_path, normalize_base_ref,
)
from ._spec import staged_round, validate_contract
from ._state import directory, read_json, sync_directory, write_json
from .hooks.rules import check_changes


_REVIEW_EVIDENCE_FIELDS = (
    "gate_only_refresh", "frozen_objective_reviewed", "plan_sha256", "base_ref",
    "prior_reviewed_sha", "review_mode", "merged_child_count",
)
_REVIEW_BINDING = ("reviewed_sha", "main_base_sha", "contract_version")
_CHILD_EVIDENCE_FIELDS = ("changed_files", "merge_parents")
_RETIRED_REVIEW_EVIDENCE_FIELDS = {
    "parent_instance_id": (str, type(None)),
    "parent_contract_version": (int, type(None)),
    "parent_plan_sha256": (str, type(None)),
}
_RETIRED_MERGED_CHILD_FIELDS = {
    **_RETIRED_REVIEW_EVIDENCE_FIELDS,
    "review_passed": (bool,),
    "review_out_path": (str, type(None)),
}


def _strip_retired(row, retired):
    row = {**row}
    for key, types in retired.items():
        if key in row and type(row.pop(key)) not in types:
            raise TypeError(key)
    return row


def _evidence_index(index, size, retired, allowed):
    if not isinstance(index, dict):
        return {}
    for key, entry in index.items():
        if isinstance(entry, dict):
            entry = _strip_retired(entry, retired)
            if entry.keys() - allowed:
                raise ValueError("Unknown evidence field")
            index[key] = entry
    return index if len(index) == size else {}


def read_pins(repo, tip, inputs):
    if not isinstance(inputs, (list, tuple)):
        raise BbxError("lease", "INVALID_READ_PIN")
    pins = []
    for entry in inputs:
        try:
            if isinstance(entry, str):
                entry = ReadPin(entry)
            elif isinstance(entry, Mapping):
                entry = ReadPin(**entry)
            if not isinstance(entry, ReadPin) or not isinstance(entry.blob_oid, str):
                raise ValueError("Expected a path or read pin")
            path = repo_path(entry.path)
        except (TypeError, ValueError) as exc:
            raise BbxError("lease", "INVALID_READ_PIN", str(exc)) from exc
        data = g.output(repo, "--literal-pathspecs", "ls-tree", "-z", tip, "--", path)
        metadata, _, name = data.partition(b"\t")
        if name != os.fsencode(path) + b"\0" or b" blob " not in metadata:
            raise BbxError("lease", "API_PIN_DRIFT", path)
        oid = metadata.split()[2].decode()
        if entry.blob_oid and entry.blob_oid != oid:
            raise BbxError("lease", "API_PIN_DRIFT", path)
        pins.append(ReadPin(path, oid))
    return pins


def diff_summary(repo, base_sha, head_sha):
    if base_sha == head_sha:
        return {"changed_files": [], "diff_stat": ""}
    names = g.output(repo, "diff", "--no-ext-diff", "--name-only", "-z", base_sha, head_sha, "--")
    stat = g.line(repo, "diff", "--no-ext-diff", "--stat", base_sha, head_sha, "--")
    return {"changed_files": [os.fsdecode(path) for path in names.removesuffix(b"\0").split(b"\0") if path],
            "diff_stat": stat}


def _indexed_children(rows):
    # Keep unique SHA pairs stable. Multiple instances can publish the same tip.
    pairs = [f"{row['verified_sha']}:{row['parent_after']}" for row in rows]
    counts = Counter(pairs)
    for pair, row in zip(pairs, rows):
        key = f"{pair}:{row['instance_id']}" if counts[pair] > 1 else pair
        yield key, row


def _merged_child(row):
    row = _strip_retired(row, _RETIRED_MERGED_CHILD_FIELDS)
    return MergedChildRecord(**{**row, "changed_files": tuple(row.get("changed_files", ())),
                                "merge_parents": tuple(row.get("merge_parents", ()))})


def receipt_child(record):
    try:
        return _merged_child(record["merged_child"])
    except (TypeError, ValueError) as exc:
        raise BbxError("state", "BAD_BRANCH_SNAPSHOT", str(record.get("target_ref"))) from exc


def _read_merge(path):
    record = read_json(path)
    if record and "merged_child" in record:
        # Recovery can publish this journal directly as a durable receipt.
        record["merged_child"] = asdict(receipt_child(record))
    return record


def _read_children(record):
    rows = record.get("merged_children", ())
    index = _evidence_index(record.get("child_evidence"), len(rows), _RETIRED_MERGED_CHILD_FIELDS,
                            ("instance_id", "parent_before", *_CHILD_EVIDENCE_FIELDS))
    for child_key, row in _indexed_children(rows):
        entry = index.get(child_key)
        if (isinstance(entry, dict) and entry.get("instance_id") == row["instance_id"]
                and entry.get("parent_before") == row["parent_before"]
                and all(isinstance(entry.get(key), list) and all(isinstance(v, str) for v in entry[key])
                        for key in _CHILD_EVIDENCE_FIELDS)):
            row = {**row, **{field: entry.get(field) for field in _CHILD_EVIDENCE_FIELDS}}
        yield _merged_child(row)


def _read_branch_snapshot(state, path):
    data = _records.read_instance(state, path)
    if data is None:
        return None
    record, restored, _ = data
    try:
        target, identity = record["target_ref"], record["instance_id"]
        coordinator = record.get("coordinator", DEFAULT_COORDINATOR)
        version = record.get("contract_version", 1)
        rows = record.get("reviews", ())
        review_evidence = _evidence_index(record.get("review_evidence"), len(rows),
                                          _RETIRED_REVIEW_EVIDENCE_FIELDS,
                                          (*_REVIEW_BINDING, *_REVIEW_EVIDENCE_FIELDS))
        reviews = []
        for review in rows:
            evidence = review_evidence.get(str(review["round"]), {})
            # Older writers know only the round index. Never attach new fields without the SHA binding.
            if (not isinstance(evidence, dict)
                    or (any(key in evidence for key in (*_REVIEW_BINDING, "review_mode", "prior_reviewed_sha",
                                                       "merged_child_count"))
                        and any(evidence.get(key) != review[key] for key in _REVIEW_BINDING))):
                evidence = {}
            count = evidence.get("merged_child_count", 0)
            if type(count) is not int or not 0 <= count <= len(record.get("merged_children", ())):
                evidence = {**evidence, "merged_child_count": 0}
            # Accept snapshots that carry evidence inline until they are rewritten.
            reviews.append(BranchReviewRecord(**{
                **_strip_retired(review, _RETIRED_REVIEW_EVIDENCE_FIELDS),
                **{field: evidence[field] for field in _REVIEW_EVIDENCE_FIELDS if field in evidence},
            }))
        gate = record.get("gate_evidence")
        gate_sha = None
        if (isinstance(gate, dict) and gate.get("instance_id") == identity and gate.get("gate") == restored.gate
                and type(gate.get("contract_version")) is int and gate["contract_version"] == version
                and gate.get("verified_sha") and gate["verified_sha"] == g.ref_oid(state.common, target)):
            gate_sha = gate["verified_sha"]
        return BranchInstanceSnapshot(
            target, identity, version, restored, tuple(reviews),
            record.get("merged_verified_sha"),
            tuple(_read_children(record)), coordinator=coordinator,
            gate_verified_sha=gate_sha, gate_verified_contract_version=version if gate_sha else None,
        )
    except (AttributeError, BbxError, KeyError, TypeError, ValueError) as exc:
        raise BbxError("state", "BAD_BRANCH_SNAPSHOT", str(path)) from exc


def load_branch_snapshot(state, target):
    return _read_branch_snapshot(state, _instance_path(state, target))


def branch_snapshots(state):
    for name in (INSTANCES_SUBDIR, DELEGATION_BRANCHES_SUBDIR):
        for path in sorted(state.subdir(name).glob("*.json")):
            if snapshot := _read_branch_snapshot(state, path):
                yield snapshot


def stored_contract(contract):
    # The delegation lease is the sole authority for the current write scope.
    record = asdict(contract)
    for key in _DELEGATION_FIELDS:
        del record[key]
    return record


def _instance_times(state, snapshot):
    previous = read_json(_instance_path(state, snapshot.target_ref))
    if previous and previous["instance_id"] == snapshot.instance_id:
        gate = previous.get("gate_evidence")
        if isinstance(gate, dict) and gate.get("instance_id") == snapshot.instance_id:
            return {key: gate[key] for key in ("created_at", "ended_at", "review_times") if key in gate}
        return {}
    return {"created_at": _records.utc_now()}


def save_branch_snapshot(state, snapshot, *, review_started_at=None, ended_at=None):
    record = asdict(snapshot)
    record["contract"] = stored_contract(snapshot.contract)
    # Older readers unpack review rows directly and ignore extra snapshot keys.
    record["review_evidence"] = {
        str(review["round"]): {**{key: review[key] for key in _REVIEW_BINDING},
                               **{field: review.pop(field) for field in _REVIEW_EVIDENCE_FIELDS}}
        for review in record["reviews"]
    }
    record["child_evidence"] = {
        key: {"instance_id": row["instance_id"], "parent_before": row["parent_before"],
              **{field: row.pop(field) for field in _CHILD_EVIDENCE_FIELDS}}
        for key, row in _indexed_children(record["merged_children"])
    }
    gate_sha = record.pop("gate_verified_sha")
    gate_version = record.pop("gate_verified_contract_version")
    record["gate_evidence"] = {
        "instance_id": snapshot.instance_id, "gate": snapshot.contract.gate,
        "verified_sha": gate_sha, "contract_version": gate_version,
    } if gate_sha else {}
    # Keep the fixed snapshot and review row shapes readable across rollback.
    times = _instance_times(state, snapshot)
    if review_started_at is not None:
        times.setdefault("review_times", {})[snapshot.reviews[-1].out_path] = {
            "started_at": review_started_at, "ended_at": _records.utc_now(),
        }
    if ended_at is not None:
        times["ended_at"] = ended_at
    record["gate_evidence"].update(times, instance_id=snapshot.instance_id,
                                   child_wt=str(child_path(state, snapshot.target_ref)))
    path = _instance_path(state, snapshot.target_ref, create=True)
    write_json(path, record)


def child_path(state, target):
    root = state.workspace_root / CHILD_WORKTREES_DIR
    if not is_ordinary_branch(target):
        root /= DELEGATION_WORKTREES_DIR
    key = sha256(os.fsencode(target)).hexdigest()[:16]
    stem = target.rsplit("/", 1)[-1][:48]
    return root / f"{stem}-{key}"


def registered_child(repo, state, target):
    path = child_path(state, target)
    if (path.is_dir() and path.resolve() == path
            and [entry.path for entry in g.worktrees(repo) if entry.branch == target] == [path]):
        return path
    return None


def _unsealed_branch(repo, state, target):
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", target)
    if snapshot.merged_verified_sha or any(row["instance_id"] == snapshot.instance_id
                                           for _, _, row in _included_pending_merges(repo, state, {target})):
        raise BbxError("child", "BRANCH_INSTANCE_SEALED", target)
    return snapshot


def active_branch(repo, state, target):
    with state.policy_lock():
        snapshot = _unsealed_branch(repo, state, target)
        _records.require_active_branch(state, target)
        if not g.ref_oid(repo, target) or registered_child(repo, state, target) is None:
            raise BbxError("child", "CHILD_WORKTREE_REQUIRED", target)
        return snapshot


def prepare_child_worktree(repo, state, target, base, *, delegated=False):
    """Prepare the checkout under branch_policy, without publishing an instance."""
    short = short_branch_name(target)
    current = g.ref_oid(repo, target)
    if delegated and current:
        raise BbxError("delegate", "DELEGATION_EXISTS", target)
    if not is_ordinary_branch(target) and not delegated:
        _records.require_active_branch(state, target)
        if not current:
            raise BbxError("child", "TARGET_BRANCH_MISSING", target)
    path = child_path(state, target)
    directories = [entry.path for entry in g.worktrees(repo) if entry.branch == target]
    if directories and (directories != [path] or not path.is_dir() or path.resolve() != path):
        raise BbxError("child", "CHILD_PATH_OCCUPIED", target)
    if directories and current is None:
        raise BbxError("child", "TARGET_BRANCH_MISSING", target)
    if not directories:
        directory(state.workspace_root, create=True)
        if not is_ordinary_branch(target):
            directory(state.workspace_root / CHILD_WORKTREES_DIR, create=True)
        directory(path.parent, create=True)
        if os.path.lexists(path):
            raise BbxError("child", "CHILD_PATH_OCCUPIED", str(path))
        if current is None:
            if _records.active_scopes(state, target):
                raise BbxError("child", "OPEN_LEASES", target)
            _delete_branch_snapshot(state, target)
            g.git(repo, "worktree", "add", "--quiet", "-b", short, "--", str(path), base)
        else:
            g.git(repo, "worktree", "add", "--quiet", "--", str(path), short)
        current = g.ref_oid(repo, target)
    return str(path), short, current


def child(repo, state, target, *, initial_contract=BranchContract(), coordinator=DEFAULT_COORDINATOR):
    """Open the child while the caller holds branch_policy."""
    path, short, current = prepare_child_worktree(repo, state, target, initial_contract.base_ref)
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None:
        snapshot = BranchInstanceSnapshot(target, f"inst_{uuid4().hex}", contract=initial_contract,
                                          coordinator=coordinator)
        save_branch_snapshot(state, snapshot)
    return path, short, current, snapshot


def _resolve_coordinator(state, previous, base, requested, reset):
    parent = load_branch_snapshot(state, base) if base != g.MAIN_REF else None
    if requested is None:
        if parent and (not previous or reset):
            requested = parent.coordinator
        else:
            requested = previous.coordinator if previous else DEFAULT_COORDINATOR
    if requested not in BRANCH_COORDINATORS:
        raise BbxError("child", "BAD_COORDINATOR", str(requested))
    if previous and not reset and requested != previous.coordinator:
        raise BbxError("child", "COORDINATOR_IMMUTABLE", previous.target_ref)
    if parent and parent.coordinator != requested:
        raise BbxError("child", "COORDINATOR_MISMATCH", base)
    if requested == "codex" and base != g.MAIN_REF and not parent:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", base)
    return requested


def branch_configure(repo, state, target, contract, *, reset, base_specified, coordinator):
    try:
        validate_contract(contract)
        contract = replace(contract, protect=tuple(dict.fromkeys(scope_patterns(contract.protect))))
    except (AttributeError, TypeError, ValueError) as exc:
        raise BbxError("child", "BAD_BRANCH_CONTRACT", str(exc)) from exc
    if not is_ordinary_branch(target) or contract.delegation_id or contract.delegation_depth or contract.allowed_scope:
        raise BbxError("child", "DELEGATION_MANAGED", target)
    with branch_policy(repo, state, target):
        previous = load_branch_snapshot(state, target) if g.ref_oid(repo, target) is not None else None
        if reset:
            leases.require_clear(state, target, "child")
        if base_specified is None:
            base_specified = contract.base_ref != g.MAIN_REF
        base = (previous.contract.base_ref if previous and not base_specified
                else normalize_base_ref(contract.base_ref))
        if previous and not reset and base != previous.contract.base_ref:
            raise BbxError("child", "BASE_BRANCH_IMMUTABLE", target)
        _check_base_chain(repo, state, target, base)
        coordinator = _resolve_coordinator(state, previous, base, coordinator, reset)
        contract = replace(contract, base_ref=base)
        if _records.active_scopes(state, target) and (not previous or contract != previous.contract):
            raise BbxError("child", "OPEN_LEASES", target)
        _, _, _, snapshot = child(repo, state, target, initial_contract=contract, coordinator=coordinator)
        if reset:
            snapshot = BranchInstanceSnapshot(target, f"inst_{uuid4().hex}", contract=contract, coordinator=coordinator)
        elif contract == snapshot.contract:
            return snapshot
        else:
            snapshot = replace(snapshot, contract=contract, contract_version=snapshot.contract_version + 1,
                               gate_verified_sha=None, gate_verified_contract_version=None)
        save_branch_snapshot(state, snapshot)
        return snapshot


def _check_base_chain(repo, state, target, base):
    seen = {target.casefold()}
    while True:
        if not is_ordinary_branch(base):
            raise BbxError("child", "DELEGATION_DEPTH_EXCEEDED", base)
        if base.casefold() in seen:
            raise BbxError("child", "BASE_BRANCH_CYCLE", base)
        if g.ref_oid(repo, base) is None:
            code = "MAIN_BRANCH_MISSING" if base == g.MAIN_REF else "BASE_BRANCH_MISSING"
            raise BbxError("child", code, base)
        if base == g.MAIN_REF:
            return
        seen.add(base.casefold())
        parent = load_branch_snapshot(state, base)
        if parent is None:
            return
        if parent.merged_verified_sha or any(row["instance_id"] == parent.instance_id
                                            for _, _, row in _included_pending_merges(repo, state, {base})):
            raise BbxError("child", "BASE_BRANCH_SEALED", base)
        base = parent.contract.base_ref


def _check_instance(state, target, expected):
    _records.require_active_branch(state, target)
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None or snapshot.instance_id != expected:
        raise BbxError("land", "BRANCH_INSTANCE_MISMATCH", target)
    if snapshot.merged_verified_sha:
        raise BbxError("land", "RUN_CLOSED", target)
    return snapshot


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
    """Replay an audited linear candidate. Only a merge creates a new tree to audit."""
    if tip == parent:
        return commit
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
        check_changes(changes(repo, tip, tree), scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs),
                      tree_oid=tree)
        check_tree(repo, tree)
    except ValueError as exc:
        raise BbxError("land", "GIT_FENCE_DENY", str(exc)) from exc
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


def _staged_attempt(run, sid):
    item = run["slices"][sid]
    if item.get("lease", {}).get("state") == "ABSORBED":
        return item["rounds"][-1]
    try:
        return staged_round(item)
    except StopIteration as exc:
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid) from exc


def _shared_commands(shared, path_commands):
    return {cmd for path in shared for cmd in path_commands.get(fold(path), ())}


def _shared_failure(repo, tip, commands):
    for cmd in sorted(commands):
        result = _verify.verify(repo, tip, cmd)
        if not result.ok:
            return {"code": "SHARED_MERGE_VERIFY_FAILED", "verify": asdict(result)}
    return None


def _prepare(repo, run, current, *, handoff):
    replay_shared = set()
    while True:
        prepared, discovered = _prepare_pass(repo, run, current, handoff=handoff, replay_shared=replay_shared)
        if prepared is not None:
            return prepared
        replay_shared.update(discovered)


def _prepare_pass(repo, run, current, *, handoff, replay_shared):
    base = run["base_sha"]
    prior = run.get("partial_landed") or {}
    if not g.ancestor(repo, prior.get("landed_oid", base), current):
        raise BbxError("land", "BATCH_CONFLICT", "Target no longer contains the batch base or prior landing")
    heads = dict(prior.get("slice_heads", {}))
    commit_map = list(prior.get("commit_map", []))
    pending = [sid for sid in run["planned_slices"] if sid not in heads and (
        not run["slices"][sid]["staged_oid"] or run["slices"][sid].get("pending_rebase")
    )]
    if pending and not handoff:
        raise BbxError("land", "SLICES_NOT_STAGED", ", ".join(pending))
    used, path_commands, checks, conflicts, diagnostics = {}, {}, [], [], {}
    shared = set(prior.get("shared_paths_merged", []))
    if base != current:
        _path_group(used, {path for path, _, _ in changes(repo, base, current)})
    for row in commit_map:
        cmd = _staged_attempt(run, row["slice_id"])["spec"]["verify_cmd"]
        source = row["source_oid"]
        for path, _, _ in changes(repo, source + "^", source):
            path_commands.setdefault(fold(path), set()).add(cmd)
    tip = current
    for sid in run["planned_slices"]:
        if sid in heads or sid in pending:
            continue
        pinned = run["slices"][sid]["staged_oid"]
        ref = g.staged_ref(run["run_id"], sid)
        if g.ref_oid(repo, ref) != pinned:
            raise BbxError("land", "STAGE_SHA_MISMATCH", ref)
        attempt = _staged_attempt(run, sid)
        item = run["slices"][sid]
        if (attempt.get("pinned_oid") != pinned or attempt.get("full_commits") != [pinned]
                or attempt.get("base_sha") != item["base_sha"] or not attempt.get("ok")):
            raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid)
        if recovery := item.get("recovery"):
            read_pins(repo, tip, recovery["read_pins"])
        paths = set(audit(repo, run, item, attempt)["touched_paths"])
        scope, cmd = attempt["spec"]["scope"], attempt["spec"]["verify_cmd"]
        candidate_paths = dict(used)
        try:
            _path_group(candidate_paths, paths)
            candidate = _replay(repo, tip, item["base_sha"], pinned, scope)
        except BbxError as exc:
            if not handoff or exc.code != "BATCH_CONFLICT":
                raise
            conflicts.append(sid)
            continue
        overlapping = {path for path in paths if fold(path) in path_commands}
        candidate_shared = shared | overlapping
        if replay_shared:
            # A text conflict can hide a shared path in the optimistic pass.
            discovered = {fold(path) for path in overlapping} - replay_shared
            if discovered:
                return None, discovered
            # Check known shared paths from their first contributor, even before they overlap in replay.
            commands = _shared_commands(replay_shared, path_commands)
            if replay_shared.intersection(map(fold, paths)):
                commands.add(cmd)
            if failure := _shared_failure(repo, candidate, commands):
                conflicts.append(sid)
                diagnostics[sid] = failure
                continue
        # Publish the mapping only after all shared checks pass.
        tip, used = candidate, candidate_paths
        heads[sid] = tip
        commit_map.append({"slice_id": sid, "source_oid": pinned, "landed_oid": candidate})
        checks.append([ref, pinned])
        shared = candidate_shared
        for path in paths:
            path_commands.setdefault(fold(path), set()).add(cmd)
    partial = bool(pending or conflicts)
    advanced = tip != current
    if advanced and "request" in run:
        commands = {_staged_attempt(run, sid)["spec"]["verify_cmd"] for sid in heads
                    if sid not in prior.get("slice_heads", {})}
        if failure := _shared_failure(repo, tip, commands):
            result = failure["verify"]
            raise BbxError("land", result["reason"], result["output_tail"])
    elif advanced and shared and not replay_shared:
        if failure := _shared_failure(repo, tip, _shared_commands(shared, path_commands)):
            if handoff:
                return None, {fold(path) for path in shared}
            result = failure["verify"]
            raise BbxError("land", failure["code"], f"{result['command']}: {result['reason']}\n{result['output_tail']}")
    return {"target_ref": run["target_ref"], "current_tip": current, "landed_oid": tip if advanced else None,
            "mode": "handoff" if handoff else "full", "commit_map": commit_map, "slice_heads": heads,
            "shared_paths_merged": sorted(shared), "partial": partial, "advanced": advanced,
            "pending_slices": pending, "conflicted_slices": conflicts, "staged_checks": checks,
            **({"conflict_diagnostics": diagnostics} if diagnostics else {})}, None


def prepared_ref(run):
    return f"{g.REF_ROOT}/prepared/{run['run_id']}"


def prepared_oid(run):
    last = run["landed"] or run.get("partial_landed") or {}
    return run.get("prepared_oid") or last.get("landed_oid")


def _clear_prepared(repo, run):
    ref, oid = prepared_ref(run), prepared_oid(run)
    if oid and g.ref_oid(repo, ref) == oid:
        g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)


def reconcile_landing(repo, state, run):
    """Return true for a published WAL entry. Cancel only a provably unpublished checkout."""
    pending = run["pending_landing"]
    target, landed = run["target_ref"], pending["landed_oid"]
    if (pending["target_ref"] != target or run["prepared_oid"] != landed
            or g.ref_oid(repo, prepared_ref(run)) not in (None, landed)):
        raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
    checkout = registered_child(repo, state, target)
    if not checkout or str(checkout) != run["child_wt"]:
        raise BbxError("lease", "WORKTREE_MISMATCH", target)
    tip = g.ref_oid(repo, target)
    if not tip or not g.ancestor(repo, pending["current_tip"], tip):
        raise BbxError("lease", "BRANCH_CAS_FAILED", target)
    if g.ancestor(repo, landed, tip):
        g.needs_checkout_update(checkout, target, tip, tip, recovering=False)
        return True
    g.restore_checkout(repo, checkout, target, tip, landed if tip == pending["current_tip"] else tip)
    _clear_prepared(repo, run)
    run["pending_landing"] = None
    run.pop("prepared_oid")
    run.pop("publication_leases", None)
    leases.save_run(state, run)
    return False


def _finish_landing(repo, state, run, prepared):
    if prepared.get("partial"):
        run["partial_landed"] = prepared
    else:
        run.update(landed=prepared, partial_landed=None)
    run["pending_landing"] = None
    run.pop("publication_leases", None)
    leases.save_run(state, run)
    _clear_prepared(repo, run)


def _check_landing_protection(repo, run, prepared, protect):
    if not protect:
        return
    prior_count = len((run.get("partial_landed") or {}).get("commit_map", ()))
    for row in prepared["commit_map"][prior_count:]:
        for oid in dict.fromkeys((row["source_oid"], row["landed_oid"])):
            try:
                check_changes(changes(repo, oid + "^", oid), {"allowed": ("**",), "protected": protect},
                              lambda *args, **kwargs: g.output(repo, *args, **kwargs), tree_oid=oid)
            except ValueError as exc:
                raise BbxError("land", "GIT_FENCE_DENY",
                               f"{exc}. Redispatch slice {row['slice_id']} with current protection.") from exc


def land(repo, state, run_id, *, handoff=False):
    for _ in range(3):
        with state.policy_lock(), state.run_lock(run_id):
            run = state.run(run_id)
            _records.require_active_branch(state, run["target_ref"], run=run)
            leases.require_manual_publication(run)
            if run["landed"] is not None:
                _clear_prepared(repo, run)
                return run["landed"]
            if run.get("merged_verified_sha"):
                raise BbxError("land", "RUN_CLOSED", run_id)
            leases.check_publication(state, run)
            target = run["target_ref"]
            prepared = run["pending_landing"]
            if prepared:
                handoff = prepared.get("mode") == "handoff"
                if "request" in run:
                    if reconcile_landing(repo, state, run):
                        _finish_landing(repo, state, run, prepared)
                        return prepared
                    prepared = None
            snapshot = _check_instance(state, target, run["instance_id"])
            if "request" in run and snapshot.contract_version != run["contract_version"]:
                raise BbxError("lease", "BRANCH_CONTRACT_CHANGED", run_id)
            protect = snapshot.contract.protect
            current = g.ref_oid(repo, target)
            if current is None:
                raise BbxError("land", "TARGET_BRANCH_MISSING", target)
            if prepared and g.ancestor(repo, prepared["landed_oid"], current):
                _finish_landing(repo, state, run, prepared)
                return prepared

        # Replay and shared verify commands consume a snapshot without holding any locks.
        recovering = prepared is not None and prepared["current_tip"] == current
        if not recovering:
            prepared = _prepare(repo, run, current, handoff=handoff)
        _check_landing_protection(repo, run, prepared, protect)

        def record():
            run["publication_leases"] = [asdict(row) for sid, row in reservations.items()
                                         if sid in prepared["slice_heads"]]
            run.update(pending_landing=prepared, prepared_oid=prepared["landed_oid"])
            leases.save_run(state, run)
            g.publish_ref(repo, prepared_ref(run), prepared["landed_oid"])

        try:
            with state.policy_lock(), state.run_lock(run_id):
                # Never replace concurrent staging, recovery or another landing with the old snapshot.
                if state.run(run_id) != run:
                    continue
                reservations = leases.check_publication(state, run)
                latest = _check_instance(state, target, run["instance_id"])
                if latest.contract.protect != protect or latest.contract_version != snapshot.contract_version:
                    continue
                if g.ref_oid(repo, target) != current:
                    raise BbxError("land", "BRANCH_CAS_FAILED", target)
                if prepared["landed_oid"] is None:
                    if run["pending_landing"] is not None:
                        run["pending_landing"] = None
                        run.pop("publication_leases", None)
                        leases.save_run(state, run)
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
    raise BbxError("land", "BRANCH_CAS_FAILED", target)


def _branch_runs(state, target):
    return {run["run_id"]: run for run in leases.runs(state) if run["target_ref"] == target}


@contextmanager
def branch_policy(repo, state, target, *, run_id=None):
    """Recover included merges before allowing changes to the branch snapshot."""
    with state.policy_lock(), ExitStack() as locks:
        pending = list(_included_pending_merges(repo, state, {target}, destinations={target}))
        run_ids = {parse_run_id(owner, phase="merge") for _, _, record in pending for owner in record["run_ids"]}
        if run_id is not None:
            run_ids.add(run_id)
        for locked_id in sorted(run_ids):
            locks.enter_context(state.run_lock(locked_id))
        for path, pending_path, record in pending:
            _finish_merge(repo, state, path, pending_path, record)
        yield


def _merge_owner(record):
    return record["target_ref"], record["instance_id"], record["verified_sha"]


def _finish_merge(repo, state, path, pending_path, record, *, cleanup=False):
    receipt = {key: value for key, value in record.items() if key != "cleanup"}
    target, verified = record["target_ref"], record["verified_sha"]
    previous = _read_merge(path)
    if previous is not None and _merge_owner(previous) != _merge_owner(record):
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    child_merge = receipt_child(record) if "merged_child" in record else None
    if child_merge is not None:
        parent = load_branch_snapshot(state, record["dest_ref"])
        if parent is not None and parent.instance_id == record["parent_instance_id"]:
            if child_merge.parent_after != record["main_after"] or child_merge.verified_sha != verified:
                raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
            if not any(row.instance_id == child_merge.instance_id and row.parent_after == child_merge.parent_after
                       for row in parent.merged_children):
                save_branch_snapshot(state, replace(parent, merged_children=(*parent.merged_children, child_merge)))
    for run_id in record["run_ids"]:
        run = state.run(run_id, required=False)
        if (run is not None and run["target_ref"] == target and run["instance_id"] == record["instance_id"]
                and not run.get("merged_verified_sha")):
            run["merged_verified_sha"] = verified
            leases.save_run(state, run)
    if previous is None:
        write_json(path, receipt)
    if record.get("delegation_id"):
        leases.finish_merge(state, record)
    snapshot = load_branch_snapshot(state, target)
    identity = snapshot.instance_id if snapshot else None
    if identity == record["instance_id"]:
        tip = g.ref_oid(repo, target)
        if (cleanup or record.get("cleanup")) and tip == verified:
            if cleanup and not (read_json(pending_path) or {}).get("cleanup"):
                write_json(pending_path, {**receipt, "cleanup": True})
            _cleanup_child(repo, state, target, verified)
            snapshot = None
        elif (cleanup or record.get("cleanup")) and tip is None and registered_child(repo, state, target) is None:
            _delete_branch_snapshot(state, target)
            snapshot = None
        if snapshot and snapshot.merged_verified_sha != verified:
            history = read_json(path.with_suffix(".history"))
            ended_at = history["merged_at"] if history and _merge_owner(history) == _merge_owner(record) else None
            save_branch_snapshot(state, replace(snapshot, merged_verified_sha=verified), ended_at=ended_at)
    if pending_path.exists():
        pending_path.unlink()
        sync_directory(path.parent)
    return MergeReceipt(**{
        **receipt, "merge_record": str(path), "run_ids": tuple(receipt["run_ids"]),
        "merged_child": child_merge,
        "timing": MergeTiming(**receipt["timing"]) if "timing" in receipt else None,
    })


def _included_pending_merges(repo, state, targets, *, destinations=()):
    records = state.subdir(MERGES_SUBDIR)
    tips = {}
    for pending_path in sorted(records.glob(".*.pending")):
        record = _read_merge(pending_path)
        if not record:
            continue
        dest = record.get("dest_ref", g.MAIN_REF)
        incoming = dest != g.MAIN_REF and dest in destinations
        if record["target_ref"] not in targets and not incoming:
            continue
        if dest not in tips:
            tips[dest] = g.ref_oid(repo, dest)
        if tips[dest] and g.ancestor(repo, record["main_after"], tips[dest]):
            path = records / f"{pending_path.name[1:-len('.pending')]}.json"
            yield path, pending_path, record


def _clean_child_checkout(repo, state, target, tip):
    checkouts = [entry for entry in g.worktrees(repo) if entry.branch == target]
    if checkouts:
        expected = child_path(state, target)
        entry = checkouts[0]
        if len(checkouts) == 1 and entry.path == expected and not expected.is_symlink():
            if entry.locked:
                raise BbxError("merge", "CHILD_WORKTREE_LOCKED", str(entry.path))
            if g.clean(expected, expected=tip):
                return expected
        raise BbxError("merge", "DIRTY_CHILD_WORKTREE", str(entry.path))
    return None


def _cleanup_child(repo, state, target, tip):
    if path := _clean_child_checkout(repo, state, target, tip):
        g.git(repo, "worktree", "remove", "--", str(path))
    g.git(repo, "update-ref", "--no-deref", "-d", target, tip)
    _delete_branch_snapshot(state, target)


def _delete_branch_snapshot(state, target):
    path = _instance_path(state, target)
    if path.exists():
        path.unlink()
        sync_directory(path.parent)


def recover_open(repo, state, pending):
    """Under policy_lock, roll back only an unpublished registration."""
    record = read_json(pending)
    if record is None:
        return
    lease = _records.decode(record)
    target = child_ref(lease.child_branch)
    instance = _instance_path(state, target)
    if (is_ordinary_branch(target) or pending != instance.with_suffix(".pending") or lease.state != "ACTIVE"
            or not lease.child_branch.startswith(lease.parent_branch + DELEGATION_BRANCH_SEP)):
        raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    path = _records.delegation_path(state, lease.delegation_id)
    stored = read_json(path)
    # A published instance can already have been merged and cleaned up.
    if stored is not None and stored != record:
        current = _records.decode(stored)
        if (current.child_instance_id != lease.child_instance_id or current.delegation_id != lease.delegation_id
                or current.state == "ACTIVE" and not instance.exists()):
            raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    elif not instance.exists():
        if tip := g.ref_oid(repo, target):
            if tip != lease.base_sha:
                raise BbxError("delegate", "BRANCH_CAS_FAILED", target)
            _cleanup_child(repo, state, target, tip)
        if stored is not None:
            path.unlink()
            sync_directory(path.parent)
    pending.unlink()
    sync_directory(pending.parent)


def collect_branch_snapshots(repo, state, inventory, *, apply):
    def orphaned(target):
        return g.ref_oid(repo, target) is None and all(entry.branch != target for entry in g.worktrees(repo))

    def reserved(snapshot):
        if snapshot.contract.delegation_id:
            return _records.for_child(state, snapshot).state == "ACTIVE"
        return bool(_records.active_scopes(state, snapshot.target_ref))

    if apply:
        for path in state.subdir(DELEGATION_BRANCHES_SUBDIR).glob("*.pending"):
            with state.policy_lock():
                try:
                    recover_open(repo, state, path)
                except (BbxError, OSError) as exc:
                    inventory.setdefault("warnings", []).append({"path": str(path), "detail": str(exc)})
        if state.subdir(DELEGATIONS_SUBDIR).exists():
            with state.policy_lock():
                for record in state.records(DELEGATIONS_SUBDIR):
                    _records.decode(record)

    for snapshot in branch_snapshots(state):
        target = snapshot.target_ref
        reclaimable = orphaned(target) and not leases.open_for(state, target) and not reserved(snapshot)
        inventory["branches"].append({"target_ref": target, "instance_id": snapshot.instance_id,
                                      "reclaimable": reclaimable})
        if apply and reclaimable:
            with state.policy_lock():
                if (load_branch_snapshot(state, target) == snapshot and orphaned(target)
                        and not leases.open_for(state, target) and not reserved(snapshot)):
                    _delete_branch_snapshot(state, target)
                    inventory["removed_branches"].append(target)
