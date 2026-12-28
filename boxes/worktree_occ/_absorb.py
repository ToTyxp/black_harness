"""Validate and publish a submitted lease or same-run ready group."""

from contextlib import ExitStack

from contracts.ports.worktree_contract import OPEN_LEASE_STATES
from vocab import BbxError

from . import _candidate_tree, _group_bisect as bisect, _landing, _snapshots, _git as g
from . import _lease_state as leases, _records
from ._spec import latest, staged_round
from ._state import pending_landing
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


def _validate(repo, state, run, item, row, *, mark_reported=True):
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
        if mark_reported:
            item["reported"] = True
        leases.save_run(state, run)
        return None
    return tip, protect


def _finish(repo, state, run, row, prepared, *, mark_reported=True):
    item = run["slices"][row["slice_id"]]
    leases.transition(row, "ABSORBED")
    latest(item)["join_verify"] = prepared["verify"]
    if mark_reported:
        item["reported"] = True
    _landing._finish_landing(repo, state, run, prepared)
    return wait_receipt(run, leases.projected(row))


def _finish_group(repo, state, run, pending, target_lease_id, *, mark_reported=True):
    lease_ids = pending["lease_ids"]
    verifies = pending["group_verifies"]
    by_id = {row["lease_id"]: row for row in run.get("publication_leases", ())}
    target_row = None
    for lid in lease_ids:
        row = by_id[lid]
        sid = row["slice_id"]
        item = run["slices"][sid]
        item["lease"] = row
        leases.transition(row, "ABSORBED")
        attempt = latest(item)
        attempt["join_verify"] = verifies[sid]
        attempt["group_lease_ids"] = list(lease_ids)
        attempt["group_landed_oid"] = pending["landed_oid"]
        if lid == target_lease_id:
            if mark_reported:
                item["reported"] = True
            target_row = row
    _landing._finish_landing(repo, state, run, pending)
    return wait_receipt(run, leases.projected(target_row))


def _recover_landing(repo, state, run, lease_id, *, mark_reported=True):
    """Resolve the WAL before applying today's branch contract to any new publication."""
    pending = pending_landing(run)
    if pending.get("mode") == "absorb_group":
        lease_ids = pending.get("lease_ids", ())
        if lease_id not in lease_ids:
            raise BbxError("lease", "LANDING_PENDING", run["run_id"])
        pub = {row["lease_id"]: row for row in run.get("publication_leases", ())}
        if list(pub) != list(lease_ids):
            raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
        for lid in lease_ids:
            row = pub[lid]
            sid = row["slice_id"]
            item = run["slices"][sid]
            attempt = latest(item)
            if (row["state"] != "SUBMITTED" or item.get("lease") is not None
                    or not attempt or attempt.get("lease_id") != lid
                    or sid not in pending["slice_heads"]):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            for key in ("join_verify", "group_lease_ids", "group_landed_oid"):
                attempt.pop(key, None)
        _landing._check_instance(state, run["target_ref"], run["instance_id"])
        if _landing.reconcile_landing(repo, state, run):
            return _finish_group(repo, state, run, pending, lease_id, mark_reported=mark_reported)
        return None
    if pending.get("lease_id") != lease_id:
        raise BbxError("lease", "LANDING_PENDING", run["run_id"])
    sid = next((s for s, item in run["slices"].items()
                if (item.get("lease") or {}).get("lease_id") == lease_id), None)
    if sid is None:
        raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
    row = run["slices"][sid]["lease"]
    attempt = latest(run["slices"][sid])
    if (row["state"] != "SUBMITTED" or not attempt or attempt.get("lease_id") != lease_id
            or pending["slice_heads"].get(sid) != pending["landed_oid"]):
        raise BbxError("lease", "LEASE_MISMATCH", sid)
    _landing._check_instance(state, run["target_ref"], run["instance_id"])
    # Only _finish can promote a journal's verification to a settled success.
    attempt.pop("join_verify", None)
    if _landing.reconcile_landing(repo, state, run):
        return _finish(repo, state, run, row, pending, mark_reported=mark_reported)
    return None


def _prior_obligations(run):
    prior = run.get("partial_landed") or {}
    prior_heads = prior.get("slice_heads", {})
    obligations = []
    for sid in run["planned_slices"]:
        if sid not in prior_heads:
            continue
        item = run["slices"][sid]
        attempt = item["rounds"][-1] if item.get("lease", {}).get("state") == "ABSORBED" else staged_round(item)
        obligations.append((sid, attempt["spec"]["verify_cmd"]))
    return obligations, prior.get("landed_oid")


