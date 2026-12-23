"""Durable batch admission, job-host ownership and verified single-slice absorption."""

from collections.abc import Mapping
from dataclasses import asdict, replace
import math
import os
from time import monotonic, sleep
from uuid import uuid4

from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, StopConfirmation
from contracts.ports.worktree_contract import (
    DEFAULT_WAIT_TIMEOUT_SEC, OPEN_LEASE_STATES, LeaseTicket, SubmitResult, TicketBinding,
)
from vocab import BbxError, parse_run_id, short_branch_name

from . import _budget, _candidate_tree, _delivery, _git as g, _jj_backend as jj, _lease_state as leases, _verify
from . import _records
from ._rounds import RoundRequest, _stop_attempt, _worker_policy
from ._spec import _manifest, _work_slices, latest, missing_spec


def _binding(row):
    return {key: row[key] for key in ("request_id", "lease_id", "generation", "instance_id", "run_id",
                                      "slice_id", "attempt_id", "pool_instance_id", "thread_id", "turn_id")}


def _never_dispatched(run, item, row):
    # Claim, authorization and abort serialize on the same slice lock. Once an
    # attempt is authorized, a missing binding cannot exclude an in-flight RPC.
    if any(row[k] is not None for k in ("pool_instance_id", "thread_id", "turn_id")):
        return False
    attempt = latest(item)
    if attempt and (attempt.get("lease_id") != row["lease_id"] or attempt.get("generation") != row["generation"]
                    or attempt.get("attempt_states") != {}):
        return False
    if "request" not in run or "recovery" in item:
        # Batch and recovery workers acquire their lease with the round's own budget.
        if (not attempt or attempt.get("dispatch_kind") != "worker"
                or attempt.get("budget", {}).get("attempt_id") != row["attempt_id"]):
            return False
        return "owner_pid" not in attempt or (
            attempt["owner_pid"] == row["job_pid"] and _host_exited(row["job_pid"])
        )
    if item.get("reservation", {}).get("attempt_id") != row["attempt_id"]:
        return False
    if "claimed" not in item:
        return not item["rounds"]
    return item["claimed"] is True and len(item["rounds"]) <= 1 and _host_exited(row["job_pid"])


def _host_exited(pid):
    if type(pid) is int and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (OSError, OverflowError):
            pass
    return False


def _refund_unstarted(item, row, proof):
    # Only the first reservation enters the queue. Tier retries run inside an active slot.
    attempt = latest(item)
    key = row["attempt_id"]
    identity = AttemptIdentity(row["request_id"], key, row["lease_id"], row["generation"])
    if (not proof.proves_unstarted(identity) or not attempt or attempt["dispatch_kind"] != "worker"
            or attempt.get("lease_id") != row["lease_id"] or attempt.get("generation") != row["generation"]
            or attempt["budget"]["attempt_id"] != key or len(attempt["attempt_states"]) != 1
            or attempt["attempt_states"].get(key) not in ("authorized", "unknown")):
        return False
    attempt["attempt_states"][key] = "unused"
    _budget.update_usage(item, attempt)
    return True


def _ticket(row):
    return LeaseTicket(**{key: row[key] for key in (
        "lease_id", "request_id", "branch", "instance_id", "run_id", "slice_id", "generation", "state",
        "attempt_id",
    )}, binding=TicketBinding(**_binding(row)))


def _replay_receipt(run, request_id, warning):
    try:
        receipt = run["request"]["receipt"]
        tickets = tuple(LeaseTicket(**{**row, "binding": TicketBinding(**row["binding"])})
                        for row in receipt["tickets"])
        result = SubmitResult(**{**receipt, "tickets": tickets}, replayed=True, lease_index_warning=warning)
    except (KeyError, TypeError) as exc:
        raise BbxError("submit", "INVALID_JOB_RECEIPT") from exc
    if (result.request_id != request_id or result.run_id != run["run_id"]
            or [ticket.slice_id for ticket in tickets] != run["planned_slices"]
            or any(ticket.instance_id != run["instance_id"] or ticket.branch != short_branch_name(run["target_ref"])
                   for ticket in tickets)):
        raise BbxError("submit", "INVALID_JOB_RECEIPT")
    return result


