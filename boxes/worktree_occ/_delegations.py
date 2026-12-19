"""One-level delegations. The lease owns authorization and the parent scope reservation."""

from dataclasses import asdict, replace
from hashlib import sha256
import os
import re
from time import time
from uuid import uuid4

from contracts.ports.worktree_contract import (
    RUN_LOCKS_SUBDIR, BranchContract, BranchInstanceSnapshot, DelegationLease, ReadPin, ScopeLease,
)
from vocab import BbxError, parse_slice_id

from . import _budget, _delivery, _git as g, _lease_state as leases, _state
from .hooks.rules import check_path, fold, matches, scope_patterns


# A delegated instance must resolve its lease even after revocation.
_CHILD_INSTANCE_PREFIX = "inst_dep_"


def _delegation_id(identity):
    # Locate the lease directly without storing its ID in the branch or run.
    return sha256(identity.encode()).hexdigest()[:32]


def _patterns(values, code):
    try:
        return tuple(dict.fromkeys(scope_patterns(values)))
    except ValueError as exc:
        raise BbxError("delegate", code, str(exc)) from exc


def _covered(pattern, outer):
    if pattern == outer or outer == "**":
        return True
    if not any(c in pattern for c in "*?["):
        return "/" in pattern and matches(pattern, outer)
    # A glob is not a sample path. Require a literal directory prefix.
    prefix = outer.removesuffix("**")
    return (outer.endswith("/**") and not any(c in prefix for c in "*?[")
            and pattern.startswith(prefix))


def is_subscope(scope, allowed):
    return bool(scope) and all(any(_covered(fold(pattern), fold(outer)) for outer in allowed)
                               for pattern in scope)


def _strict_shrink(scope, old):
    if not is_subscope(scope, old) or is_subscope(old, scope):
        return False
    # New recursive globs must narrow a literal directory, not just repeat **.
    previous = set(map(fold, old))
    for pattern in map(fold, scope):
        if pattern in previous or "**" not in pattern.split("/"):
            continue
        prefixes = [outer[:-2] for outer in previous if outer.endswith("**") and _covered(pattern, outer)]
        if not any(not any(c in pattern[len(prefix):].partition("/")[0] for c in "*?[") for prefix in prefixes):
            return False
    return True


def decode(record):
    try:
        lease = DelegationLease(**{
            **record, "read_pins": tuple(ReadPin(**pin) for pin in record["read_pins"]),
            **{key: tuple(record[key]) for key in ("write_scope", "protect", "dirty_paths")},
        })
        if (lease.state not in ("ACTIVE", "ABORTED", "ESCALATED", "ABSORBED")
                or not lease.write_scope or type(lease.generation) is not int
                or lease.generation != (2 if lease.state in ("ESCALATED", "ABORTED") else 1)
                or not all(isinstance(s, str) for s in (lease.child_branch, lease.parent_branch,
                                                        lease.delegation_id, *lease.write_scope))):
            raise ValueError("Invalid delegation")
        return lease
    except (KeyError, TypeError, ValueError) as exc:
        raise BbxError("state", "BAD_DELEGATION", str(exc)) from exc


def _path(state, key, *, create=False):
    return state.subdir("delegations", create=create) / f"{parse_slice_id(key)}.json"


def _save(state, lease):
    _state.write_json(_path(state, lease.delegation_id, create=True), asdict(lease))


def sync_sentinel(state, lease, *, unpublished=False):
    """Under policy_lock, mirror X for 11.1 readers that only scan run snapshots."""
    active = lease.state == "ACTIVE" and not unpublished
    run_id = f"delegation-{parse_slice_id(lease.delegation_id)}"
    path = state.subdir(RUN_LOCKS_SUBDIR, create=active) / f"{run_id}.json"
    previous = _state.read_json(path)
    if previous is not None and (previous.get("delegation_sentinel") is not True
                                 or previous.get("run_id") != run_id):
        if active:
            raise BbxError("delegate", "RUN_ID_CASE_CONFLICT", run_id)
        return  # The filename can belong to a real run after release.
    if not active:
        if previous is not None:
            path.unlink()
            _state.sync_directory(path.parent)
        return

    # A publication lease blocks dispatch and delivery without creating an
    # abortable worker, a job host or a disposable lease index entry.
    target = _delivery.child_ref(lease.parent_branch)
    reservation = ScopeLease(
        run_id, run_id, lease.parent_branch, lease.parent_instance_id, run_id, "delegation",
        lease.generation, "UNKNOWN", lease.write_scope, created_ts=lease.created_ts,
        updated_ts=lease.updated_ts, detail="ACTIVE_DELEGATION",
    )
    record = {
        "delegation_sentinel": True, "run_id": run_id, "target_ref": target,
        "instance_id": lease.parent_instance_id, "contract_version": lease.parent_contract_version,
        "base_sha": lease.base_sha, "child_wt": str(_delivery.child_path(state, target)),
        "goal": lease.goal, "planned_slices": [], "manifest": {}, "slices": {},
        "pending_landing": None, "landed": None, "partial_landed": None,
        "publication_leases": [{**asdict(reservation), "write_scope": list(lease.write_scope), "read_pins": []}],
    }
    if previous != record:
        _state.write_json(path, record)


