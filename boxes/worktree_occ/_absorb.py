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
    return _owned(state, state.run(run_id), sid, lease_id)


def _owned(state, run, sid, lease_id):
    item = run["slices"][sid]
    row = item.get("lease")
    if not row or row["lease_id"] != lease_id:
        raise BbxError("lease", "LEASE_MISMATCH", sid)
    leases.require_owner(run, item, lease_id, row["state"])
    # A terminal receipt can outlive the scope released by a shrink.
    scope = row["write_scope"] if row["state"] in OPEN_LEASE_STATES else None
    _records.require_active_branch(state, run["target_ref"], run=run, scope=scope)
    return run, item, row


def _check_pins(repo, tip, row, attempt):
    _snapshots.read_pins(repo, tip, [*row["read_pins"], *attempt["dynamic_read_pins"]])


def _validate(repo, state, run, item, row, *, mark_reported=True):
    sid = item["slice_id"]
    if row["state"] != "SUBMITTED":
        raise BbxError("lease", "LEASE_MISMATCH", sid)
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
        _check_pins(repo, tip, row, attempt)
    except BbxError as exc:
        if exc.code not in ("API_PIN_DRIFT", "CANDIDATE_REBUILD_REQUIRED"):
            raise
        leases.transition(row, "ESCALATED", exc.code)
        if mark_reported:
            item["reported"] = True
        leases.save_run(state, run)
        return None
    return tip, protect


def _settle(repo, state, run, prepared, rows, failure, report_id=None):
    """Commit the prefix and its first failure in one run snapshot."""
    for row in rows:
        sid = row["slice_id"]
        item = run["slices"][sid]
        item["lease"] = row
        leases.transition(row, "ABSORBED")
        attempt = latest(item)
        if prepared.get("mode") == "absorb_group":
            attempt["join_verify"] = prepared["group_verifies"][sid]
            attempt["group_lease_ids"] = list(prepared["lease_ids"])
            attempt["group_landed_oid"] = prepared["landed_oid"]
        else:
            attempt["join_verify"] = prepared["verify"]
    if failure is not None:
        item = run["slices"][failure["slice_id"]]
        row = leases.require_owner(run, item, failure["lease_id"], "SUBMITTED")
        leases.transition(row, "ESCALATED", failure["reason"])
        for key in ("join_verify", "failure_attribution"):
            if failure[key] is not None:
                latest(item)[key] = failure[key]
        rows = [*rows, row]
    reported = next((row for row in rows if row["lease_id"] == report_id), None)
    if reported:
        run["slices"][reported["slice_id"]]["reported"] = True
    if prepared is not None:
        prepared.pop("first_failure", None)
        _landing._finish_landing(repo, state, run, prepared)
    else:
        leases.save_run(state, run)
    return wait_receipt(run, leases.projected(reported)) if reported else None


def _journal_rows(run, pending):
    if pending.get("mode") == "absorb_group":
        rows = run.get("publication_leases", ())
        ids = [row["lease_id"] for row in rows]
        if (len(ids) < 2 or len(set(ids)) != len(ids) or ids != pending["lease_ids"]
                or {row["slice_id"] for row in rows} != set(pending["group_verifies"])):
            raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
        return rows
    rows = [row for item in run["slices"].values()
            if (row := item.get("lease")) and row["lease_id"] == pending["lease_id"]]
    if len(rows) != 1 or pending["slice_heads"].get(rows[0]["slice_id"]) != pending["landed_oid"]:
        raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
    return rows


def _journal_attempt(run, sid, lease_id):
    item = run["slices"][sid]
    row = leases.require_owner(run, item, lease_id, "SUBMITTED")
    attempt = latest(item)
    if (not attempt or attempt.get("lease_id") != lease_id or attempt["generation"] != row["generation"]
            or attempt["pinned_oid"] != row["candidate_oid"]):
        raise BbxError("lease", "LEASE_MISMATCH", sid)
    return attempt


