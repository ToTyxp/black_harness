"""Validate and publish a single submitted lease."""

from dataclasses import asdict

from contracts.ports.worktree_contract import OPEN_LEASE_STATES
from vocab import BbxError

from . import _candidate_tree, _landing, _snapshots, _git as g, _lease_state as leases, _records, _verify
from ._spec import latest
from ._status import wait_receipt


def _load(state, run_id, sid, lease_id):
    run = state.run(run_id)
    item = run["slices"][sid]
    row = item.get("lease")
    if not row or row["lease_id"] != lease_id:
        raise BbxError("lease", "LEASE_MISMATCH", sid)
    leases.require_owner(run, item, lease_id, row["state"])
    # A terminal receipt can outlive the scope released by a shrink.
    scope = row["write_scope"] if row["state"] in OPEN_LEASE_STATES else None
    _records.require_active_branch(state, run["target_ref"], run=run, scope=scope)
    return run, item, row


def _validate(repo, state, run, item, row):
    sid = item["slice_id"]
    _records.require_active_branch(state, run["target_ref"], run=run, scope=row["write_scope"])
    leases.require_owner(run, item, row["lease_id"], "SUBMITTED")
    snapshot = _landing._check_instance(state, run["target_ref"], run["instance_id"])
    protect = _landing.publication_protection(run, snapshot)
    attempt = latest(item)
    if (not attempt or not attempt["ok"] or attempt["lease_id"] != row["lease_id"]
            or attempt["generation"] != row["generation"] or attempt["spec"] != item["spec"]
            or attempt["budget"]["attempt_id"] != row["attempt_id"]
            or attempt["base_sha"] != run["base_sha"] or attempt["pinned_oid"] != row["candidate_oid"]
            or leases.digest(attempt["turn"]["deliverables"]) != row["manifest_sha256"]):
        raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
    target = run["target_ref"]
    tip = g.ref_oid(repo, target)
    if not tip or not g.ancestor(repo, run["base_sha"], tip):
        raise BbxError("lease", "BRANCH_CAS_FAILED", target)
    checkout = _snapshots.registered_child(repo, state, target)
    if not checkout or str(checkout) != run["child_wt"]:
        raise BbxError("lease", "WORKTREE_MISMATCH", target)
    try:
        _candidate_tree.owner(item, attempt)
        _snapshots.read_pins(repo, tip, [*row["read_pins"], *attempt["dynamic_read_pins"]])
    except BbxError as exc:
        if exc.code not in ("API_PIN_DRIFT", "CANDIDATE_REBUILD_REQUIRED"):
            raise
        leases.transition(row, "ESCALATED", exc.code)
        item["reported"] = True
        leases.save_run(state, run)
        return None
    return tip, protect


def _finish(repo, state, run, row, prepared):
    leases.transition(row, "ABSORBED")
    latest(run["slices"][row["slice_id"]])["join_verify"] = prepared["verify"]
    _landing._finish_landing(repo, state, run, prepared)
    return wait_receipt(run, leases.projected(row))


def _recover_landing(repo, state, run, row):
    """Resolve the WAL before applying today's branch contract to any new publication."""
    pending = run["pending_landing"]
    if pending.get("lease_id") != row["lease_id"]:
        raise BbxError("lease", "LANDING_PENDING", run["run_id"])
    attempt = latest(run["slices"][row["slice_id"]])
    if (row["state"] != "SUBMITTED" or not attempt or attempt.get("lease_id") != row["lease_id"]
            or pending["slice_heads"].get(row["slice_id"]) != pending["landed_oid"]):
        raise BbxError("lease", "LEASE_MISMATCH", row["slice_id"])
    _landing._check_instance(state, run["target_ref"], run["instance_id"])
    # Only _finish can promote a journal's verification to a settled success.
    attempt.pop("join_verify", None)
    if _landing.reconcile_landing(repo, state, run):
        return _finish(repo, state, run, row, pending)
    return None