def _locate(state, lease_id, target=None):
    for run in leases.runs(state):
        if target is None or run["target_ref"] == target:
            for sid, item in run["slices"].items():
                if (row := item.get("lease")) and row["lease_id"] == lease_id:
                    return run["run_id"], sid
    raise BbxError("lease", "LEASE_NOT_FOUND", str(lease_id))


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


def _register(engine, repo, state, run, inputs, request_id, model, effort, maximum):
    snapshot = _delivery._check_instance(state, run["target_ref"], run["instance_id"])
    contract = snapshot.contract
    if _budget.parallel_limit_reached(state, run, len(inputs)):
        raise BbxError("budget", "BUDGET_PARALLEL_EXCEEDED")
    occupied = leases.occupied_scopes(state, run["target_ref"])
    tickets = []
    for sid in run["planned_slices"]:
        item = run["slices"][sid]
        if missing := missing_spec(item["spec"]):
            raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))
        scope = item["spec"]["scope"]["allowed"]
        occupied.append(leases.check_scope(scope, occupied))
        pins = _delivery.read_pins(repo, run["base_sha"], inputs[sid])
        request = RoundRequest(repo, state, run["run_id"], sid, model=model, effort=effort)
        policy = _worker_policy(request, run, item)
        _budget.check_budget(contract, policy.model, policy.effort, maximum)
        budget = _budget.envelope(run, item, policy.model, policy.effort, maximum, contract)
        row = leases.new_lease(run, item, request_id, budget.attempt_id, pins)
        item["reservation"] = asdict(budget)
        item["reserved_effort"] = policy.effort
        tickets.append(_ticket(row))
    for ticket in tickets:
        events = engine._rounds.worker_events
        _budget.preflight(events, repo, ticket.attempt_id)
        run["slices"][ticket.slice_id]["preflight_reserved"] = events is not None
    return tickets


