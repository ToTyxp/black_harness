"""Atomic host handoff and bounded per-ticket execution."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import os
from time import monotonic

from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import F3_MAX_PARALLEL_SLOTS, LeaseTicket, SubmitResult, TicketBinding
from vocab import BbxError, parse_run_id, short_branch_name

from . import _budget, _landing, _git as g, _lease_state as leases, _records
from ._rounds import RoundRequest
from ._spec import latest


def _static_receipt(request, request_id, target, warning=None):
    try:
        receipt = request["receipt"]
        tickets = tuple(LeaseTicket(**{**row, "binding": TicketBinding(**row["binding"])})
                        for row in receipt["tickets"])
        result = SubmitResult(**{**receipt, "tickets": tickets}, replayed=True, lease_index_warning=warning)
    except (KeyError, TypeError) as exc:
        raise BbxError("submit", "INVALID_JOB_RECEIPT") from exc
    if (result.request_id != request_id or request.get("request_id") != request_id
            or any(ticket.branch != short_branch_name(target) for ticket in tickets)):
        raise BbxError("submit", "INVALID_JOB_RECEIPT")
    return result


def _replay_receipt(run, request_id, warning):
    result = _static_receipt(run["request"], request_id, run["target_ref"], warning)
    tickets = result.tickets
    if (result.run_id != run["run_id"]
            or [ticket.slice_id for ticket in tickets] != run["planned_slices"]
            or any(ticket.instance_id != run["instance_id"] for ticket in tickets)):
        raise BbxError("submit", "INVALID_JOB_RECEIPT")
    return result


def _camp_transaction(state, receipt, *, job_pid=None, failure=None, start=False):
    if not isinstance(receipt, SubmitResult) or receipt.replayed:
        raise BbxError("submit", "INVALID_JOB_RECEIPT")
    key = parse_run_id(receipt.run_id)
    with state.policy_lock(), state.run_lock(key), ExitStack() as stack:
        run = state.run(key)
        if _replay_receipt(run, receipt.request_id, None).tickets != receipt.tickets:
            raise BbxError("submit", "INVALID_JOB_RECEIPT")
        if not failure:
            _landing._check_instance(state, run["target_ref"], run["instance_id"])
            _records.require_active_branch(state, run["target_ref"], run=run)
        if run.get("camp_started") or start and run.get("camp_pid") != os.getpid():
            raise BbxError("lease", "LEASE_MISMATCH", key)
        eligible = []
        for ticket in receipt.tickets:
            sid = ticket.slice_id
            stack.enter_context(state.slice_lock(key, sid))
            item = run["slices"][sid]
            row = item.get("lease")
            if not row:
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            leases.require_owner(run, item, ticket.lease_id, row["state"])
            if row["state"] == "ABORTED":
                continue
            if start and row["state"] == "UNKNOWN":
                item["host_released"] = True
                continue
            if row["state"] != "ACTIVE" or "reservation" not in item or (item["rounds"] and not failure):
                raise BbxError("lease", "LEASE_MISMATCH", sid)
            if not failure:
                _records.require_active_branch(state, run["target_ref"], run=run, scope=row["write_scope"])
            if start:
                if not item.get("claimed") or row["job_pid"] != os.getpid():
                    raise BbxError("lease", "LEASE_MISMATCH", sid)
            elif failure:
                if item.get("claimed") and run.get("camp_pid") != row["job_pid"]:
                    raise BbxError("lease", "LEASE_MISMATCH", sid)
                leases.transition(row, "ESCALATED", failure)
                item.update(host_released=True, attempts_used=sum(_budget.charged(a) for a in item["rounds"]))
            else:
                if item.get("claimed"):
                    raise BbxError("lease", "LEASE_MISMATCH", sid)
                item.update(claimed=True, host_released=False)
                row["job_pid"] = job_pid
            eligible.append(item)
        if start:
            run["camp_started"] = True
        elif not failure:
            run["camp_pid"] = job_pid
        leases.save_run(state, run)
        return run, eligible


def _release(state, run_id, sid, lease_id, error):
    with state.slice_transaction(run_id, sid):
        run = state.run(run_id)
        item = run["slices"][sid]
        row = item.get("lease")
        if not row or row["lease_id"] != lease_id or row["job_pid"] != os.getpid():
            return
        item["host_released"] = True
        if row["state"] == "ACTIVE":
            attempt = latest(item)
            unstarted = not attempt or (
                attempt.get("lease_id") == lease_id and attempt.get("attempt_states") == {}
            )
            if unstarted and not row["pool_instance_id"]:
                leases.transition(row, "ESCALATED", error)
            else:
                leases.transition(row, "UNKNOWN", "JOB_INTERRUPTED")
        leases.save_run(state, run)


class WorkerCamp:
    def handoff_camp(self, repo, receipt, *, job_pid=None, failure=None):
        if not ((failure is None and type(job_pid) is int and job_pid > 0)
                or (failure == "JOB_HOST_START_FAILED" and job_pid is None)):
            raise BbxError("submit", "INVALID_JOB_RECEIPT")
        _, state = g.repository(repo)
        _camp_transaction(state, receipt, job_pid=job_pid, failure=failure)

    def run_camp(self, repo, receipt):
        repo, state = g.repository(repo)
        run, items = _camp_transaction(state, receipt, start=True)
        if not items:
            return
        limit = min(len(items), F3_MAX_PARALLEL_SLOTS)
        errors = []
        with ThreadPoolExecutor(max_workers=limit) as pool:
            jobs = [pool.submit(self._execute_job, repo, state, run, item) for item in items]
            for future in as_completed(jobs):
                try:
                    future.result()
                except BaseException as exc:
                    errors.append(exc)
        if errors:
            raise errors[0]

    def _execute_job(self, repo, state, run, item):
        run_id, sid = run["run_id"], item["slice_id"]
        lease_id = item["lease"]["lease_id"]
        budget = item["reservation"]
        error = "JOB_INTERRUPTED"
        started = monotonic()
        try:
            result = self._rounds.run(RoundRequest(
                repo, state, run_id, sid, lease_id=lease_id, model=budget["frozen_model"],
                effort=item["reserved_effort"], max_attempts=budget["max_attempts"],
            ))
        except BaseException as exc:
            if isinstance(exc, BbxError):
                error = exc.code
            if "edits" not in item["spec"] and (events := self._rounds.worker_events):
                attempt = latest(state.run(run_id)["slices"][sid])
                key = budget["attempt_id"]
                if attempt and attempt.get("lease_id") == lease_id and attempt.get("attempt_states"):
                    key = _budget.authorizations(attempt)[-1]
                events.finish(str(repo), TurnResult(False, 1, reason=error), started, key)
            raise
        else:
            events = self._rounds.worker_events
            if events and events.audit and result.get("lease_id") == lease_id:
                events.audit(repo, result)
            return result
        finally:
            _release(state, run_id, sid, lease_id, error)