def recover_open(repo, state, pending):
    """Under policy_lock, roll back only an unpublished registration."""
    record = _state.read_json(pending)
    if record is None:
        return
    lease = decode(record)
    target = _delivery.child_ref(lease.child_branch)
    instance = _delivery._instance_path(state, target, delegated=True)
    if (pending != instance.with_suffix(".pending") or lease.state != "ACTIVE"
            or not lease.child_branch.startswith(lease.parent_branch + "--dep-")):
        raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    path = _path(state, lease.delegation_id)
    stored = _state.read_json(path)
    # A published instance can already have been merged and cleaned up.
    if stored is not None and stored != record:
        current = decode(stored)
        if (current.child_instance_id != lease.child_instance_id or current.delegation_id != lease.delegation_id
                or current.state == "ACTIVE" and not instance.exists()):
            raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    elif not instance.exists():
        if tip := g.ref_oid(repo, target):
            if tip != lease.base_sha:
                raise BbxError("delegate", "BRANCH_CAS_FAILED", target)
            _delivery._cleanup_child(repo, state, target, tip, delegated=True)
        if stored is not None:
            path.unlink()
            _state.sync_directory(path.parent)
        sync_sentinel(state, lease, unpublished=True)
    pending.unlink()
    _state.sync_directory(pending.parent)


def for_parent(state, target):
    branch = target.removeprefix("refs/heads/")
    return tuple(decode(record) for record in state.records("delegations") if record["parent_branch"] == branch)


def active_scopes(state, target, exclude=None):
    return tuple(pattern for lease in for_parent(state, target)
                 if lease.state == "ACTIVE" and lease.delegation_id != exclude for pattern in lease.write_scope)


def _bound_lease(state, target, identity, contract):
    key = _delegation_id(identity)
    record = _state.read_json(_path(state, key))
    if not record:
        raise BbxError("delegate", "DELEGATION_NOT_FOUND", target)
    lease = decode(record)
    if (lease.delegation_id != key or lease.child_instance_id != identity
            or f"refs/heads/{lease.child_branch}" != target
            or f"refs/heads/{lease.parent_branch}" != contract.base_ref
            or not lease.child_branch.startswith(lease.parent_branch + "--dep-")
            or lease.gate != contract.gate or lease.protect != tuple(contract.protect)):
        raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    return lease


def restore_contract(state, target, identity, contract):
    if not identity.startswith(_CHILD_INSTANCE_PREFIX):
        # Ordinary branches can predate the reservation. Reject a changed
        # instance ID if the lease still identifies this branch.
        if "--dep-" in target and any(row["child_instance_id"] == identity
                                      or f"refs/heads/{row['child_branch']}" == target
                                      for row in state.records("delegations")):
            raise BbxError("delegate", "DELEGATION_MISMATCH", target)
        return contract
    lease = _bound_lease(state, target, identity, contract)
    return replace(contract, delegation_id=lease.delegation_id, delegation_depth=1,
                   allowed_scope=lease.write_scope)


def for_child(state, snapshot):
    if not snapshot.contract.delegation_id:
        raise BbxError("delegate", "DELEGATION_NOT_FOUND", snapshot.target_ref)
    lease = _bound_lease(state, snapshot.target_ref, snapshot.instance_id, snapshot.contract)
    if snapshot.contract.delegation_depth != 1 or snapshot.contract.delegation_id != lease.delegation_id:
        raise BbxError("delegate", "DELEGATION_MISMATCH", snapshot.target_ref)
    return lease


def lookup(state, target):
    snapshot = _delivery.load_branch_snapshot(state, target)
    if not snapshot or not snapshot.contract.delegation_id:
        raise BbxError("delegate", "DELEGATION_NOT_FOUND", target)
    return for_child(state, snapshot)


