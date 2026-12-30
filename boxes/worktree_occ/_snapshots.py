"""Branch snapshot storage and managed child worktrees."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from hashlib import sha256
import os
from uuid import uuid4

from contracts.ports.worktree_contract import (
    DEFAULT_COORDINATOR, BranchContract, BranchInstanceSnapshot, BranchReviewRecord, MergeReceipt, MergeTiming,
    MergedChildRecord, ReadPin,
)
from contracts.primitives.path_rules import repo_path
from vocab import (
    BbxError, CHILD_WORKTREES_DIR, DELEGATION_BRANCHES_SUBDIR, INSTANCES_SUBDIR,
    is_ordinary_branch, parse_commit_oid, short_branch_name,
)

from . import _git as g, _lease_state as leases, _records
from ._git import child_path
from ._records import _DELEGATION_FIELDS, instance_path as _instance_path
from ._state import directory, read_json, scan, sync_directory, write_json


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


def qualified_merge_key(target, identity, verified):
    instance_key = sha256(os.fsencode(f"{target}\0{identity or ''}")).hexdigest()[:24]
    return f"{verified}.{instance_key}"


def merge_receipt(path, record):
    try:
        return MergeReceipt(**{
            **record, "merge_record": str(path), "run_ids": tuple(record["run_ids"]),
            "merged_child": receipt_child(record) if "merged_child" in record else None,
            "timing": MergeTiming(**record["timing"]) if "timing" in record else None,
        })
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", str(path)) from exc


def merge_receipts(records, target, *, verified=None):
    """Only permanent receipts under the owner's Git or instance key prove retirement."""
    for path in scan(records, f"{verified or ''}*.json"):
        record = read_json(path)
        if not record or record.get("target_ref") != target:
            continue
        receipt = merge_receipt(path, record)
        if verified is not None and receipt.verified_sha != verified:
            continue
        oid = parse_commit_oid(receipt.verified_sha, phase="merge")
        if path.stem in (oid, qualified_merge_key(target, receipt.instance_id, oid)):
            yield path, receipt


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
        for path in sorted(scan(state.subdir(name), "*.json")):
            if snapshot := _read_branch_snapshot(state, path):
                yield snapshot


def stored_contract(contract):
    # The delegation lease is the sole authority for the current write scope.
    record = asdict(contract)
    for key in _DELEGATION_FIELDS:
        del record[key]
    return record


def _instance_history(state, snapshot, *, replaces=None):
    previous = read_json(_instance_path(state, snapshot.target_ref))
    if replaces is not None and (not previous or previous["instance_id"] != replaces
                                 or previous["target_ref"] != snapshot.target_ref):
        raise BbxError("child", "BRANCH_INSTANCE_MISMATCH", snapshot.target_ref)
    if previous and previous["instance_id"] == snapshot.instance_id:
        gate = previous.get("gate_evidence")
        if not isinstance(gate, dict) or gate.get("instance_id") != previous["instance_id"]:
            gate = {}
        return {key: gate[key] for key in ("created_at", "ended_at", "review_times") if key in gate}
    return {"created_at": _records.utc_now()}


def _review_interval(values: Mapping[str, object]) -> dict[str, object]:
    interval = {"started_at": values["started_at"], "ended_at": values["ended_at"]}
    for key in ("preflight_gate_ms", "review_llm_ms"):
        value = values.get(key)
        if type(value) is int and value >= 0:
            interval[key] = value
    return interval


def save_branch_snapshot(state, snapshot, *, review_started_at=None, ended_at=None, replaces=None,
                         preflight_gate_ms: int | None = None, review_llm_ms: int | None = None):
    record = asdict(snapshot)
    record["contract"] = stored_contract(snapshot.contract)
    gate_sha = record.pop("gate_verified_sha")
    gate_version = record.pop("gate_verified_contract_version")
    record["gate_evidence"] = {
        "instance_id": snapshot.instance_id, "gate": snapshot.contract.gate,
        "verified_sha": gate_sha, "contract_version": gate_version,
    } if gate_sha else {}
    # Keep the fixed snapshot and review row shapes readable across rollback.
    times = _instance_history(state, snapshot, replaces=replaces)
    if review_started_at is not None:
        times.setdefault("review_times", {})[snapshot.reviews[-1].out_path] = _review_interval({
            "started_at": review_started_at, "ended_at": _records.utc_now(),
            "preflight_gate_ms": preflight_gate_ms, "review_llm_ms": review_llm_ms,
        })
    if ended_at is not None:
        times["ended_at"] = ended_at
    record["gate_evidence"].update(times, instance_id=snapshot.instance_id,
                                   child_wt=str(child_path(state, snapshot.target_ref)))
    path = _instance_path(state, snapshot.target_ref, create=True)
    write_json(path, record)


