"""Read-only branch snapshots, delegation bindings and authoritative write scopes."""

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import os
import stat
from pathlib import Path
from typing import NamedTuple

from contracts.ports.worktree_contract import (
    BRANCH_COORDINATORS, DEFAULT_COORDINATOR, BranchContract, DelegationLease, ReadPin,
)
from contracts.primitives.path_rules import compile_scope, scope_contains, scope_patterns
from vocab import (
    DELEGATIONS_SUBDIR, DELEGATION_BRANCHES_SUBDIR, INSTANCES_SUBDIR,
    DELEGATION_BRANCH_SEP, HEADS_PREFIX, MAIN_REF, BbxError, is_ordinary_branch,
    parse_branch_ref, parse_slice_id, short_branch_name,
)

from . import _git as g
from ._spec import validate_contract
from ._state import read_json, scan


_DELEGATION_FIELDS = ("delegation_id", "delegation_depth", "allowed_scope")


# A delegated instance must resolve its lease even after revocation.
_CHILD_INSTANCE_PREFIX = "inst_dep_"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class InstanceRecord(NamedTuple):
    record: dict
    contract: BranchContract
    lease: DelegationLease | None


def _delegation_id(identity):
    # Locate the lease directly without storing its ID in the branch or run.
    return sha256(identity.encode()).hexdigest()[:32]


def child_ref(branch):
    if (isinstance(branch, str) and "/" not in branch and branch != "HEAD"
            and branch.casefold() != short_branch_name(MAIN_REF)):
        branch = f"feat/{branch}"
    target = parse_branch_ref(branch, phase="child")
    if not target.startswith(HEADS_PREFIX + "feat/"):
        raise BbxError("child", "BAD_CHILD_BRANCH", "Child branches use feat/*")
    return target


def normalize_base_ref(base):
    ref = parse_branch_ref(base, forbid_main=False, phase="child")
    if ref != MAIN_REF and not ref.startswith(HEADS_PREFIX + "feat/"):
        raise BbxError("child", "BAD_BASE_BRANCH", "Base branches use main or feat/*")
    return ref


def instance_path(state, target, *, create=False):
    key = sha256(os.fsencode(target)).hexdigest()[:24]
    directory_name = INSTANCES_SUBDIR if is_ordinary_branch(target) else DELEGATION_BRANCHES_SUBDIR
    return state.subdir(directory_name, create=create) / f"{key}.json"


def decode(record):
    try:
        if not all(isinstance(record[key], list) for key in ("write_scope", "protect", "dirty_paths", "read_pins")):
            raise ValueError("Invalid delegation arrays")
        lease = DelegationLease(**{
            **record, "read_pins": tuple(ReadPin(**pin) for pin in record["read_pins"]),
            **{key: tuple(record[key]) for key in ("write_scope", "protect", "dirty_paths")},
        })
        if (lease.state not in ("ACTIVE", "ABORTED", "ESCALATED", "ABSORBED")
                or not lease.write_scope or type(lease.generation) is not int
                or lease.generation != (2 if lease.state in ("ESCALATED", "ABORTED") else 1)
                or not all(isinstance(s, str) for s in (lease.child_branch, lease.parent_branch,
                                                        lease.child_instance_id, lease.parent_instance_id,
                                                        lease.delegation_id, *lease.write_scope))
                or any(oid is not None and not isinstance(oid, str)
                       for oid in (lease.frozen_draft_sha, lease.merged_oid, lease.takeover_oid))):
            raise ValueError("Invalid delegation")
        compile_scope(lease.write_scope)
        scope_patterns(lease.protect)
        return lease
    except (KeyError, TypeError, ValueError) as exc:
        raise BbxError("state", "BAD_DELEGATION", str(exc)) from exc


def delegation_path(state, key, *, create=False):
    key = parse_slice_id(key)
    if create:
        return state.subdir(DELEGATIONS_SUBDIR, create=True) / f"{key}.json"
    return state.record_path(DELEGATIONS_SUBDIR, key)


def read_delegation(state, key):
    record = read_json(delegation_path(state, key))
    if record is None:
        raise BbxError("delegate", "DELEGATION_NOT_FOUND", key)
    lease = decode(record)
    if lease.delegation_id != key:
        raise BbxError("delegate", "DELEGATION_MISMATCH", key)
    return lease


def effective_delegations(state):
    return tuple(read_delegation(state, key) for key in state.effective_keys(DELEGATIONS_SUBDIR))


def for_parent(state, target):
    branch = short_branch_name(target)
    return tuple(lease for lease in effective_delegations(state) if lease.parent_branch == branch)


def archived_binding(path, archive):
    # Only the exact snapshot sealed by GC may be skipped. Atomic replacement
    # (including branch name reuse by a rollback writer) invalidates the link.
    try:
        sealed = archive.lstat()
        return stat.S_ISREG(sealed.st_mode) and os.path.samestat(sealed, path.lstat())
    except FileNotFoundError:
        return False