def require_active_branch(state, target, *, run=None, scope=None):
    delegated_run = run is not None and "delegation_generation" in run
    if "--dep-" not in target and not delegated_run:
        return None
    snapshot = _delivery.load_branch_snapshot(state, target)
    if not snapshot:
        raise BbxError("delegate", "DELEGATION_NOT_FOUND", target)
    if not snapshot.contract.delegation_id and not delegated_run:
        return None
    lease = for_child(state, snapshot)
    if (lease.state != "ACTIVE"
            or run is not None and (run["instance_id"] != lease.child_instance_id
                                    or run.get("delegation_generation") != lease.generation)):
        raise BbxError("delegate", "DELEGATION_REVOKED", target)
    if scope is not None and not is_subscope(scope, lease.write_scope):
        raise BbxError("delegate", "OUTSIDE_DELEGATION_SCOPE", target)
    return lease


def draft_ref(lease):
    return f"refs/bbx/drafts/{lease.delegation_id}"


def _cancel_unpublished(repo, state, lease):
    # branch_policy has already completed every journal whose CAS won.
    for path in state.subdir("merges").glob(".*.pending"):
        record = _state.read_json(path)
        if not record or record.get("delegation_id") != lease.delegation_id:
            continue
        dest = record["dest_ref"]
        tip = g.ref_oid(repo, dest)
        if tip == record["main_before"]:
            checkout = g.checkout_for_update(repo, dest, required=True)
            g.restore_checkout(repo, checkout, dest, tip, record["main_after"])
        path.unlink()
        _state.sync_directory(path.parent)


def finish_merge(state, record):
    """Complete the same transition on a CAS retry or a recovered journal."""
    key = record["delegation_id"]
    lease = decode(_state.read_json(_path(state, key)))
    if (lease.delegation_id != key or lease.generation != record["delegation_generation"]
            or lease.child_instance_id != record["instance_id"]
            or lease.parent_instance_id != record["parent_instance_id"]):
        raise BbxError("delegate", "DELEGATION_MISMATCH", key)
    oid = record["main_after"]
    if record.get("takeover"):
        if (lease.state != "ESCALATED" or lease.frozen_draft_sha != record["verified_sha"]
                or lease.takeover_oid not in (None, oid)):
            raise BbxError("delegate", "DRAFT_MISMATCH", key)
        updated = replace(lease, takeover_oid=oid)
    else:
        if lease.state not in ("ACTIVE", "ABSORBED") or lease.merged_oid not in (None, oid):
            raise BbxError("delegate", "DELEGATION_REVOKED", key)
        updated = replace(lease, state="ABSORBED", merged_oid=oid)
    if updated != lease:
        _save(state, replace(updated, updated_ts=time()))
    sync_sentinel(state, updated)


def _dirty(checkout, tip):
    paths = set(g.hidden_tracked(checkout))
    entries = g.output(checkout, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all",
                       "--ignore-submodules=none", "-z")
    paths.update(entry[3:] for entry in entries.split(b"\0") if entry)
    if g.head(checkout) != tip:
        raise BbxError("delegate", "BRANCH_CAS_FAILED", str(checkout))
    return tuple(sorted(os.fsdecode(path) for path in paths))


def touched(repo, base, tip, files):
    if not g.ancestor(repo, base, tip):
        raise BbxError("delegate", "BRANCH_CAS_FAILED", tip)
    names = g.output(repo, "log", "--format=", "--name-only", "--no-renames", "--no-ext-diff",
                     "--ignore-submodules=none", "--diff-merges=separate", "--root", "-z", f"{base}..{tip}", "--")
    return {os.fsdecode(path) for path in names.split(b"\0") if path} | set(files)


def _lock_value(value):
    if "\n" not in value and "\r" not in value:
        if not any(c.isspace() or c in "[]'\"" for c in value):
            return value
        for quote in ('"', "'"):
            if quote not in value:
                return quote + value + quote
    raise BbxError("delegate", "INVALID_LOCK_VALUE", value)