def _recover_landing(repo, state, run, stack, *, abort_sid=None):
    """Lock the complete run journal before selecting any caller's receipt."""
    pending = leases.absorption_journal(run)
    rows = _journal_rows(run, pending) if pending else ()
    failure = pending.get("first_failure") if pending else None
    affected = {row["slice_id"] for row in rows}
    if failure:
        affected.add(failure["slice_id"])
    for sid in sorted(affected | ({abort_sid} if abort_sid is not None else set())):
        stack.enter_context(state.slice_lock(run["run_id"], sid))
    if not pending:
        return False
    for row in rows:
        sid = row["slice_id"]
        item = run["slices"][sid]
        if sid not in pending["slice_heads"] or (pending.get("mode") == "absorb_group" and item.get("lease")):
            raise BbxError("lease", "LEASE_MISMATCH", sid)
        item["lease"] = row
        attempt = _journal_attempt(run, sid, row["lease_id"])
        for key in ("join_verify", "group_lease_ids", "group_landed_oid"):
            attempt.pop(key, None)
    if failure:
        sid = failure["slice_id"]
        if sid in pending["slice_heads"]:
            raise BbxError("lease", "LEASE_MISMATCH", sid)
        _journal_attempt(run, sid, failure["lease_id"])
    _landing._check_instance(state, run["target_ref"], run["instance_id"])
    if not _landing.reconcile_landing(repo, state, run):
        return False
    _settle(repo, state, run, pending, rows, failure)
    return abort_sid in affected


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
            if cur_tip != tip:
                _check_pins(repo, cur_tip, row, attempt)
            merged = _landing._replay(repo, cur_tip, run_snap["base_sha"], source, attempt["spec"]["scope"])
        except BbxError as exc:
            if exc.code not in ("BATCH_CONFLICT", "EMPTY_DELTA", "API_PIN_DRIFT"):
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
        orig = run_snap["slices"][sid]
        _, draft, owned = _owned(state, current, sid, orig["lease"]["lease_id"])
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
    with state.policy_lock(), state.run_lock(run_id), ExitStack() as stack:
        run = state.run(run_id)
        if pending_landing(run):
            if not leases.absorption_journal(run):
                raise BbxError("lease", "LANDING_PENDING", run_id)
            _recover_landing(repo, state, run, stack)
            return "done", None
        target_row = run["slices"][target_sid].get("lease")
        if not target_row or target_row["lease_id"] != target_id:
            raise BbxError("lease", "LEASE_MISMATCH", target_sid)
        if target_row["state"] != "SUBMITTED":
            stack.enter_context(state.slice_lock(run_id, target_sid))
            _, target_item, target_row = _owned(state, run, target_sid, target_id)
            if target_row["state"] not in ("ESCALATED", "ABSORBED"):
                raise BbxError("lease", "LEASE_MISMATCH", target_sid)
            if not target_item.get("reported"):
                target_item["reported"] = True
                leases.save_run(state, run)
            return "done", wait_receipt(run, leases.projected(target_row))
        g_sids = [sid for sid in run["planned_slices"]
                  if (r := run["slices"][sid].get("lease")) and r["state"] == "SUBMITTED"]
        for sid in sorted(g_sids):
            stack.enter_context(state.slice_lock(run_id, sid))
        validated, tip, protect = [], None, None
        for sid in g_sids:
            _, item, row = _owned(state, run, sid, run["slices"][sid]["lease"]["lease_id"])
            checked = _validate(repo, state, run, item, row, mark_reported=(sid == target_sid))
            if checked is None:
                if sid == target_sid:
                    return "done", wait_receipt(run, leases.projected(row))
                continue
            if validated and checked != (tip, protect):
                raise BbxError("lease", "BRANCH_CAS_FAILED", run["target_ref"])
            tip, protect = checked
            validated.append(sid)
        g.needs_checkout_update(run["child_wt"], run["target_ref"], tip, tip, recovering=False)
        return "ready", (run, validated, tip, protect)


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
        slices = current["slices"]
        rows = [slices[c.slice_id]["lease"] for c in healthy]
        report_id = lease.lease_id if wanted else slices[involved[0]]["lease"]["lease_id"]
        failure = None
        if failed_info is not None:
            sid, reason, verify, attribution = failed_info
            failure = {"slice_id": sid, "lease_id": slices[sid]["lease"]["lease_id"], "reason": reason,
                       "join_verify": verify, "failure_attribution": attribution}
        prepared = _prepared_record(current, tip, healthy, group_results) if healthy else None
        if prepared is not None:
            _landing._check_landing_protection(repo, current, prepared, protect)
            if failure is not None:
                # The failed lease stays reserved until the prefix is known to be published.
                prepared["first_failure"] = failure

            def record():
                if len(healthy) >= 2:
                    current["publication_leases"] = [slices[c.slice_id].pop("lease") for c in healthy]
                _landing.record_landing(repo, state, current, prepared)

            g.advance(repo, current["target_ref"], tip, prepared["landed_oid"],
                      verify=tuple((c.ref, c.source_oid) for c in healthy), require_checkout=True, record=record)
        return _settle(repo, state, current, prepared, rows, failure, report_id)