class LeaseKernel:
    """The composition root launches hosts only for a fresh registration."""

    def submit(self, repo, *, branch, request_id, slices, run_id=None, model=None, effort=None,
               max_attempts=None, default_verify_cmd=None, agy_session_dir=None) -> SubmitResult:
        repo, state = g.repository(repo)
        target = _delivery.child_ref(branch)
        if not isinstance(request_id, str) or not request_id.strip():
            raise BbxError("lease", "BAD_REQUEST_ID")
        try:
            fingerprint = leases.digest([target, run_id, slices, model, effort, max_attempts,
                                         default_verify_cmd, agy_session_dir])
        except (TypeError, ValueError) as exc:
            raise BbxError("lease", "INVALID_REQUEST", str(exc)) from exc
        run_id = parse_run_id(uuid4().hex if run_id is None else run_id, phase="submit")
        with _delivery.branch_policy(repo, state, target, run_id=run_id):
            _records.require_active_branch(state, target)
            for other in leases.runs(state):
                prior = other.get("request")
                if prior and prior["request_id"] == request_id:
                    if prior["sha256"] != fingerprint:
                        raise BbxError("lease", "REQUEST_CONFLICT", request_id)
                    _records.require_active_branch(state, target, run=other)
                    warning = leases.project_leases(state, other)
                    return _replay_receipt(other, request_id, warning)
            maximum = 1 if max_attempts is None else max_attempts
            if type(maximum) is not int or maximum < 1:
                raise BbxError("lease", "INVALID_MAX_ATTEMPTS")
            if not isinstance(slices, (tuple, list)) or not all(isinstance(s, Mapping) for s in slices):
                raise BbxError("lease", "INVALID_SLICES")
            specs = [dict(s) for s in slices]
            pins = [s.pop("read_pins", ()) for s in specs]
            manifest = _manifest(repo, _work_slices(specs, default_verify_cmd, agy_session_dir), run_id)
            jj.require_version()
            run = self._init_run(repo, state, run_id, target, "", manifest, persist=False)
            tickets = _register(self, repo, state, run, dict(zip(manifest, pins)), request_id, model, effort, maximum)
            result = SubmitResult(request_id, run_id, tuple(tickets), replayed=False)
            receipt = {"ok": result.ok, "request_id": request_id, "run_id": run_id,
                       "tickets": [asdict(ticket) for ticket in tickets]}
            run["request"] = {"request_id": request_id, "sha256": fingerprint, "receipt": receipt}
            warning = leases.save_run(state, run)

        return replace(result, lease_index_warning=warning)

    def open_leases(self, repo, branch):
        _, state = g.repository(repo)
        return leases.open_for(state, _delivery.child_ref(branch))

    def run_job(self, repo, *, lease_id, generation):
        """Claim once, before creating the workspace or authorizing a turn."""
        if not isinstance(lease_id, str) or not lease_id.strip() or type(generation) is not int or generation < 1:
            raise BbxError("lease", "LEASE_MISMATCH")
        repo, state = g.repository(repo)
        run_id, sid = _locate(state, lease_id)
        with state.slice_transaction(run_id, sid):
            run, item, row = _load(state, run_id, sid, lease_id)
            # Until claim the recorded PID belongs to the submitting CLI, which may already have exited.
            if ("request" not in run or "reservation" not in item or row["state"] != "ACTIVE"
                    or item.get("claimed") or row["generation"] != generation):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            item["claimed"] = True
            row["job_pid"] = os.getpid()
            leases.save_run(state, run)
        try:
            jj.create_worker(repo, state, run, item, self._fence)
            budget = item["reservation"]
            return self._rounds.run(RoundRequest(
                repo, state, run_id, sid, lease_id=lease_id, model=budget["frozen_model"],
                effort=item["reserved_effort"], max_attempts=budget["max_attempts"],
            ))
        except BaseException as exc:
            with state.slice_transaction(run_id, sid):
                run, item, row = _load(state, run_id, sid, lease_id)
                if row["state"] == "ACTIVE":
                    attempt = latest(item)
                    # The runner cannot start until reserve_attempt publishes authorization.
                    unstarted = attempt is None or (
                        attempt.get("lease_id") == lease_id and attempt.get("attempt_states") == {}
                    )
                    if (item.get("claimed") and row["job_pid"] == os.getpid()
                            and not row["pool_instance_id"] and unstarted):
                        detail = exc.code if isinstance(exc, BbxError) else "JOB_INTERRUPTED"
                        leases.transition(row, "ESCALATED", detail)
                    else:
                        leases.transition(row, "UNKNOWN", "JOB_INTERRUPTED")
                    leases.save_run(state, run)
            raise

    def worker_request_id(self, request):
        """Join a worker authorization to its immutable request before pool dispatch."""
        _, state = g.repository(request.repo)
        run_id, sid = _locate(state, request.lease_id)
        with state.slice_transaction(run_id, sid):
            _, item, row = _load(state, run_id, sid, request.lease_id)
            attempt = latest(item)
            if (row["state"] != "ACTIVE" or row["generation"] != request.generation
                    or row["attempt_id"] != request.budget.attempt_id or not attempt
                    or attempt.get("owner_pid") != os.getpid()
                    or attempt["attempt_states"].get(row["attempt_id"]) != "authorized"):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            return row["request_id"]

    def bind_lease(self, repo, binding: PoolBinding, *, attempt_id=None):
        """Persist pool evidence as soon as the host knows the live turn."""
        _, state = g.repository(repo)
        run_id, sid = _locate(state, binding.lease_id)
        with state.slice_transaction(run_id, sid):
            run, item, row = _load(state, run_id, sid, binding.lease_id)
            # Abort may fence the host between authorization and the pool acknowledgement.
            attempt = latest(item)
            late = (row["state"] == "UNKNOWN" and binding.thread_id and binding.turn_id
                    and attempt and attempt["state"] == "started" and attempt.get("owner_pid") == os.getpid()
                    and attempt.get("lease_id") == binding.lease_id and attempt["generation"] == binding.generation
                    and attempt["budget"]["attempt_id"] == row["attempt_id"]
                    and attempt["attempt_states"].get(attempt_id) == "authorized")
            if ((not late and leases.projected(row).state != "ACTIVE") or row["generation"] != binding.generation
                    or type(binding.generation) is not int or not binding.pool_instance_id):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            leases.bind(row, binding.pool_instance_id, binding.thread_id, binding.turn_id)
            leases.save_run(state, run)

    def abort_lease(self, repo, *, branch, lease_id, reason="", confirm_stopped=None):
        repo, state = g.repository(repo)
        target = _delivery.child_ref(branch)
        run_id, sid = _locate(state, lease_id, target)
        with state.slice_transaction(run_id, sid):
            run, item, row = _load(state, run_id, sid, lease_id)
            if (run["pending_landing"] or {}).get("lease_id") == lease_id:
                if completed := _recover_landing(repo, state, run, row):
                    return completed
            if row["state"] not in OPEN_LEASE_STATES:
                return {"ok": row["state"] == "ABORTED", **row}
            attempt = latest(item)
            if attempt and attempt["dispatch_kind"] == "reverify":
                # A local verifier has no pool turn. Fence its final save until
                # the host unwinds the round or its process is proven gone.
                if (attempt.get("lease_id") != lease_id or attempt.get("generation") != row["generation"]
                        or ("owner_pid" in attempt and attempt["owner_pid"] != row["job_pid"])):
                    raise BbxError("lease", "LEASE_MISMATCH", sid)
                stopped = "owner_pid" not in attempt or _host_exited(row["job_pid"])
                if stopped:
                    _stop_attempt(attempt)
                leases.transition(row, "ABORTED" if stopped else "UNKNOWN", reason)
                leases.save_run(state, run)
                return {"ok": stopped, **row}
            if row["state"] == "SUBMITTED" or _never_dispatched(run, item, row):
                if attempt and attempt.get("lease_id") == lease_id:
                    _stop_attempt(attempt)
                leases.transition(row, "ABORTED", reason)
                leases.save_run(state, run)
                return {"ok": True, **row}
            # Fence all further starts, results and exports before asking the pool.
            leases.transition(row, "UNKNOWN", reason)
            leases.save_run(state, run)
            binding = _binding(row)
            if attempt and attempt.get("lease_id") == lease_id:
                # JSON keys are sorted on disk. Reservations use consecutive numeric suffixes.
                count = len(attempt["attempt_states"])
                if count > 1:
                    binding["attempt_id"] = f"{row['attempt_id']}:{count}"
        try:
            proof = confirm_stopped(dict(binding)) if confirm_stopped else None
        except Exception:
            proof = None
        confirmed = (isinstance(proof, StopConfirmation) and proof.confirmed is True
                     and all(not row[k] or getattr(proof, k) == row[k]
                             for k in ("pool_instance_id", "thread_id", "turn_id")))
        if not confirmed:
            return {"ok": False, **row}
        with state.slice_transaction(run_id, sid):
            run, item, current = _load(state, run_id, sid, lease_id)
            if current != row:
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            if proof.reason == "not_started" or proof.unstarted is not None:
                if not _refund_unstarted(item, current, proof):
                    return {"ok": False, **current}
            leases.bind(current, proof.pool_instance_id, proof.thread_id, proof.turn_id)
            leases.transition(current, "ABORTED", reason)
            if (attempt := latest(item)) and attempt.get("lease_id") == lease_id:
                _stop_attempt(attempt)
            leases.save_run(state, run)
            return {"ok": True, **current}

    def wait_any(self, repo, *, branch, lease_ids=(), timeout_sec=DEFAULT_WAIT_TIMEOUT_SEC):
        repo, state = g.repository(repo)
        target = _delivery.child_ref(branch)
        if type(timeout_sec) not in (int, float) or not math.isfinite(timeout_sec) or timeout_sec < 0:
            raise BbxError("lease", "BAD_WAIT_TIMEOUT")
        if not isinstance(lease_ids, (tuple, list)) or not all(isinstance(key, str) for key in lease_ids):
            raise BbxError("lease", "BAD_LEASE_IDS")
        wanted = set(lease_ids)
        deadline = monotonic() + timeout_sec
        while True:
            delegation = _records.require_active_branch(state, target)
            instance_id = delegation.child_instance_id if delegation else _records.instance(state, target)
            expired = monotonic() >= deadline
            found = []
            for run in leases.runs(state):
                if run["target_ref"] != target or "request" not in run:
                    continue
                if run["instance_id"] != instance_id:
                    continue
                for item in run["slices"].values():
                    if not (row := item.get("lease")):
                        continue
                    unreported = row["state"] == "ESCALATED" and not item.get("reported")
                    if row["lease_id"] in wanted or not wanted and (row["state"] in OPEN_LEASE_STATES or unreported):
                        # Until claim the PID belongs to the submitter. Allow the detached
                        # host to take over within this wait's budget, including a final poll.
                        awaiting_claim = "reservation" in item and not item.get("claimed")
                        lease = leases.projected(row, check_pid=expired or not awaiting_claim)
                        if (run["pending_landing"] or {}).get("lease_id") == row["lease_id"]:
                            found.insert(0, lease)
                        else:
                            found.append(lease)
            if wanted - {row.lease_id for row in found}:
                raise BbxError("lease", "LEASE_NOT_FOUND")
            for row in found:
                if row.state == "SUBMITTED":
                    return _absorb(repo, state, row)
            for row in found:
                if row.state != "ACTIVE":
                    if row.state == "UNKNOWN":
                        row = _park_lost(state, row)
                        if row is None:
                            continue
                    if row.state == "ESCALATED":
                        with state.slice_transaction(row.run_id, row.slice_id):
                            run, item, _ = _load(state, row.run_id, row.slice_id, row.lease_id)
                            if not delegation and _records.instance(state, target) != row.instance_id:
                                raise BbxError("lease", "BRANCH_INSTANCE_MISMATCH", target)
                            item["reported"] = True
                            leases.save_run(state, run)
                    return {"ok": row.state == "ABSORBED", **asdict(row)}
            if expired or not found:
                return {"ok": True, "timed_out": bool(found), "pending": [row.lease_id for row in found]}
            remaining = deadline - monotonic()
            if remaining > 0:
                sleep(min(remaining, 0.1))