def registered_child(repo, state, target):
    path = child_path(state, target)
    if (path.is_dir() and path.resolve() == path
            and [entry.path for entry in g.worktrees(repo) if entry.branch == target] == [path]):
        return path
    return None


def prepare_child_worktree(repo, state, target, base, *, delegated=False):
    """Prepare the checkout under branch_policy, without publishing an instance."""
    return _prepare_checkout(repo, state, target, base, g.ref_oid(repo, target), delegated=delegated)


def _prepare_checkout(repo, state, target, base, current, *, delegated=False, rebuilding=False):
    short = short_branch_name(target)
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
            if not delegated:
                leases.require_clear(state, target, "child")
            if rebuilding:
                # A failed checkout with worktree add -b can leave a new ref bound to the old instance.
                g.git(repo, "worktree", "add", "--quiet", "--detach", "--", str(path), base)
                try:
                    current = g.head(path)
                except BaseException:
                    g.git(repo, "worktree", "remove", "--", str(path))
                    raise
            else:
                g.git(repo, "worktree", "add", "--quiet", "-b", short, "--", str(path), base)
        else:
            g.git(repo, "worktree", "add", "--quiet", "--", str(path), short)
        if not rebuilding:
            current = g.ref_oid(repo, target)
    return str(path), short, current


def child(repo, state, target, *, initial_contract=BranchContract(), coordinator=DEFAULT_COORDINATOR):
    """Open the child while the caller holds branch_policy."""
    current = g.ref_oid(repo, target)
    snapshot = load_branch_snapshot(state, target)
    replaces = snapshot.instance_id if current is None and snapshot is not None else None
    path, short, current = _prepare_checkout(repo, state, target, initial_contract.base_ref, current,
                                             rebuilding=replaces is not None)
    if snapshot is None or replaces is not None:
        try:
            snapshot = BranchInstanceSnapshot(target, f"inst_{uuid4().hex}", contract=initial_contract,
                                              coordinator=coordinator)
            if replaces is not None:
                g.git(child_path(state, target), "switch", "--quiet", "-c", short)
            save_branch_snapshot(state, snapshot, replaces=replaces)
        except BaseException as failure:
            if replaces is not None:
                try:
                    _rollback_rebuild(repo, state, target, current, replaces)
                except (BbxError, OSError) as cleanup:
                    raise failure from cleanup
            raise
    return path, short, current, snapshot


def _rollback_rebuild(repo, state, target, tip, replaces):
    # Atomic replacement publishes the instance even if directory sync is interrupted.
    stored = load_branch_snapshot(state, target)
    if stored is None or stored.instance_id != replaces:
        return
    if registered_child(repo, state, target) is not None:
        _remove_child_checkout(repo, state, target, tip)
        return
    # A failed switch can leave the checkout detached. Never force removal or delete a moved ref.
    path = child_path(state, target)
    if any(entry.path == path and not entry.branch for entry in g.worktrees(repo)) and g.clean(path, expected=tip):
        g.git(repo, "worktree", "remove", "--", str(path))
    if g.ref_oid(repo, target) == tip:
        _remove_child_checkout(repo, state, target, tip)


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


def _remove_child_checkout(repo, state, target, tip):
    if path := _clean_child_checkout(repo, state, target, tip):
        g.git(repo, "worktree", "remove", "--", str(path))
    g.git(repo, "update-ref", "--no-deref", "-d", target, tip)


def _cleanup_child(repo, state, target, tip):
    _remove_child_checkout(repo, state, target, tip)
    _delete_branch_snapshot(state, target)


def _delete_branch_snapshot(state, target):
    path = _instance_path(state, target)
    if path.exists():
        path.unlink()
        sync_directory(path.parent)