def _prepared_record(run, tip, group, group_results):
    prior = run.get("partial_landed") or {}
    heads = dict(prior.get("slice_heads", {}))
    commit_map = list(prior.get("commit_map", ()))
    for item in group:
        heads[item.slice_id] = item.landed_oid
        commit_map.append({
            "slice_id": item.slice_id, "source_oid": item.source_oid, "landed_oid": item.landed_oid,
        })
    last = group[-1]
    base = {
        "current_tip": tip,
        "target_ref": run["target_ref"],
        "landed_oid": last.landed_oid,
        "slice_heads": heads,
        "partial": len(heads) < len(run["slices"]),
        "advanced": True,
        "commit_map": commit_map,
    }
    if len(group) == 1:
        return {**base, "lease_id": last.lease_id, "verify": group_results[last.slice_id]}
    return {
        **base,
        "mode": "absorb_group",
        "lease_ids": [item.lease_id for item in group],
        "group_verifies": group_results,
        "verify": group_results[last.slice_id],
    }


def _replay_group(repo, run_snap, validated, tip):
    run_id = run_snap["run_id"]
    for sid in validated:
        item = run_snap["slices"][sid]
        row = item["lease"]
        if g.ref_oid(repo, g.imported_ref(run_id, sid)) != row["candidate_oid"]:
            raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
        _candidate_tree.audit(repo, run_snap, item, latest(item))
    cur_tip = tip
    replayed = []
    for sid in validated:
        item = run_snap["slices"][sid]
        row = item["lease"]
        attempt = latest(item)
        source = row["candidate_oid"]
        ref = g.imported_ref(run_id, sid)
        try:
            merged = _landing._replay(repo, cur_tip, run_snap["base_sha"], source, attempt["spec"]["scope"])
        except BbxError as exc:
            if exc.code not in ("BATCH_CONFLICT", "EMPTY_DELTA"):
                raise
            return replayed, (sid, exc.code)
        cur_tip = merged
        local_ok = bool(attempt.get("local_verify", {}).get("ok"))
        replayed.append(bisect.GroupCandidate(
            sid, row["lease_id"], source, ref, attempt["spec"]["verify_cmd"],
            attempt["spec"]["scope"], merged, local_ok,
        ))
    return replayed, None


def _recheck_group(repo, state, run_snap, sids, tip, protect, target_lease):
    run_id = run_snap["run_id"]
    current = state.run(run_id)
    if (pending_landing(current) or current["partial_landed"] != run_snap["partial_landed"]
            or current["target_ref"] != run_snap["target_ref"] or current["landed"]):
        raise BbxError("lease", "LEASE_MISMATCH", sids[0])
    for sid in sids:
        _, draft, owned = _load(state, run_id, sid, run_snap["slices"][sid]["lease"]["lease_id"])
        orig = run_snap["slices"][sid]
        expected = {**orig, "host_released": True} if draft.get("host_released") else orig
        if draft != expected:
            raise BbxError("lease", "LEASE_MISMATCH", sid)
        checked = _validate(repo, state, current, draft, owned, mark_reported=(sid == target_lease.slice_id))
        if checked is None:
            if sid == target_lease.slice_id:
                return None, wait_receipt(current, leases.projected(owned))
            raise BbxError("lease", "BRANCH_CAS_FAILED", current["target_ref"])
        if checked != (tip, protect):
            raise BbxError("lease", "BRANCH_CAS_FAILED", current["target_ref"])
        if g.ref_oid(repo, g.imported_ref(run_id, sid)) != owned["candidate_oid"]:
            raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
    return current, None