def _park_lost(state, lease):
    with state.slice_transaction(lease.run_id, lease.slice_id):
        run, item, row = _load(state, lease.run_id, lease.slice_id, lease.lease_id)
        current = leases.projected(row)
        if current.state != "UNKNOWN":
            return None  # Claim or settlement raced the unlocked scan.
        # Before handoff a missing submitter is only a projection. The original host can still claim.
        if item.get("claimed") and row["state"] == "ACTIVE":
            leases.transition(row, "UNKNOWN", "JOB_HOST_LOST")
            leases.save_run(state, run)
            return leases.projected(row)
        return current


def _validate(repo, state, run, item, row):
    sid = item["slice_id"]
    _records.require_active_branch(state, run["target_ref"], run=run, scope=row["write_scope"])
    leases.require_owner(run, item, row["lease_id"], "SUBMITTED")
    snapshot = _delivery._check_instance(state, run["target_ref"], run["instance_id"])
    if snapshot.contract_version != run["contract_version"]:
        raise BbxError("lease", "BRANCH_CONTRACT_CHANGED", sid)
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
    checkout = _delivery.registered_child(repo, state, target)
    if not checkout or str(checkout) != run["child_wt"]:
        raise BbxError("lease", "WORKTREE_MISMATCH", target)
    _delivery.read_pins(repo, tip, row["read_pins"])
    return tip, snapshot.contract.protect


