"""Durable batch admission, job-host ownership and verified single-slice absorption."""

from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import asdict, replace
import os
import sys
from time import monotonic, sleep
from uuid import uuid4

from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, StopConfirmation
from contracts.ports.worktree_contract import (
    DEFAULT_WAIT_TIMEOUT_SEC, OPEN_LEASE_STATES, LeaseTicket, SubmitResult, TicketBinding,
)
from vocab import RUN_LOCKS_SUBDIR, BbxError, parse_run_id

from . import _budget, _journals, _landing, _snapshots, _lease_state as leases
from ._status import wait_receipt
from ._absorb import _absorb, _load, _recover_landing
from ._camp import WorkerCamp, _replay_receipt, _static_receipt
from ._state import read_json
from . import _records
from ._lease_state import host_exited as _host_exited, lease_binding as _binding, locate_lease as _locate, pending_leases as _pending_leases
from ._rounds import RoundRequest, _stop_attempt, _worker_policy
from ._spec import _manifest, _work_slices, latest, missing_spec


def _never_dispatched(run, item, row):
    # Claim, authorization and abort serialize on the same slice lock. Once an
    # attempt is authorized, a missing binding cannot exclude an in-flight RPC.
    if any(row[k] is not None for k in ("pool_instance_id", "thread_id", "turn_id")):
        return False
    attempt = latest(item)
    if attempt and (attempt.get("lease_id") != row["lease_id"] or attempt.get("generation") != row["generation"]
                    or attempt.get("attempt_states") != {} or attempt.get("context_attempt_states")):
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
    # GO and abort serialize on the run lock. A handed-off camp cannot
    # dispatch a ticket before publishing camp_started.
    if "claimed" not in item or ("camp_pid" in run and not run.get("camp_started")):
        return not item["rounds"]
    return item["claimed"] is True and len(item["rounds"]) <= 1 and (
        item.get("host_released") is True or _host_exited(row["job_pid"])
    )


def _unstarted_identity(attempt, row):
    """Only the current reservation can authorize a fence or receive a refund."""
    if (not attempt or attempt["dispatch_kind"] != "worker" or row["turn_id"] is not None
            or attempt.get("lease_id") != row["lease_id"] or type(attempt.get("generation")) is not int
            or attempt["generation"] != row["generation"] or attempt["budget"]["attempt_id"] != row["attempt_id"]
            or not attempt["attempt_states"]):
        return None
    states = _budget.all_attempt_states(attempt)
    *previous, key = _budget.authorizations(attempt)
    settled_child = (row["attempt_id"] in previous and attempt.get("context_rounds")
                     and states.get(key) == "unused")
    if (any(states.get(identity) != "started" for identity in previous)
            or not settled_child and states.get(key) not in ("authorized", "unknown")):
        return None
    return AttemptIdentity(row["request_id"], key, row["lease_id"], row["generation"])


def _settle_unstarted(item, row, proof):
    attempt = latest(item)
    identity = _unstarted_identity(attempt, row)
    if not identity or not proof.proves_unstarted(identity):
        return False
    # A continuation can already be settled when the host loses the terminal save.
    if _budget.all_attempt_states(attempt)[identity.attempt_id] != "unused":
        _budget.set_attempt_state(attempt, identity.attempt_id, "unused")
        _budget.update_usage(item, attempt)
    return True


def _stop_binding(row, attempt):
    binding = _binding(row)
    prior = []
    if attempt and attempt.get("lease_id") == row["lease_id"] and (states := _budget.all_attempt_states(attempt)):
        ordered = _budget.authorizations(attempt)
        if (attempt.get("context_rounds") or attempt.get("context_attempt_states")) and set(ordered) != states.keys():
            raise BbxError("lease", "LEASE_MISMATCH", row["slice_id"])
        *keys, binding["attempt_id"] = ordered
        prior = [(key, attempt.get("prior_turn_ids", {}).get(key)) for key in keys]
        if prior and row["turn_id"] is None:
            binding["thread_id"] = None
    if _unstarted_identity(attempt, row):
        if prior:
            # Only the predecessors are bound. Fence this authorization by full ticket identity.
            binding["pool_instance_id"] = None
        binding["runner_authority"] = attempt.get("runner_authority")
        binding["host_exited"] = _host_exited(row["job_pid"]) and (
            "owner_pid" not in attempt or _host_exited(attempt["owner_pid"])
        )
    return binding, prior


