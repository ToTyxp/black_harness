"""Slice specification, round execution, recovery and staging."""

from dataclasses import asdict, dataclass
import os
from pathlib import Path

from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.primitives.batch_edits import parse_batch_edits
from contracts.primitives.json_strict import dumps_strict
from contracts.ports.runner_contract import TurnResult, runner_authority_for
from vocab import TEMP_FAILURE_EXIT_CODE, BbxError

from . import _budget, _candidate_tree as candidate, _landing, _edits, _git as g, _verify
from . import _locators, _rebase, _recast, _stage, _worker, _records, _lease_state as leases
from ._spec import item_for, latest, missing_spec, require_open, slice_base
from ._state import State


@dataclass(frozen=True)
class RoundRequest:
    repo: Path
    state: State
    run_id: str
    sid: str
    model: str | None = None
    effort: str | None = None
    auto_stage: bool = False
    continuation: bool = False
    reverify: bool = False
    expect_round: int | None = None
    note: str = ""
    findings: str | None = None
    max_attempts: int = 1
    fresh_session: bool = False
    rebase_target: bool = False
    work_retry: bool = False
    lease_id: str | None = None


def _worker_policy(request, run, item):
    model = request.model if request.model is not None else run["branch_contract"]["frozen_model"]
    try:
        return resolve_role_turn_policy("worker", model=model, effort=request.effort,
                                        spec_effort=item["spec"].get("effort"))
    except ValueError as exc:
        raise BbxError("run", "INVALID_EFFORT", str(exc)) from exc


def _stop_attempt(attempt):
    attempt.pop("owner_pid", None)
    if "ended_at" not in attempt:
        attempt["ended_at"] = _records.utc_now()


def _check_expected_round(item, expect_round):
    number = len(item["rounds"])
    if expect_round is not None and expect_round != (number or None):
        raise BbxError("round", "ROUND_CONFLICT", f"Expected {expect_round}, found {number or None}")
    return number


def _require_complete_spec(item):
    if missing := missing_spec(item["spec"]):
        raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))


def _validate_round_preflight(item, expect_round, continuation):
    number = _check_expected_round(item, expect_round)
    if continuation and not number:
        raise BbxError("round", "NO_ROUND_TO_CONTINUE", item["slice_id"])
    _require_complete_spec(item)
    return number


def resumable_turn_session_id(attempt):
    return attempt.get("turn", {}).get("session_id") or attempt.get("session_id")


def _retry_findings(attempt):
    return dumps_strict({key: attempt[key] for key in (
        "round_id", "worker_state", "summary", "reason", "failure", "verify", "head_sha",
    ) if key in attempt}, ensure_ascii=False)


def _can_continue_work(previous):
    if not resumable_turn_session_id(previous):
        return False
    return previous.get("fence_ok") is True or not (
        previous.get("failure") or previous.get("recovery_error")
        or previous.get("turn", {}).get("phase") == "git_fence" or previous.get("reason") == "GIT_FENCE_DENY"
    )


def _pool_lost(turn):
    return turn["pool_exited"] and turn["pool_instance_id"] and not turn["stop_unconfirmed"]


def _turn_data(turn):
    return {"ok": turn.ok, "exit_code": turn.exit_code, "session_id": turn.session_id,
            "worker_state": turn.worker_state, "summary": turn.summary,
            "assumptions": list(turn.assumptions), "phase": turn.phase,
            "deliverables": _edits.manifest(turn.edits),
            "pool_instance_id": turn.pool_instance_id, "turn_id": turn.turn_id,
            "started_attempt_ids": list(turn.started_attempt_ids),
            "stop_unconfirmed": turn.stop_unconfirmed,
            "pool_exited": turn.pool_exited, "start_unknown": turn.start_unknown,
            "reason": turn.reason, "detail": turn.detail,
            "preflight_event_id": turn.preflight_event_id, "metrics": dict(turn.metrics)}