def _finish(repo, state, run, row, prepared):
    leases.transition(row, "ABSORBED")
    _delivery._finish_landing(repo, state, run, prepared)
    return {"ok": True, **row, "landed_oid": prepared["landed_oid"], "verify": prepared["verify"]}


def _recover_landing(repo, state, run, row):
    """Resolve the WAL before applying today's branch contract to any new publication."""
    pending = run["pending_landing"]
    if pending.get("lease_id") != row["lease_id"]:
        raise BbxError("lease", "LANDING_PENDING", run["run_id"])
    if (row["state"] != "SUBMITTED"
            or pending["slice_heads"].get(row["slice_id"]) != pending["landed_oid"]):
        raise BbxError("lease", "LEASE_MISMATCH", row["slice_id"])
    if _delivery.reconcile_landing(repo, state, run):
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
        tip, protect = _validate(repo, state, run, item, row)
        g.needs_checkout_update(run["child_wt"], run["target_ref"], tip, tip, recovering=False)

    attempt = latest(item)
    source = row["candidate_oid"]
    ref = g.imported_ref(run_id, sid)
    if g.ref_oid(repo, ref) != source:
        raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
    _candidate_tree.audit(repo, run, item, attempt)

    def recheck():
        current, draft, owned = _load(state, run_id, sid, key)
        if (draft != item or current["pending_landing"] or current["partial_landed"] != run["partial_landed"]
                or current["target_ref"] != run["target_ref"] or current["landed"]):
            raise BbxError("lease", "LEASE_MISMATCH", sid)
        if _validate(repo, state, current, draft, owned) != (tip, protect):
            raise BbxError("lease", "BRANCH_CAS_FAILED", run["target_ref"])
        if g.ref_oid(repo, ref) != source:
            raise BbxError("lease", "CANDIDATE_MISMATCH", sid)
        return current, draft, owned

    try:
        merged = _delivery._replay(repo, tip, run["base_sha"], source, attempt["spec"]["scope"])
    except BbxError as exc:
        if exc.code != "BATCH_CONFLICT":
            raise
        with state.slice_transaction(run_id, sid):
            current, draft, owned = recheck()
            leases.transition(owned, "ESCALATED", exc.code)
            draft["reported"] = True
            leases.save_run(state, current)
            return {"ok": False, **owned, "reason": exc.code}

    prior = run.get("partial_landed") or {}
    heads = {**prior.get("slice_heads", {}), sid: merged}
    prepared = {
        "lease_id": key, "current_tip": tip, "target_ref": run["target_ref"], "landed_oid": merged,
        "slice_heads": heads, "partial": len(heads) < len(run["slices"]), "advanced": True,
        "commit_map": [*prior.get("commit_map", ()), {"slice_id": sid, "source_oid": source, "landed_oid": merged}],
    }
    _delivery._check_landing_protection(repo, run, prepared, protect)
    verified = _verify.verify(repo, merged, attempt["spec"]["verify_cmd"])
    prepared["verify"] = asdict(verified)

    with state.slice_transaction(run_id, sid):
        current, draft, owned = recheck()

        if not verified.ok:
            leases.transition(owned, "ESCALATED", verified.reason)
            draft["reported"] = True
            leases.save_run(state, current)
            return {"ok": False, **owned, "verify": prepared["verify"], "reason": verified.reason}

        def record():
            current.update(pending_landing=prepared, prepared_oid=merged)
            leases.save_run(state, current)
            g.publish_ref(repo, _delivery.prepared_ref(current), merged)

        g.advance(repo, run["target_ref"], tip, merged, verify=((ref, source),), require_checkout=True,
                  record=record)
        return _finish(repo, state, current, owned, prepared)