def _stop_proof(confirm, row, binding, prior):
    proof = confirm(binding)
    if not isinstance(proof, StopConfirmation) or proof.confirmed is not True:
        return None
    expected_pool = binding["pool_instance_id"] if proof.reason == "not_started" else row["pool_instance_id"]
    if expected_pool and expected_pool != proof.pool_instance_id:
        return None
    if proof.reason != "not_started" and any(
            row[k] and getattr(proof, k) != row[k] for k in ("thread_id", "turn_id")):
        return None
    if prior and proof.reason != "not_started" and (
            not proof.turn_id or any(proof.turn_id == previous for _, previous in prior)):
        return None
    for key, turn_id in prior:
        previous = dict(_binding(row), attempt_id=key, turn_id=turn_id)
        stopped = confirm(previous)
        if (not isinstance(stopped, StopConfirmation) or stopped.confirmed is not True
                or stopped.reason not in ("stopped", "pool_exited") or stopped.unstarted is not None
                or stopped.pool_instance_id != row["pool_instance_id"] or not stopped.turn_id
                or turn_id and stopped.turn_id != turn_id
                or not stopped.thread_id or stopped.thread_id != row["thread_id"]):
            return None
    return proof


def _ticket(row):
    return LeaseTicket(**{key: row[key] for key in (
        "lease_id", "request_id", "branch", "instance_id", "run_id", "slice_id", "generation", "state",
        "attempt_id",
    )}, binding=TicketBinding(**_binding(row)))


def _checked_items(values, kind, error):
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise BbxError("lease", error)
    for value in values:
        if not isinstance(value, kind):
            raise BbxError("lease", error)
        yield value


def _request_run(runs, request_id):
    for run in runs:
        if (request := run.get("request")) and request["request_id"] == request_id:
            return run
    return None


def _check_fingerprint(request, request_id, fingerprint):
    if request.get("sha256") != fingerprint:
        raise BbxError("lease", "REQUEST_CONFLICT", request_id)


def _publish_submit(state, run, result, *, indexed=False):
    """The durable run grants launch authority even if a projection cannot be written."""
    warning = leases.project_leases(state, run) if result.replayed else leases.save_run(state, run)
    warnings = [warning] if warning else []
    if not result.replayed:
        # Only a committed new batch supersedes unread successes. A failure to
        # update an older run must not strand the newly committed tickets.
        try:
            leases.retire_reported_absorbed(state, run["target_ref"], run["instance_id"],
                                            exclude_run_id=run["run_id"])
        except (BbxError, OSError) as exc:
            reason = exc.code if isinstance(exc, BbxError) else type(exc).__name__
            warnings.append(f"RECEIPT_RETIRE_FAILED:{reason}")
    if not indexed:
        try:
            state.index_request(run["request"])
        except OSError as exc:
            warnings.append(f"REQUEST_INDEX_WRITE_FAILED:{type(exc).__name__}")
    return replace(result, lease_index_warning=" ".join(warnings) or None)


def _replay_request(state, target, request_id, fingerprint):
    indexed = read_json(state.request_path(request_id))
    if indexed is not None:
        _check_fingerprint(indexed, request_id, fingerprint)
        receipt = _static_receipt(indexed, request_id, target)
        rid = parse_run_id(receipt.run_id)
        hot = read_json(state.subdir(RUN_LOCKS_SUBDIR) / f"{rid}.json")
        if hot is None:
            return receipt
        if hot.get("request") != indexed or hot.get("run_id") != rid:
            raise BbxError("submit", "INVALID_JOB_RECEIPT", rid)
    else:
        hot = _request_run(state.hot_runs(), request_id)
    run = hot or _request_run(state.iter_archived_runs(), request_id)
    if run is None:
        return None
    _check_fingerprint(run["request"], request_id, fingerprint)
    if run["target_ref"] != target:
        raise BbxError("submit", "INVALID_JOB_RECEIPT", run["run_id"])
    receipt = _replay_receipt(run, request_id, None)
    # A previous instance's admission is historical even while its run is hot.
    # Only the current instance can refresh live lease projections.
    if hot is None or run["instance_id"] != _records.instance(state, target):
        return receipt
    _records.require_active_branch(state, target, run=run)
    return _publish_submit(state, hot, receipt, indexed=indexed is not None)