def _prepare_snapshot(repo, state, lease):
    run_id, target_sid, target_id = lease.run_id, lease.slice_id, lease.lease_id
    for _ in range(2):
        with state.policy_lock(), state.run_lock(run_id), ExitStack() as stack:
            run = state.run(run_id)
            if pending := pending_landing(run):
                group_sids = ({r["slice_id"] for r in run.get("publication_leases", ())}
                              if pending.get("mode") == "absorb_group" else set())
                for sid in sorted(group_sids | {target_sid}):
                    stack.enter_context(state.slice_lock(run_id, sid))
                if completed := _recover_landing(repo, state, run, target_id, mark_reported=True):
                    return "done", completed
                continue
            target_item = run["slices"][target_sid]
            target_row = target_item.get("lease")
            if not target_row or target_row["lease_id"] != target_id:
                raise BbxError("lease", "LEASE_MISMATCH", target_sid)
            if target_row["state"] != "SUBMITTED":
                stack.enter_context(state.slice_lock(run_id, target_sid))
                run, target_item, target_row = _load(state, run_id, target_sid, target_id)
                if target_row["state"] in ("ESCALATED", "ABSORBED"):
                    if not target_item.get("reported"):
                        target_item["reported"] = True
                        leases.save_run(state, run)
                    return "done", wait_receipt(run, leases.projected(target_row))
                raise BbxError("lease", "LEASE_MISMATCH", target_sid)
            g_sids = [sid for sid in run["planned_slices"]
                      if (r := run["slices"][sid].get("lease")) and r["state"] == "SUBMITTED"]
            for sid in sorted(g_sids):
                stack.enter_context(state.slice_lock(run_id, sid))
            validated, tip, protect = [], None, None
            for sid in g_sids:
                item = run["slices"][sid]
                row = item["lease"]
                _load(state, run_id, sid, row["lease_id"])
                checked = _validate(repo, state, run, item, row, mark_reported=(sid == target_sid))
                if checked is None:
                    if sid == target_sid:
                        return "done", wait_receipt(run, leases.projected(row))
                    continue
                tip, protect = checked
                validated.append(sid)
            g.needs_checkout_update(run["child_wt"], run["target_ref"], tip, tip, recovering=False)
            return "ready", (state.run(run_id), validated, tip, protect)
    raise BbxError("lease", "LANDING_PENDING", run_id)


def _absorb(repo, state, lease, *, wanted=()):
    kind, payload = _prepare_snapshot(repo, state, lease)
    if kind == "done":
        return payload
    run_snap, validated, tip, protect = payload
    replayed, conflict = _replay_group(repo, run_snap, validated, tip)
    failed_info = None
    if not replayed:
        healthy, group_results = (), {}
        failed_info = (*conflict, None, None)
    else:
        probe = _prepared_record(run_snap, tip, replayed, {c.slice_id: {} for c in replayed})
        _landing._check_landing_protection(repo, run_snap, probe, protect)
        prior_slices, prior_oid = _prior_obligations(run_snap)
        outcome = bisect.evaluate_group(repo, run_snap["base_sha"], tip, prior_slices, prior_oid, replayed)
        healthy, group_results = list(outcome.healthy), outcome.group_results
        if outcome.failed is not None:
            reason = outcome.failed_result["reason"] or "VERIFY_NONZERO_EXIT"
            failed_info = (outcome.failed.slice_id, reason, outcome.failed_result, outcome.attribution)
        elif conflict is not None:
            failed_info = (*conflict, None, None)

    involved = [c.slice_id for c in healthy] + ([failed_info[0]] if failed_info else [])
    run_id = run_snap["run_id"]
    with state.policy_lock(), state.run_lock(run_id), ExitStack() as stack:
        for sid in sorted(involved):
            stack.enter_context(state.slice_lock(run_id, sid))
        current, early = _recheck_group(repo, state, run_snap, involved, tip, protect, lease)
        if early is not None:
            return early
        prepared = _prepared_record(current, tip, healthy, group_results) if healthy else None
        if prepared is not None:
            _landing._check_landing_protection(repo, current, prepared, protect)

            def record():
                if len(healthy) >= 2:
                    current["publication_leases"] = [
                        current["slices"][c.slice_id].pop("lease") for c in healthy
                    ]
                _landing.record_landing(repo, state, current, prepared)

            g.advance(repo, current["target_ref"], tip, prepared["landed_oid"],
                      verify=tuple((c.ref, c.source_oid) for c in healthy), require_checkout=True, record=record)

        report_failed = False
        if failed_info is not None:
            fsid, freason, fverify, fattr = failed_info
            fitem = current["slices"][fsid]
            frow = fitem["lease"]
            leases.transition(frow, "ESCALATED", freason)
            if fverify is not None:
                latest(fitem)["join_verify"] = fverify
            if fattr is not None:
                latest(fitem)["failure_attribution"] = fattr
            report_failed = (not healthy and not wanted) or (frow["lease_id"] == lease.lease_id)
            if report_failed:
                fitem["reported"] = True

        if prepared is not None:
            report_healthy = any(c.lease_id == lease.lease_id for c in healthy)
            if len(healthy) == 1:
                receipt = _finish(repo, state, current, current["slices"][healthy[0].slice_id]["lease"],
                                  prepared, mark_reported=report_healthy)
            else:
                target_lid = lease.lease_id if report_healthy else healthy[0].lease_id
                receipt = _finish_group(repo, state, current, prepared, target_lid, mark_reported=report_healthy)
            if report_healthy:
                return receipt
        else:
            leases.save_run(state, current)

        if report_failed:
            return wait_receipt(current, leases.projected(current["slices"][failed_info[0]]["lease"]))
        return None