def _contract(parent, key, scope, protect, goal, gate, **limits):
    inherited = parent.contract
    for name, value in limits.items():
        if value is None:
            limits[name] = getattr(inherited, name)
    try:
        contract = _budget.validate(BranchContract(
            base_ref=parent.target_ref, delegation_id=key, delegation_depth=1, allowed_scope=scope,
            protect=tuple(dict.fromkeys((*inherited.protect, *protect))), gate=gate, goal=goal,
            plan=inherited.plan, agy_session_dir=inherited.agy_session_dir, frozen_model=inherited.frozen_model,
            **limits,
        ))
    except ValueError as exc:
        raise BbxError("delegate", "BAD_BRANCH_CONTRACT", str(exc)) from exc
    _budget.check_budget(inherited, contract.frozen_model, contract.max_effort, contract.max_attempts or 1)
    if (any(getattr(inherited, name) is not None and limits[name] > getattr(inherited, name)
            for name in ("deadline_ts", "max_parallel"))
            or contract.deadline_ts is not None and contract.deadline_ts <= time()):
        raise BbxError("budget", "BUDGET_REJECTED")
    return contract


class Delegations:
    def list_delegations(self, repo, branch):
        _, state = g.repository(repo)
        return for_parent(state, _delivery.child_ref(branch))

    def open_delegation(self, repo, *, branch, deputy_id, allow, goal, gate, read_pins=(), protect=(),
                        max_attempts=None, max_parallel=None, deadline_ts=None, max_effort=None):
        repo, state = g.repository(repo)
        target = _delivery.child_ref(branch)
        branch = target.removeprefix("refs/heads/")
        if (not isinstance(deputy_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", deputy_id)
                or "--dep-" in deputy_id):
            raise BbxError("delegate", "BAD_DEPUTY_ID")
        child = _delivery.child_ref(f"{branch}--dep-{deputy_id}")
        scope = _patterns(allow, "INVALID_SCOPE")
        if not scope or not isinstance(goal, str) or not goal.strip():
            raise BbxError("delegate", "INVALID_DELEGATION")
        if not isinstance(gate, str) or not gate.strip() or "\0" in gate:
            raise BbxError("delegate", "VERIFY_CMD_DISALLOWED")
        if self._validate_verify_command and (reason := self._validate_verify_command(gate, str(repo))):
            raise BbxError("delegate", "VERIFY_CMD_DISALLOWED", reason)
        with _delivery.branch_policy(repo, state, target):
            parent = _delivery.active_branch(repo, state, target)
            if parent.contract.delegation_depth:
                raise BbxError("delegate", "DELEGATION_DEPTH_EXCEEDED", target)
            protect = _patterns(protect, "INVALID_SCOPE")
            if any("," in pattern for pattern in (*parent.contract.protect, *protect)):
                raise BbxError("delegate", "INVALID_LOCK_VALUE", "Comma in protect pattern")
            pending = _delivery._instance_path(state, child, delegated=True, create=True).with_suffix(".pending")
            recover_open(repo, state, pending)
            if g.ref_oid(repo, child) or _delivery.load_branch_snapshot(state, child):
                raise BbxError("delegate", "DELEGATION_EXISTS", child)
            leases.check_scope(scope, active_scopes(state, target))
            for row in leases.open_for(state, target):
                leases.check_scope(scope, row.write_scope)
            identity = f"{_CHILD_INSTANCE_PREFIX}{uuid4().hex}"
            key = _delegation_id(identity)
            contract = _contract(parent, key, scope, protect, goal, gate,
                                 max_attempts=max_attempts, max_parallel=max_parallel, deadline_ts=deadline_ts,
                                 max_effort=max_effort)
            tip = g.ref_oid(repo, target)
            pins = tuple(_delivery.read_pins(repo, tip, read_pins))
            short = child.removeprefix("refs/heads/")
            header = (f"[SUBAGENT_LOCK role=deputy branch={short} parent={branch} delegation={key} gen=1"
                      f" repo={_lock_value(str(repo))}")
            if contract.protect:
                header += " protect=" + _lock_value(",".join(contract.protect))
            snapshot = BranchInstanceSnapshot(child, identity, contract=contract, coordinator=parent.coordinator)
            now = time()
            lease = DelegationLease(key, branch, parent.instance_id, parent.contract_version, short,
                                    snapshot.instance_id, tip, 1, "ACTIVE", scope, pins, contract.protect,
                                    gate, goal, now, now)
            # Readers require both records. Publish the instance last, after its lease is durable.
            _state.write_json(pending, asdict(lease))
            try:
                wt, _, base = _delivery.prepare_child_worktree(repo, state, child, tip, delegated=True)
                if base != tip or g.ref_oid(repo, target) != tip:
                    raise BbxError("delegate", "BRANCH_CAS_FAILED", target)
                # Reserve before publishing. Shrink and release only after the
                # authoritative transition, so interruption can only over-reserve.
                sync_sentinel(state, lease)
                _save(state, lease)
                _delivery.save_branch_snapshot(state, snapshot)
            finally:
                recover_open(repo, state, pending)
            return {"ok": True, **asdict(lease), "child_wt": wt, "lock_header": header + "]"}

    def shrink_delegation(self, repo, *, branch, allow):
        repo, state = g.repository(repo)
        target = _delivery.child_ref(branch)
        scope = _patterns(allow, "SCOPE_SHRINK_DENIED")
        with _delivery.branch_policy(repo, state, target):
            _delivery.active_branch(repo, state, target)
            lease = require_active_branch(state, target)
            if not lease:
                raise BbxError("delegate", "DELEGATION_NOT_FOUND", target)
            if (not _strict_shrink(scope, lease.write_scope)
                    or any(not is_subscope(row.write_scope, scope) for row in leases.open_for(state, target))):
                raise BbxError("delegate", "SCOPE_SHRINK_DENIED", target)
            tip = g.ref_oid(repo, target)
            dirty = _dirty(_delivery.child_path(state, target, delegated=True), tip)
            try:
                files = g.diff_paths(repo, lease.base_sha, tip)
                for path in touched(repo, lease.base_sha, tip, files).union(dirty):
                    check_path(path, {"allowed": scope, "protected": ()})
            except ValueError as exc:
                raise BbxError("delegate", "SCOPE_SHRINK_DENIED", str(exc)) from exc
            if g.ref_oid(repo, target) != tip:
                raise BbxError("delegate", "BRANCH_CAS_FAILED", target)
            updated = replace(lease, write_scope=scope, updated_ts=time())
            _save(state, updated)
            sync_sentinel(state, updated)
            return {"ok": True, **asdict(updated)}

    def escalate_delegation(self, repo, *, branch, reason="", confirm_stopped=None):
        return self._revoke(repo, branch, "ESCALATED", reason, confirm_stopped)

    def abort_delegation(self, repo, *, branch, reason="", confirm_stopped=None):
        return self._revoke(repo, branch, "ABORTED", reason, confirm_stopped)

    def _revoke(self, repo, branch, outcome, reason, confirm_stopped):
        repo, state = g.repository(repo)
        target = _delivery.child_ref(branch)
        with state.policy_lock():
            lease = lookup(state, target)
            if lease.state == "ABSORBED":
                return {"ok": True, **asdict(lease)}
            require_active_branch(state, target)
            children = leases.open_for(state, target)
        for row in children:
            try:
                self.abort_lease(repo, branch=branch, lease_id=row.lease_id, reason=reason,
                                 confirm_stopped=confirm_stopped)
            except BbxError as exc:
                if exc.code not in ("LEASE_MISMATCH", "LEASE_NOT_FOUND"):
                    raise
        with _delivery.branch_policy(repo, state, target):
            current = decode(_state.read_json(_path(state, lease.delegation_id)))
            if current.state == "ABSORBED":
                return {"ok": True, **asdict(current)}
            if current != require_active_branch(state, target):
                raise BbxError("delegate", "DELEGATION_MISMATCH", target)
            if remaining := leases.open_for(state, target):
                details = {"open_child_leases": [asdict(row) for row in remaining]}
                if outcome == "ESCALATED":
                    raise BbxError("delegate", "OPEN_CHILD_LEASES", target, details=details)
                return {"ok": False, **asdict(current), "code": "OPEN_CHILD_LEASES", **details}
            _cancel_unpublished(repo, state, current)
            draft, dirty = None, ()
            if outcome == "ESCALATED":
                checkout = _delivery.registered_child(repo, state, target)
                if checkout is None:
                    raise BbxError("delegate", "CHILD_WORKTREE_REQUIRED", target)
                tip = g.head(checkout)
                dirty = _dirty(checkout, tip)
                if tip != current.base_sha:
                    draft = tip
                    ref = draft_ref(current)
                    if g.ref_oid(repo, ref) is None:
                        g.git(repo, "update-ref", "--no-deref", ref, draft, "0" * len(draft))
                    elif g.ref_oid(repo, ref) != draft:
                        raise BbxError("delegate", "DRAFT_MISMATCH", target)
            revoked = replace(current, generation=current.generation + 1, state=outcome, reason=reason,
                              updated_ts=time(), frozen_draft_sha=draft, dirty_paths=dirty)
            _save(state, revoked)
            sync_sentinel(state, revoked)
            return {"ok": True, **asdict(revoked)}

    def takeover_delegation(self, repo, *, branch, draft_sha):
        from . import _merge

        repo, state = g.repository(repo)
        return _merge.takeover(repo, state, branch, draft_sha)