def _register(engine, repo, state, run, inputs, request_id, model, effort, maximum):
    snapshot = _landing._check_instance(state, run["target_ref"], run["instance_id"])
    contract = snapshot.contract
    if _budget.parallel_limit_reached(state, run, len(inputs)):
        raise BbxError("budget", "BUDGET_PARALLEL_EXCEEDED")
    occupied = leases.occupied_scopes(state, run["target_ref"])
    tickets = []
    for sid in run["planned_slices"]:
        item = run["slices"][sid]
        if missing := missing_spec(run, item):
            raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))
        scope = item["spec"]["scope"]["allowed"]
        occupied.append(leases.check_scope(scope, occupied))
        pins = _snapshots.read_pins(repo, run["base_sha"], inputs[sid])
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
        if "edits" in run["slices"][ticket.slice_id]["spec"]:
            events = None
        _budget.preflight(events, repo, ticket.attempt_id)
        run["slices"][ticket.slice_id]["preflight_reserved"] = events is not None
    return tickets


def _abort_reverify(state, run, row, attempt, reason):
    lease_id, sid = row["lease_id"], row["slice_id"]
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


def _finish_abort(config, state, run, item, row, reason):
    attempt = latest(item)
    owned = attempt and attempt.get("lease_id") == row["lease_id"]
    if owned:
        _stop_attempt(attempt)
    leases.transition(row, "ABORTED", reason)
    leases.save_run(state, run)
    if owned:
        leases.retire_settled(config, item, attempt)
    return {"ok": True, **row}