def _deputy_bindings(state, target):
    # A retained sealed parent has no live deputies. Older stores can have
    # a live binding whose lease is only available by point lookup.
    if not state.subdir(DELEGATION_BRANCHES_SUBDIR).exists():
        return
    if not read_instance(state, instance_path(state, target), unsealed_only=True):
        return
    archive = state.archive(DELEGATION_BRANCHES_SUBDIR)
    pattern = target + DELEGATION_BRANCH_SEP + "*"
    for ref in g.line(state.common, "for-each-ref", "--format=%(refname)", "--", pattern).splitlines():
        path = instance_path(state, ref)
        if archived_binding(path, archive / path.name):
            continue
        child = read_instance(state, path, unsealed_only=True)
        if child and child.lease:
            yield child.lease


def active_scopes(state, target, exclude=None):
    if not is_ordinary_branch(target):
        return ()
    branch = short_branch_name(target)
    leases = {lease.delegation_id: lease for lease in _deputy_bindings(state, target)}
    # The lease is published before the child and survives lost Git refs.
    for path in scan(state.subdir(DELEGATIONS_SUBDIR), "*.json"):
        if path.stem not in leases:
            leases[path.stem] = read_delegation(state, path.stem)
    return tuple(lease.write_scope for key, lease in sorted(leases.items())
                 if lease.parent_branch == branch and lease.state == "ACTIVE" and key != exclude)


def _bound_lease(state, target, identity, contract):
    lease = read_delegation(state, _delegation_id(identity))
    if (not is_ordinary_branch(lease.parent_branch) or lease.child_instance_id != identity
            or HEADS_PREFIX + lease.child_branch != target
            or HEADS_PREFIX + lease.parent_branch != contract.base_ref
            or not lease.child_branch.startswith(lease.parent_branch + DELEGATION_BRANCH_SEP)
            or lease.gate != contract.gate or lease.protect != tuple(contract.protect)):
        raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    return lease


def instance_lease(state, target, identity, contract):
    delegated = not is_ordinary_branch(target)
    if delegated != identity.startswith(_CHILD_INSTANCE_PREFIX):
        raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    return _bound_lease(state, target, identity, contract) if delegated else None


def restore_contract(contract, lease):
    if lease is None:
        return contract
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
    data = read_instance(state, instance_path(state, target))
    if not data or data.lease is None:
        raise BbxError("delegate", "DELEGATION_NOT_FOUND", target)
    return data.lease


def covers_delegation_scope(scope, allowed):
    try:
        return bool(scope) and scope_contains(compile_scope(allowed), compile_scope(scope))
    except ValueError as exc:
        raise BbxError("delegate", "INVALID_SCOPE", str(exc)) from exc


def require_active_branch(state, target, *, run=None, scope=None):
    delegated_run = run is not None and "delegation_generation" in run
    if is_ordinary_branch(target) and not delegated_run:
        return None
    lease = lookup(state, target)
    if (lease.state != "ACTIVE"
            or run is not None and (run["instance_id"] != lease.child_instance_id
                                    or run.get("delegation_generation") != lease.generation)):
        raise BbxError("delegate", "DELEGATION_REVOKED", target)
    if scope is not None and not covers_delegation_scope(scope, lease.write_scope):
        raise BbxError("delegate", "OUTSIDE_DELEGATION_SCOPE", target)
    return lease


def read_instance(state, path, *, unsealed_only=False) -> InstanceRecord | None:
    """Read identity, contract and lease without evaluating review evidence or calling Git."""
    record = read_json(path)
    if record is None or unsealed_only and record.get("merged_verified_sha"):
        return None
    try:
        target = child_ref(record["target_ref"])
        identity = record["instance_id"]
        if (record["target_ref"] != target
                or not isinstance(identity, str) or not identity
                or Path(identity).name != identity or identity in (".", "..") or "\0" in identity):
            raise ValueError("Invalid branch instance identity")
        contract = record.get("contract", {})
        if (not is_ordinary_branch(target) and not contract
                or any(key in contract or key in record for key in _DELEGATION_FIELDS)):
            raise ValueError("Invalid delegation snapshot")
        coordinator = record.get("coordinator", DEFAULT_COORDINATOR)
        if coordinator not in BRANCH_COORDINATORS:
            raise ValueError("Invalid branch coordinator")
        base = contract.get("base_ref", MAIN_REF)
        if normalize_base_ref(base) != base:
            raise ValueError("Invalid branch instance base")
        frozen = validate_contract(BranchContract(**{
            **contract, "protect": tuple(scope_patterns(contract.get("protect", ()))),
        }))
        if path != instance_path(state, target):
            raise ValueError("Invalid branch instance path")
        lease = instance_lease(state, target, identity, frozen)
        return InstanceRecord(record, restore_contract(frozen, lease), lease)
    except (AttributeError, BbxError, KeyError, TypeError, ValueError) as exc:
        raise BbxError("state", "BAD_BRANCH_SNAPSHOT", str(path)) from exc


def instance(state, target):
    data = read_instance(state, instance_path(state, target))
    return data.record["instance_id"] if data else None