def _absorb(repo, state, lease):
    run_id, sid, key = lease.run_id, lease.slice_id, lease.lease_id
    with state.slice_transaction(run_id, sid):
        run, item, row = _load(state, run_id, sid, key)
        if leases.projected(row) != lease:
            raise BbxError("lease", "LEASE_MISMATCH", sid)
        if run["pending_landing"] and (completed := _recover_landing(repo, state, run, row)):
            return completed
        validation = _validate(repo, state, run, item, row)
        if validation is None:
            return wait_receipt(run, leases.projected(row))
        tip, protect = validation
        g.needs_checkout_update(run["child_wt"], run["target_ref"], tip, tip, recovering=False)

    attempt = latest(item)
    source = row["candidate_oid"]
    ref = g.imported_ref(run_id, sid)
    if g.ref_oid(repo, ref) != source:
        raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
    _candidate_tree.audit(repo, run, item, attempt)

    def recheck():
        current, draft, owned = _load(state, run_id, sid, key)
        # A host may finish unwinding during verification without changing the candidate.
        expected = {**item, "host_released": True} if draft.get("host_released") else item
        if (draft != expected or current["pending_landing"] or current["partial_landed"] != run["partial_landed"]
                or current["target_ref"] != run["target_ref"] or current["landed"]):
            raise BbxError("lease", "LEASE_MISMATCH", sid)
        checked = _validate(repo, state, current, draft, owned)
        if checked is None:
            return current, draft, owned
        if checked != (tip, protect):
            raise BbxError("lease", "BRANCH_CAS_FAILED", run["target_ref"])
        if g.ref_oid(repo, ref) != source:
            raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
        return current, draft, owned

    try:
        merged = _landing._replay(repo, tip, run["base_sha"], source, attempt["spec"]["scope"])
    except BbxError as exc:
        if exc.code not in ("BATCH_CONFLICT", "EMPTY_DELTA"):
            raise
        with state.slice_transaction(run_id, sid):
            current, draft, owned = recheck()
            if owned["state"] != "ESCALATED":
                leases.transition(owned, "ESCALATED", exc.code)
                draft["reported"] = True
                leases.save_run(state, current)
            return wait_receipt(current, leases.projected(owned))

    prior = run.get("partial_landed") or {}
    heads = {**prior.get("slice_heads", {}), sid: merged}
    prepared = {
        "lease_id": key, "current_tip": tip, "target_ref": run["target_ref"], "landed_oid": merged,
        "slice_heads": heads, "partial": len(heads) < len(run["slices"]), "advanced": True,
        "commit_map": [*prior.get("commit_map", ()), {"slice_id": sid, "source_oid": source, "landed_oid": merged}],
    }
    _landing._check_landing_protection(repo, run, prepared, protect)
    verified = _verify.verify(repo, merged, attempt["spec"]["verify_cmd"])
    prepared["verify"] = {**asdict(verified), "matched_repo_paths": list(verified.matched_repo_paths)}

    with state.slice_transaction(run_id, sid):
        current, draft, owned = recheck()

        if owned["state"] == "ESCALATED":
            return wait_receipt(current, leases.projected(owned))
        if not verified.ok:
            _landing.record_join_failure(draft, latest(draft), tip, prepared["verify"], {})
            leases.transition(owned, "ESCALATED", verified.reason)
            draft["reported"] = True
            leases.save_run(state, current)
            return wait_receipt(current, leases.projected(owned))

        def record():
            _landing._clear_prepared(repo, current)
            current.update(pending_landing=prepared, prepared_oid=merged)
            leases.save_run(state, current)
            g.publish_ref(repo, _landing.prepared_ref(current), merged)

        g.advance(repo, run["target_ref"], tip, merged, verify=((ref, source),), require_checkout=True,
                  record=record)
        return _finish(repo, state, current, owned, prepared)
