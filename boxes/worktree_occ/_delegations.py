"""One-level delegations. The lease owns authorization and the parent scope reservation."""

from dataclasses import asdict, replace
import os
import re
from time import time
from uuid import uuid4

from contracts.ports.worktree_contract import (
    BranchContract, BranchInstanceSnapshot, DelegationLease,
)
from contracts.primitives.path_rules import compile_scope, scope_patterns, strict_shrink
from vocab import BbxError, DELEGATION_BRANCH_SEP, is_ordinary_branch, short_branch_name

from . import _budget, _delivery, _git as g, _lease_state as leases, _state
from ._candidate_tree import check_changed_links
from ._records import (
    _CHILD_INSTANCE_PREFIX, _delegation_id, active_scopes, covers_delegation_scope, decode, delegation_path, for_parent,
    lookup, require_active_branch,
)
from ._spec import validate_contract
from .hooks.rules import check_path


def _patterns(values, code):
    try:
        return tuple(dict.fromkeys(scope_patterns(values)))
    except ValueError as exc:
        raise BbxError("delegate", code, str(exc)) from exc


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
        combined = tuple(dict.fromkeys((*inherited.protect, *protect)))
        contract = validate_contract(BranchContract(
            base_ref=parent.target_ref, delegation_id=key, delegation_depth=1, allowed_scope=scope,
            protect=tuple(scope_patterns(combined)), gate=gate, goal=goal,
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
        if not is_ordinary_branch(target):
            raise BbxError("delegate", "DELEGATION_DEPTH_EXCEEDED", target)
        branch = short_branch_name(target)
        if (not isinstance(deputy_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", deputy_id)
                or not is_ordinary_branch(deputy_id)):
            raise BbxError("delegate", "BAD_DEPUTY_ID")
        child = _delivery.child_ref(f"{branch}{DELEGATION_BRANCH_SEP}{deputy_id}")
        scope = _patterns(allow, "INVALID_SCOPE")
        try:
            compile_scope(scope)
        except ValueError as exc:
            raise BbxError("delegate", "INVALID_SCOPE", str(exc)) from exc
        if not scope or not isinstance(goal, str) or not goal.strip():
            raise BbxError("delegate", "INVALID_DELEGATION")
        if not isinstance(gate, str) or not gate.strip() or "\0" in gate:
            raise BbxError("delegate", "VERIFY_CMD_DISALLOWED")
        if self._validate_verify_command and (reason := self._validate_verify_command(gate, str(repo))):
            raise BbxError("delegate", "VERIFY_CMD_DISALLOWED", reason)
        with _delivery.branch_policy(repo, state, target):
            parent = _delivery.active_branch(repo, state, target)
            protect = _patterns(protect, "INVALID_SCOPE")
            if any("," in pattern for pattern in (*parent.contract.protect, *protect)):
                raise BbxError("delegate", "INVALID_LOCK_VALUE", "Comma in protect pattern")
            pending = _delivery._instance_path(state, child, create=True).with_suffix(".pending")
            _delivery.recover_open(repo, state, pending)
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
            short = short_branch_name(child)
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
                leases.save_delegation(state, lease)
                _delivery.save_branch_snapshot(state, snapshot)
            finally:
                _delivery.recover_open(repo, state, pending)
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
            try:
                narrower = strict_shrink(compile_scope(scope), compile_scope(lease.write_scope))
            except ValueError as exc:
                raise BbxError("delegate", "SCOPE_SHRINK_DENIED", str(exc)) from exc
            if (not narrower
                    or any(not covers_delegation_scope(row.write_scope, scope) for row in leases.open_for(state, target))):
                raise BbxError("delegate", "SCOPE_SHRINK_DENIED", target)
            tip = g.ref_oid(repo, target)
            dirty = _dirty(_delivery.child_path(state, target), tip)
            try:
                files = g.diff_paths(repo, lease.base_sha, tip)
                for path in touched(repo, lease.base_sha, tip, files).union(dirty):
                    check_path(path, {"allowed": scope, "protected": ()})
                check_changed_links(repo, lease.base_sha, tip, {"allowed": scope, "protected": lease.protect})
            except ValueError as exc:
                raise BbxError("delegate", "SCOPE_SHRINK_DENIED", str(exc)) from exc
            if g.ref_oid(repo, target) != tip:
                raise BbxError("delegate", "BRANCH_CAS_FAILED", target)
            updated = replace(lease, write_scope=scope, updated_ts=time())
            leases.save_delegation(state, updated)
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
            current = decode(_state.read_json(delegation_path(state, lease.delegation_id)))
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
            leases.save_delegation(state, revoked)
            return {"ok": True, **asdict(revoked)}