class LeaseKernel(WorkerCamp):
    """The composition root launches hosts only for a fresh registration."""

    def submit(self, repo, *, branch, request_id, slices, run_id=None, model=None, effort=None,
               max_attempts=None, default_verify_cmd=None, agy_session_dir=None) -> SubmitResult:
        repo, state = self._repository(repo)
        target = _records.child_ref(branch)
        if not isinstance(request_id, str) or not request_id.strip():
            raise BbxError("lease", "BAD_REQUEST_ID")
        specs = [dict(s) for s in _checked_items(slices, Mapping, "INVALID_SLICES")]
        try:
            fingerprint = leases.digest([target, run_id, specs, model, effort, max_attempts,
                                         default_verify_cmd, agy_session_dir])
        except (TypeError, ValueError) as exc:
            raise BbxError("lease", "INVALID_REQUEST", str(exc)) from exc
        run_id = parse_run_id(uuid4().hex if run_id is None else run_id, phase="submit")
        with _journals.branch_policy(repo, state, target, run_id=run_id):
            _records.require_active_branch(state, target)
            if replay := _replay_request(state, target, request_id, fingerprint):
                return replay
            maximum = 1 if max_attempts is None else max_attempts
            if type(maximum) is not int or maximum < 1:
                raise BbxError("lease", "INVALID_MAX_ATTEMPTS")
            pins = [s.pop("read_pins", ()) for s in specs]
            manifest = _manifest(repo, _work_slices(specs, default_verify_cmd, agy_session_dir), run_id)
            run = self._init_run(repo, state, run_id, target, "", manifest, persist=False)
            tickets = _register(self, repo, state, run, dict(zip(manifest, pins)), request_id, model, effort, maximum)
            result = SubmitResult(request_id, run_id, tuple(tickets), replayed=False)
            receipt = {"ok": result.ok, "request_id": request_id, "run_id": run_id,
                       "tickets": [asdict(ticket) for ticket in tickets]}
            run["request"] = {"request_id": request_id, "sha256": fingerprint, "receipt": receipt}
            return _publish_submit(state, run, result)

    def settle_context_leases(self, confirm_stopped):
        """The publisher has drained all writers. Locators discover runs, never authorize a release."""
        for locator in leases.context_locators(self._config_dir):
            repo, state = self._repository(locator.repo)
            rid, sid, key = locator.run_id, locator.slice_id, locator.lease_id
            with state.slice_transaction(rid, sid):
                live = leases.rollback_attempt(self._config_dir, state, locator)
                if not live:
                    continue
                row, attempt = live
                if set(_budget.authorizations(attempt)) != _budget.all_attempt_states(attempt).keys():
                    raise BbxError("rollback", "CONTEXT_LEASE_PENDING", f"CONTEXT_LEASE_PENDING {key}")
            result = self.abort_lease(repo, branch=row["branch"], lease_id=key, reason="RUNTIME_ROLLBACK",
                                      confirm_stopped=confirm_stopped)
            if result["state"] != "ABORTED":
                raise BbxError("rollback", "CONTEXT_LEASE_PENDING", f"CONTEXT_LEASE_PENDING {key}")

    def open_leases(self, repo, branch):
        _, state = self._repository(repo)
        return leases.open_for(state, _records.child_ref(branch))

    def run_job(self, repo, *, lease_id, generation):
        """Claim once, before authorizing a turn."""
        if not isinstance(lease_id, str) or not lease_id.strip() or type(generation) is not int or generation < 1:
            raise BbxError("lease", "LEASE_MISMATCH")
        repo, state = self._repository(repo)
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
        return self._execute_job(repo, state, run, item)

    def worker_request_id(self, request):
        """Join a worker authorization to its immutable request before pool dispatch."""
        _, state = self._repository(request.repo)
        run_id, sid = _locate(state, request.lease_id)
        with state.slice_transaction(run_id, sid):
            _, item, row = _load(state, run_id, sid, request.lease_id)
            attempt = latest(item)
            if (row["state"] != "ACTIVE" or row["generation"] != request.generation
                    or not attempt or not attempt["attempt_states"]
                    or row["attempt_id"] != attempt["budget"]["attempt_id"]
                    or request.budget.attempt_id != _budget.authorizations(attempt)[-1]
                    or attempt.get("context_rounds") and (
                        not row["pool_instance_id"] or request.expected_pool_instance_id != row["pool_instance_id"]
                        or request.session_id != row["thread_id"])
                    or attempt.get("owner_pid") != os.getpid()
                    or _budget.all_attempt_states(attempt).get(request.budget.attempt_id) != "authorized"):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            return row["request_id"]

    def bind_lease(self, repo, binding: PoolBinding, *, attempt_id=None):
        """Persist pool evidence as soon as the host knows the live turn."""
        _, state = self._repository(repo)
        run_id, sid = _locate(state, binding.lease_id)
        with state.slice_transaction(run_id, sid):
            run, item, row = _load(state, run_id, sid, binding.lease_id)
            # Abort may fence the host between authorization and the pool acknowledgement.
            attempt = latest(item)
            if attempt and attempt.get("context_rounds") and attempt_id is None:
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            if attempt_id is not None and (
                    not attempt or not attempt["attempt_states"] or _budget.authorizations(attempt)[-1] != attempt_id
                    or _budget.all_attempt_states(attempt).get(attempt_id) != "authorized"
                    or binding.turn_id in attempt.get("prior_turn_ids", {}).values()):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            late = (row["state"] == "UNKNOWN" and binding.thread_id and binding.turn_id
                    and attempt and attempt["state"] == "started" and attempt.get("owner_pid") == os.getpid()
                    and attempt.get("lease_id") == binding.lease_id and attempt["generation"] == binding.generation
                    and attempt["budget"]["attempt_id"] == row["attempt_id"]
                    and _budget.all_attempt_states(attempt).get(attempt_id) == "authorized")
            if ((not late and leases.projected(row).state != "ACTIVE") or row["generation"] != binding.generation
                    or type(binding.generation) is not int or not binding.pool_instance_id):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            leases.bind(row, binding.pool_instance_id, binding.thread_id, binding.turn_id)
            leases.save_run(state, run)

    def abort_lease(self, repo, *, branch, lease_id, reason="", confirm_stopped=None):
        repo, state = self._repository(repo)
        target = _records.child_ref(branch)
        run_id, sid = _locate(state, lease_id, target)
        with state.policy_lock(), state.run_lock(run_id), ExitStack() as stack:
            run = state.run(run_id)
            settled = _recover_landing(repo, state, run, stack, abort_sid=sid)
            run, item, row = _load(state, run_id, sid, lease_id)
            if settled:
                return wait_receipt(run, leases.projected(row))
            if row["state"] not in OPEN_LEASE_STATES:
                return {"ok": row["state"] == "ABORTED", **row}
            attempt = latest(item)
            if attempt and attempt["dispatch_kind"] == "reverify":
                return _abort_reverify(state, run, row, attempt, reason)
            if row["state"] == "SUBMITTED" or _never_dispatched(run, item, row):
                return _finish_abort(self._config_dir, state, run, item, row, reason)
            # Fence all further starts, results and exports before asking the pool.
            leases.transition(row, "UNKNOWN", reason)
            leases.save_run(state, run)
            binding, prior = _stop_binding(row, attempt)
        try:
            proof = _stop_proof(confirm_stopped, row, binding, prior) if confirm_stopped else None
        except Exception:
            proof = None
        if proof is None:
            return {"ok": False, **row}
        with state.slice_transaction(run_id, sid):
            run, item, current = _load(state, run_id, sid, lease_id)
            if current != row:
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            if (proof.reason == "not_started" or proof.unstarted is not None
                    or prior and _budget.all_attempt_states(attempt).get(binding["attempt_id"]) == "unused"):
                if not _settle_unstarted(item, current, proof):
                    return {"ok": False, **current}
            if not prior or proof.reason != "not_started":
                leases.bind(current, proof.pool_instance_id, proof.thread_id, proof.turn_id)
            return _finish_abort(self._config_dir, state, run, item, current, reason)

    def wait_any(self, repo, *, branch, lease_ids=(), timeout_sec=DEFAULT_WAIT_TIMEOUT_SEC):
        repo, state = self._repository(repo)
        target = _records.child_ref(branch)
        if type(timeout_sec) not in (int, float) or not 0 <= timeout_sec <= sys.float_info.max:
            raise BbxError("lease", "BAD_WAIT_TIMEOUT")
        wanted = set(_checked_items(lease_ids, str, "BAD_LEASE_IDS"))
        deadline = monotonic() + timeout_sec

        def claim(run, candidates, *, persist=True):
            """Claim one eligible receipt while holding the run and candidate slice locks."""
            for sid in run["planned_slices"]:
                if sid not in candidates:
                    continue
                item = run["slices"][sid]
                current = item["lease"]
                if wanted and current["lease_id"] not in wanted:
                    continue
                if leases.unreported(item, current):
                    item["reported"] = True
                    if persist:
                        leases.save_run(state, run)
                elif not wanted:
                    continue
                return leases.projected(current)
            return None

        while True:
            delegation = _records.require_active_branch(state, target)
            instance_id = delegation.child_instance_id if delegation else _records.instance(state, target)
            expired = monotonic() >= deadline
            journals, found = _pending_leases(state, target, instance_id, wanted)
            if wanted - {row.lease_id for row in found}:
                raise BbxError("lease", "LEASE_NOT_FOUND")
            # Recheck all losses before an earlier result can mask a dead camp.
            for index, row in enumerate(found):
                if row.state == "UNKNOWN":
                    found[index] = _park_lost(state, row)
            if journals:
                run_id = journals[0]
                with state.policy_lock(), state.run_lock(run_id), ExitStack() as stack:
                    _recover_landing(repo, state, state.run(run_id), stack)
                continue
            row = next((entry for entry in found if entry.state != "ACTIVE"), None)
            if row is None:
                if expired or not found:
                    return {"ok": True, "timed_out": bool(found), "pending": [entry.lease_id for entry in found]}
                remaining = deadline - monotonic()
                if remaining > 0:
                    sleep(min(remaining, 0.1))
                continue
            if row.state == "SUBMITTED":
                if receipt := _absorb(repo, state, row, claim=claim):
                    return receipt
                continue
            with state.slice_transaction(row.run_id, row.slice_id):
                run, item, current = _load(state, row.run_id, row.slice_id, row.lease_id)
                if not delegation and _records.instance(state, target) != row.instance_id:
                    raise BbxError("lease", "BRANCH_INSTANCE_MISMATCH", target)
                if current["state"] in ("ACTIVE", "UNKNOWN"):
                    observed = leases.projected(current)
                    if observed.state == "ACTIVE":
                        # Claim won the race with the loss check. Rescan outside
                        # the transaction using the original wait deadline.
                        continue
                    return wait_receipt(run, observed)
                if current["state"] == "SUBMITTED":
                    continue
                selected = claim(run, (row.slice_id,))
                if selected is not None:
                    return wait_receipt(run, selected)


def _park_lost(state, lease):
    with state.policy_lock(), state.run_lock(lease.run_id), ExitStack() as stack:
        run, item, row = _load(state, lease.run_id, lease.slice_id, lease.lease_id)
        current = leases.projected(row)
        if current.state != "UNKNOWN" or row["state"] != "ACTIVE" or not item.get("claimed"):
            return current
        for sid, sibling in sorted(run["slices"].items()):
            peer = sibling.get("lease")
            if (sibling.get("claimed") and peer and peer["state"] == "ACTIVE"
                    and peer["job_pid"] == row["job_pid"]):
                stack.enter_context(state.slice_lock(lease.run_id, sid))
                leases.transition(peer, "UNKNOWN", "JOB_HOST_LOST")
        leases.save_run(state, run)
        return leases.projected(row)