class SliceRounds:
    def __init__(self, worker_turn, worker_events, bind_lease, config_dir: Path, fence):
        self.fence = fence
        self.config_dir = config_dir
        self.bind_lease = bind_lease
        self.worker_events = worker_events
        self.worker_turn = worker_turn

    @staticmethod
    def _resume(item, previous, work_retry, resume):
        work_findings = None
        if (work_retry and previous and previous["round_id"] != item.get("recast_after_round_id")
                and resumable_turn_session_id(previous) == item["session_id"]):
            if (error := previous.get("recovery_error")):
                raise BbxError(error["phase"], error["code"], error["error"], details={
                    "round_id": previous["round_id"], "fence_ok": False, "recovery_error": error,
                })
            if _can_continue_work(previous):
                resume = True
                work_findings = _retry_findings(previous)
        return resume, work_findings

    def _start(self, request: RoundRequest, run, *, resume):
        repo, state, sid = request.repo, request.state, request.sid
        reverify, work_retry = request.reverify, request.work_retry
        item = item_for(run, sid)
        rebasing = request.rebase_target or bool(request.continuation and item["pending_rebase"])
        require_open(run, item, rebase=rebasing)
        number = _validate_round_preflight(item, request.expect_round, request.continuation)
        previous = latest(item)
        interrupted = previous and previous["state"] == "started"
        can_reverify = reverify and previous and (
            previous["dispatch_kind"] == "reverify" or previous.get("turn", {}).get("worker_state") == "completed"
        )
        if interrupted and not (resume or can_reverify or (work_retry and _can_continue_work(previous))):
            raise BbxError("round", "ROUND_INTERRUPTED", previous["round_id"])
        if interrupted:
            self._recover(repo, state, run, item, previous)
            previous = latest(item)
        snapshot = None if reverify else _landing._check_instance(state, run["target_ref"], run["instance_id"])
        rebase = _rebase.prepare(repo, run, item, snapshot) if rebasing else {}
        resume, work_findings = self._resume(item, previous, work_retry, resume)
        base = item["pending_rebase"]["target_tip"] if rebasing else slice_base(run, item)
        if reverify and not self._candidate(item, base):
            raise BbxError("reverify", "NO_COMPLETED_CANDIDATE", self._reverify_denial(item, base))
        attempt = {
            "dynamic_read_pins": [], **rebase,
            "round_id": f"r{number + 1}", "state": "started", "spec_version": item["spec_version"],
            "spec": item["spec"], "expected_head_sha": base if rebasing else item["head_sha"], "base_sha": base,
            "dispatch_kind": "reverify" if reverify else "worker",
            "session_id": item["session_id"] if (resume or reverify) and not request.fresh_session else None,
        }
        if attempt["session_id"] and previous:
            resolved = {row["path"] for row in rebase.get("rebase_conflicts", ())}
            candidate.inherit_pins(attempt, previous, resolved=resolved)
        if reverify:
            self._reuse_candidate(item, attempt)
        if work_findings is not None:
            attempt["findings"] = work_findings
        if "recovery" in item and not rebasing:
            item["generation"] += 1
        attempt["runner_authority"] = runner_authority_for(self.config_dir)
        self._authorize(request, run, item, attempt, number, rebase, snapshot)
        attempt["started_at"] = _records.utc_now()
        attempt["owner_pid"] = os.getpid()
        item["rounds"].append(attempt)
        self._persist_start(state, run, item, attempt)
        return run, item, attempt

    def _persist_start(self, state, run, item, attempt):
        run_id, sid = run["run_id"], item["slice_id"]
        rebasing = bool(item["pending_rebase"])
        try:
            if rebasing:
                _locators.track(self.config_dir, state, run, item, attempt, preregister=True)
            leases.save_run(state, run)
            if rebasing:
                _locators.track(self.config_dir, state, run, item, attempt)
        except BaseException:
            # The rename may have succeeded before the directory sync failed.
            saved = self._release_interrupted(state, run_id, sid, attempt)
            if rebasing and not saved:
                _locators.forget(self.config_dir, attempt["lease_id"])
            raise

    @staticmethod
    def _authorize(request, run, item, attempt, number, rebase, snapshot):
        state, run_id, sid, reverify = request.state, request.run_id, request.sid, request.reverify
        if not reverify:
            policy = _worker_policy(request, run, item)
            deterministic = "replay_tree" in attempt or "edits" in attempt["spec"] and not rebase
            budget = _budget.envelope(run, item, policy.model, policy.effort, request.max_attempts,
                                      snapshot.contract, deterministic=deterministic)
            if request.lease_id:
                row = leases.require_owner(run, item, request.lease_id)
                if snapshot.contract_version != run["contract_version"]:
                    raise BbxError("lease", "BRANCH_CONTRACT_CHANGED", sid)
                attempt["preflight_reserved"] = item["preflight_reserved"]
                if asdict(budget) != item["reservation"] or row["attempt_id"] != budget.attempt_id:
                    raise BbxError("lease", "LEASE_MISMATCH", sid)
            elif not deterministic and _budget.parallel_limit_reached(state, run):
                if item["pending_rebase"]:
                    raise BbxError("budget", "BUDGET_PARALLEL_EXCEEDED")
                attempt["reason"] = "BUDGET_PARALLEL_EXCEEDED"
            _budget.prepare(item, attempt, budget)
            attempt["effort"] = policy.effort
        if request.lease_id is None and not attempt.get("reason"):
            leases.require_available(state, run, item["spec"]["scope"]["allowed"])
            key = f"{run_id}:{sid}:{number + 1}" if reverify else budget.attempt_id
            pins = item.get("recovery", {}).get("read_pins", ())
            leases.new_lease(run, item, key, key, pins)
        if not attempt.get("reason"):
            row = item["lease"]
            attempt.update(lease_id=row["lease_id"], generation=row["generation"])

    @staticmethod
    def _release_interrupted(state, run_id, sid, attempt):
        # Retain the last durable candidate and charges for recovery.
        run = state.run(run_id)
        item = run["slices"][sid]
        row = latest(item)
        if not row or row["round_id"] != attempt["round_id"] or row.get("lease_id") != attempt.get("lease_id"):
            return False
        if row["state"] == "started" and row.get("owner_pid") == os.getpid():
            row.pop("owner_pid")
            if item.get("lease", {}).get("state") == "ACTIVE" and "reservation" not in item:
                if "turn" not in row and row.get("attempt_states"):
                    leases.transition(item["lease"], "UNKNOWN", "ROUND_INTERRUPTED")
                else:
                    del item["lease"]
            leases.save_run(state, run)
        return True

    @staticmethod
    def _last_worker(item):
        return next((row for row in reversed(item["rounds"]) if row.get("dispatch_kind") != "reverify"), None)

    @staticmethod
    def _blocked_reverify_denial(item, base, last_worker):
        if item["head_sha"] == base:
            return "HEAD is at the slice base."
        if last_worker is None:
            return "No worker round has run."
        turn = last_worker.get("turn", {})
        if turn.get("worker_state") != "blocked" or turn.get("ok") is not True:
            return "The latest worker round has no successful blocked receipt."
        if ((last_worker.get("base_sha") or base) != base or last_worker.get("pinned_oid") != item["head_sha"]
                or last_worker.get("fence_ok") is not True):
            return "The latest blocked round has no audited commit at this base and HEAD."
        current, frozen = item["spec"], last_worker["spec"]
        if any(current.get(key) != frozen.get(key) for key in ("intent", "scope")):
            return "The intent or scope differs from the latest blocked round."
        if current["verify_cmd"] == frozen["verify_cmd"]:
            return "verify_cmd is unchanged from the latest blocked round."
        return None

    def _candidate(self, item, base):
        last_worker = self._last_worker(item)
        if last_worker and last_worker.get("turn", {}).get("worker_state") == "blocked":
            return self._blocked_reverify_denial(item, base, last_worker) is None
        head = item["head_sha"]
        if head == base:
            return False
        return any(row.get("dispatch_kind") != "reverify" and (row.get("base_sha") or base) == base
                   and row.get("pinned_oid") == head and row.get("fence_ok")
                   and row.get("turn", {}).get("worker_state") == "completed"
                   and row["turn"]["ok"] for row in item["rounds"])

    def _reverify_denial(self, item, base):
        last_worker = self._last_worker(item)
        round_id = last_worker["round_id"] if last_worker else "none"
        worker_state = (last_worker or {}).get("turn", {}).get("worker_state") or "none"
        why = self._blocked_reverify_denial(item, base, last_worker)
        return (f"Slice {item['slice_id']} at head_sha {item['head_sha']} "
                f"(latest worker round {round_id}, worker_state={worker_state}). {why} "
                "Use bbx update-spec to fix verify_cmd for an audited blocked commit, "
                "or use bbx run to dispatch a worker for the current specification.")

    def _save_lease(self, state, run, item, previous, attempt, finished, prior_turn):
        sid = item["slice_id"]
        row = None
        if attempt.get("lease_id") and attempt.get("owner_pid"):
            # The reporting turn is already parked with its peers. Only its loss evidence may settle.
            lost = finished and _pool_lost(attempt["turn"])
            row = leases.require_owner(run, item, attempt["lease_id"], "UNKNOWN" if lost else "ACTIVE")
            if len(attempt.get("attempt_states", {})) > len(previous.get("attempt_states", {})) > 0:
                if prior_turn is not None and (
                        not row["pool_instance_id"] or not row["turn_id"]
                        or row["thread_id"] != prior_turn.session_id
                        or prior_turn.pool_instance_id and row["pool_instance_id"] != prior_turn.pool_instance_id
                        or prior_turn.turn_id and row["turn_id"] != prior_turn.turn_id):
                    raise BbxError("lease", "POOL_BINDING_MISMATCH", sid)
                if prior_turn is not None and attempt["context_rounds"] == 1:
                    _locators.track(self.config_dir, state, run, item, attempt)
                key = _budget.authorizations(previous)[-1]
                attempt.setdefault("prior_turn_ids", {})[key] = row["turn_id"]
                row["turn_id"] = None
            if not finished and attempt.get("pinned_oid") and attempt["dynamic_read_pins"]:
                _locators.track(self.config_dir, state, run, item, attempt)
            if finished:
                leases.finish(item, attempt)
        return row

    def _save(self, state, run_id, sid, attempt, *, finished, prior_turn=None):
        """Reload and compare the active round inside the caller's slice transaction."""
        run = state.run(run_id)
        _records.require_active_branch(state, run["target_ref"], run=run)
        item = item_for(run, sid)
        previous = latest(item)
        if (not previous or previous["round_id"] != attempt["round_id"] or previous["state"] != "started"
                or previous.get("owner_pid") != attempt.get("owner_pid")):
            raise BbxError("round", "ROUND_CONFLICT", sid)
        self._persist_round(state, run, item, attempt, finished=finished, prior_turn=prior_turn)

    def _persist_round(self, state, run, item, attempt, *, finished, prior_turn=None, recovering=False):
        row = self._save_lease(state, run, item, latest(item), attempt, finished, prior_turn)
        _budget.update_usage(item, attempt)
        item["rounds"][-1] = attempt
        if finished:
            if row is not None and row["state"] == "UNKNOWN":
                attempt.pop("owner_pid")
            else:
                _stop_attempt(attempt)
            if not item["pending_rebase"]:
                item["head_sha"] = attempt["head_sha"]
            elif not recovering:
                _rebase.finish(state.primary, run, item, attempt)
            item["session_id"] = resumable_turn_session_id(attempt)
        leases.save_run(state, run)
        if finished:
            leases.retire_settled(self.config_dir, run, item, attempt)

    def _audit(self, repo, run, item, attempt):
        if item["pending_rebase"] and not _stage.is_pending_export(item, attempt):
            raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])
        result = candidate.audit(repo, run, item, attempt)
        g.publish_ref(repo, g.imported_ref(run["run_id"], item["slice_id"]), attempt["pinned_oid"])
        return result

    def _recover(self, repo, state, run, item, previous):
        turn = previous.get("turn") or _turn_data(
            TurnResult(False, TEMP_FAILURE_EXIT_CODE, session_id=previous["session_id"])
        )
        recovered = {**previous, "turn": turn, "state": "finished", "ok": False,
                     "head_sha": item["head_sha"], "reason": "ROUND_INTERRUPTED"}
        try:
            if previous.get("pinned_oid"):
                recovered.update(self._audit(repo, run, item, previous))
        except BbxError as exc:
            # A failed import must not turn a persisted resolution into another worker dispatch.
            if item["pending_rebase"]:
                raise
            recovered["recovery_error"] = exc.to_payload()
        # The slice transaction still owns the snapshot prepared for manual dispatch.
        # Commit checkout retirement and recovery together, even if the next start fails.
        self._persist_round(state, run, item, recovered, finished=True, recovering=True)

    def run(self, request: RoundRequest):
        repo, state, run_id, sid = request.repo, request.state, request.run_id, request.sid
        max_attempts = request.max_attempts
        continuation, reverify, auto_stage = request.continuation, request.reverify, request.auto_stage
        note, findings, expect_round = request.note, request.findings, request.expect_round
        rebase_target = request.rebase_target
        if type(max_attempts) is not int or max_attempts < 1:
            raise BbxError("run", "INVALID_MAX_ATTEMPTS", "Expected a positive integer")
        if not reverify and request.model is not None:
            try:
                resolve_role_turn_policy("worker", model=request.model)
            except ValueError as exc:
                raise BbxError("run", "INVALID_MODEL", str(exc)) from exc
        with state.slice_transaction(run_id, sid):
            run = state.run(run_id)
            _records.require_active_branch(state, run["target_ref"], run=run)
            if sid in run["slices"]:
                item = run["slices"][sid]
                _budget.require_idle(item)
                if request.lease_id:
                    leases.require_owner(run, item, request.lease_id)
                else:
                    leases.prepare_manual(run, item)
                    if not reverify:
                        _recast.ready(repo, state, run, sid, item, self.fence)
            item = item_for(run, sid)
            if reverify and auto_stage and (pending := item.get("pending_stage")) and not item.get("staged_oid"):
                attempt = latest(item)
                if expect_round is not None:
                    number = _check_expected_round(item, expect_round)
                    if attempt.get("round_id") != f"r{number}" or attempt.get("pinned_oid") != pending:
                        raise BbxError("round", "ROUND_CONFLICT", f"Pending stage does not match r{number}")
                staged = _stage.stage(repo, state, run_id, sid)
                return {**attempt, **staged, "resumed_pending_stage": True}
            if not reverify:
                _worker_policy(request, run, item)
            resume = bool(continuation or findings or rebase_target)
            run, item, attempt = self._start(request, run, resume=resume)
            attempt["note"] = note
            attempt.setdefault("findings", findings)

        try:
            result = self._run_attempt(repo, state, run, item, attempt)
            if _pool_lost(result["turn"]):
                leases.pool_lost(state, result["turn"]["pool_instance_id"], result["lease_id"])
            with state.slice_transaction(run_id, sid):
                self._save(state, run_id, sid, result, finished=True)
                return _stage.receipt(repo, state, run_id, sid, result, auto_stage)
        except BaseException:
            with state.slice_transaction(run_id, sid):
                self._release_interrupted(state, run_id, sid, attempt)
            raise

    def _run_attempt(self, repo, state, run, item, attempt):
        reverify = attempt["dispatch_kind"] == "reverify"
        if reverify or "replay_tree" in attempt:
            turn = TurnResult(True, 0, session_id=attempt["session_id"], worker_state="completed")
        elif "edits" in attempt["spec"] and "rebase_conflicts" not in attempt:
            turn = TurnResult(True, 0, worker_state="completed", edits=parse_batch_edits(attempt["spec"]["edits"]))
        else:
            turn = _worker.dispatch(self, repo, state, run, item, attempt)
        attempt.update(turn=_turn_data(turn), worker_state=turn.worker_state, summary=turn.summary,
                       ok=False, staged=False, head_sha=item["head_sha"], fence_ok=None, delta_commits=[],
                       reason=turn.reason or "WORKER_NOT_COMPLETED")
        try:
            if leases.result_unknown(attempt["turn"]):
                raise BbxError("lease", "RESULT_UNKNOWN")
            if not reverify and turn.ok and turn.worker_state == "completed":
                with state.slice_transaction(run["run_id"], item["slice_id"]):
                    current = state.run(run["run_id"])
                    _records.require_active_branch(state, current["target_ref"], run=current)
                    leases.require_owner(current, current["slices"][item["slice_id"]], attempt["lease_id"])
                if "conflict_tree" in attempt:
                    paths = {row["path"] for row in attempt["rebase_conflicts"]}
                    if {e.path for e in turn.edits} != paths or any(e.op != "edit" for e in turn.edits):
                        raise BbxError("rebase", "INVALID_CONFLICT_RESOLUTION", item["slice_id"])
                if "prior_deliverables" in attempt:
                    attempt["turn"]["deliverables"].extend(attempt["prior_deliverables"])
                oid = candidate.export(repo, run, item, attempt, turn.edits, tree=attempt.get("replay_tree"))
                attempt.update(pinned_oid=oid, candidate_round_id=attempt["round_id"])
            if turn.worker_state == "blocked":
                self._reuse_candidate(item, attempt)
            # Persist the exact candidate before audit or verification. Recovery never rereads a draft.
            with state.slice_transaction(run["run_id"], item["slice_id"]):
                self._save(state, run["run_id"], item["slice_id"], attempt, finished=False)
                if attempt.get("pinned_oid"):
                    attempt.update(self._audit(repo, run, item, attempt))
            if attempt.get("pinned_oid") and turn.ok and turn.worker_state == "completed":
                verified = _verify.verify(repo, attempt["pinned_oid"], attempt["spec"]["verify_cmd"])
                attempt.update(ok=verified.ok, verify=asdict(verified), local_verify=asdict(verified),
                               reason=verified.reason)
        except BbxError as exc:
            if exc.phase in ("audit", "git_fence", "worktree"):
                attempt["fence_ok"] = False
            attempt.update(failure=exc.to_payload(), reason=exc.code)
        attempt["state"] = "finished"
        return attempt

    @staticmethod
    def _reuse_candidate(item, attempt):
        for row in reversed(item["rounds"]):
            if (row.get("fence_ok") and row.get("pinned_oid") == item["head_sha"]
                    and row["base_sha"] == attempt["base_sha"] and row.get("candidate_round_id")):
                candidate.owner(item, row)
                candidate.inherit_pins(attempt, row)
                attempt.update(pinned_oid=row["pinned_oid"], candidate_round_id=row["candidate_round_id"])
                return
        if attempt["dispatch_kind"] == "reverify":
            raise BbxError("reverify", "NO_COMPLETED_CANDIDATE")
