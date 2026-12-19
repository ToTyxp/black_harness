"""Slice specification, round execution, recovery and staging."""

from dataclasses import asdict, dataclass, replace
import os
from pathlib import Path

from contracts.policies.model_policy import DEFAULT_TURN_TIMEOUT_SEC, escalate_role_effort, resolve_role_turn_policy
from contracts.primitives.json_strict import dumps_strict
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from contracts.ports.worktree_contract import AUTO_HEALABLE_REASONS
from vocab import BbxError

from . import _budget, _candidate_tree as candidate, _delivery, _jj_backend as jj, _git as g, _verify
from . import _records, _lease_state as leases
from ._spec import _require_run_open, item_for, latest, missing_spec, require_open, slice_base, spec_fields
from ._state import State, directory, write_bytes_atomic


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


def _turn_timed_out(exit_code, reason):
    return exit_code == 124 or reason == "turn_timeout"


def _retry_findings(attempt):
    return dumps_strict({key: attempt[key] for key in (
        "round_id", "reason", "failure", "verify", "head_sha", "dirty_paths", "dirty_paths_total",
    ) if key in attempt}, ensure_ascii=False)


def _can_continue_work(previous):
    if not resumable_turn_session_id(previous):
        return False
    return previous.get("fence_ok") is True or not (
        previous.get("failure") or previous.get("recovery_error")
        or previous.get("turn", {}).get("phase") == "git_fence" or previous.get("reason") == "GIT_FENCE_DENY"
    )


_PRIMARY_SOURCE_INSTRUCTIONS = (
    "First consult any primary-source files referenced by plan, prior_review, or agy_session_dir "
    "as strictly read-only references; never modify them. "
    "When prior_review is present, resolve all P0/P1 blocking issues in it within scope.allowed. "
    "Use repository-relative context_refs to study the source, design the minimal in-scope implementation "
    "without speculative refactoring, and run focused verification."
)


WORKER_HARNESS_INSTRUCTIONS = (
    "Work inside this isolated slice checkout and follow the repository's own AGENTS.md or CLAUDE.md for domain style.\n"
    f"- {_PRIMARY_SOURCE_INSTRUCTIONS}\n"
    "- If plan_role is background_only, branch_goal is primary and plan provides context only. "
    "If plan_role is primary, follow plan. Without a plan, follow branch_goal when present. "
    "Use intent to narrow the work to this slice.\n"
    "- Edit only scope.allowed. Never modify scope.protected, .git, .jj or .task-tmp. Keep scratch in $TMPDIR.\n"
    "- Do not commit, stage or run jj. The host builds a single candidate against base_sha.\n"
    "- Return JSON with state (completed, blocked or failed), summary, assumptions and deliverables. "
    "List every intended change relative to base_sha, including prior rounds, as {path, op, from_path} with op add, "
    "modify, delete or rename. Set from_path to the original path for rename and null otherwise. "
    "Completed requires a nonempty list. Blocked with [] creates no candidate.\n"
    "- Run focused smoke checks only. Report external blockers with command and error. "
    "The host runs verify_cmd on the frozen candidate."
)


def _prompt(run, item, attempt, note, findings):
    frozen_spec = attempt["spec"]
    prompt_spec = spec_fields(frozen_spec)
    if not prompt_spec.get("intent"):
        prompt_spec.pop("intent", None)
    contract = run["branch_contract"]
    if contract["goal"].strip():
        prompt_spec.pop("goal", None)
        prompt_spec["branch_goal"] = contract["goal"]
    if prompt_spec.get("plan"):
        background = contract["base_ref"] != g.MAIN_REF and "branch_goal" in prompt_spec
        prompt_spec["plan_role"] = "background_only" if background else "primary"
    payload = {
        "run_id": run["run_id"], "slice_id": item["slice_id"], "round_id": attempt["round_id"],
        "base_sha": attempt["base_sha"], "expected_head_sha": attempt["expected_head_sha"],
        "spec_version": attempt["spec_version"], **prompt_spec, "findings": findings or "", "note": note,
    }
    if (
        run["goal"]
        and not frozen_spec.get("plan")
        and not frozen_spec.get("goal")
        and run["goal"] != frozen_spec.get("intent")
    ):
        payload["goal"] = run["goal"]
    return dumps_strict(payload, ensure_ascii=False, indent=2)


def _turn_data(turn):
    return {"ok": turn.ok, "exit_code": turn.exit_code, "session_id": turn.session_id,
            "worker_state": turn.worker_state, "summary": turn.summary,
            "assumptions": list(turn.assumptions), "phase": turn.phase,
            "deliverables": [{k: v for k, v in asdict(entry).items() if v is not None}
                             for entry in turn.deliverables],
            "pool_instance_id": turn.pool_instance_id, "turn_id": turn.turn_id,
            "pool_exited": turn.pool_exited, "start_unknown": turn.start_unknown,
            "reason": turn.reason, "detail": turn.detail,
            "preflight_event_id": turn.preflight_event_id, "metrics": dict(turn.metrics)}


def _export_patch(repo, wt, pending):
    path = directory(wt / ".task-tmp", create=True) / "prior-slice.patch"
    patch = g.output(repo, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
                     pending["old_base_sha"], pending["old_head_sha"])
    if path.is_file() and not path.is_symlink() and path.read_bytes() == patch:
        return
    write_bytes_atomic(path, patch)


class SliceRounds:
    def __init__(self, worker_turn, fence, worker_events, bind_lease):
        self.bind_lease = bind_lease
        self.worker_events = worker_events
        self.worker_turn = worker_turn
        self.fence = fence

    def _start(self, request: RoundRequest, run, *, resume):
        repo, state, run_id, sid = request.repo, request.state, request.run_id, request.sid
        reverify, work_retry = request.reverify, request.work_retry
        item = item_for(run, sid)
        require_open(run, item)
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
            run = state.run(run_id)
            item = item_for(run, sid)
            previous = latest(item)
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
        base = slice_base(run, item)
        if reverify and not self._candidate(item, base):
            raise BbxError("reverify", "NO_COMPLETED_CANDIDATE", self._reverify_denial(item, base))
        attempt = {
            "round_id": f"r{number + 1}", "state": "started", "spec_version": item["spec_version"],
            "spec": item["spec"], "expected_head_sha": item["head_sha"], "base_sha": base,
            "dispatch_kind": "reverify" if reverify else "worker",
            "session_id": item["session_id"] if (resume or reverify) and not request.fresh_session else None,
        }
        if work_findings is not None:
            attempt["findings"] = work_findings
        if "recovery" in item:
            # A stopped worker's draft stays bound to its original workspace name.
            item["generation"] += 1
        if not reverify:
            policy = _worker_policy(request, run, item)
            snapshot = _delivery._check_instance(state, run["target_ref"], run["instance_id"])
            budget = _budget.envelope(run, item, policy.model, policy.effort, request.max_attempts, snapshot.contract)
            if request.lease_id:
                row = leases.require_owner(run, item, request.lease_id)
                if snapshot.contract_version != run["contract_version"]:
                    raise BbxError("lease", "BRANCH_CONTRACT_CHANGED", sid)
                attempt["preflight_reserved"] = item["preflight_reserved"]
                if asdict(budget) != item["reservation"] or row["attempt_id"] != budget.attempt_id:
                    raise BbxError("lease", "LEASE_MISMATCH", sid)
            elif _budget.parallel_limit_reached(state, run):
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
        attempt["owner_pid"] = os.getpid()
        item["rounds"].append(attempt)
        try:
            leases.save_run(state, run)
        except BaseException:
            # The rename may have succeeded before the directory sync failed.
            self._release_interrupted(state, run_id, sid, attempt)
            raise
        return run, item, attempt

    @staticmethod
    def _release_interrupted(state, run_id, sid, attempt):
        # Retain the last durable candidate and charges for recovery.
        run = state.run(run_id)
        item = item_for(run, sid)
        row = latest(item)
        if (row and row["round_id"] == attempt["round_id"] and row["state"] == "started"
                and row.get("owner_pid") == os.getpid()):
            row.pop("owner_pid")
            if item.get("lease", {}).get("state") == "ACTIVE" and "reservation" not in item:
                if "turn" not in row and row.get("attempt_states"):
                    leases.transition(item["lease"], "UNKNOWN", "ROUND_INTERRUPTED")
                else:
                    del item["lease"]
            leases.save_run(state, run)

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

    def _save(self, state, run_id, sid, attempt, *, finished):
        """Reload and compare the active round inside the caller's slice transaction."""
        run = state.run(run_id)
        _records.require_active_branch(state, run["target_ref"], run=run)
        item = item_for(run, sid)
        previous = latest(item)
        if (not previous or previous["round_id"] != attempt["round_id"] or previous["state"] != "started"
                or previous.get("owner_pid") != attempt.get("owner_pid")):
            raise BbxError("round", "ROUND_CONFLICT", sid)
        if attempt.get("lease_id") and attempt.get("owner_pid"):
            # The reporting turn is already parked with its peers. Only its loss evidence may settle.
            lost = finished and attempt["turn"]["pool_exited"] and attempt["turn"]["pool_instance_id"]
            row = leases.require_owner(run, item, attempt["lease_id"], "UNKNOWN" if lost else "ACTIVE")
            # A new tier reservation supersedes the preceding turn's stop proof.
            if len(attempt.get("attempt_states", {})) > len(previous.get("attempt_states", {})) > 0:
                row["turn_id"] = None
            if finished:
                leases.finish(item, attempt)
        _budget.update_usage(item, attempt)
        item["rounds"][-1] = attempt
        if finished:
            attempt.pop("owner_pid", None)
            item["head_sha"] = attempt["head_sha"]
            item["session_id"] = resumable_turn_session_id(attempt)
        leases.save_run(state, run)

    def _audit(self, repo, run, item, attempt):
        result = candidate.audit(repo, run, item, attempt)
        g.publish_ref(repo, g.imported_ref(run["run_id"], item["slice_id"]), attempt["pinned_oid"])
        return result

    def _recover(self, repo, state, run, item, previous):
        turn = previous.get("turn") or _turn_data(TurnResult(False, 75, session_id=previous["session_id"]))
        recovered = {**previous, "turn": turn, "state": "finished", "ok": False,
                     "head_sha": item["head_sha"], "reason": "ROUND_INTERRUPTED"}
        try:
            if previous.get("pinned_oid"):
                recovered.update(self._audit(repo, run, item, previous))
        except BbxError as exc:
            recovered["recovery_error"] = exc.to_payload()
        self._save(state, run["run_id"], item["slice_id"], recovered, finished=True)

    def _rebase(self, repo, state, run, item, expect_round, continuation):
        run_id, sid = run["run_id"], item["slice_id"]
        require_open(run, item, rebase=True)
        _validate_round_preflight(item, expect_round, continuation)
        wt = jj.validate_worker_directory(state, run, item)
        pending = item.get("pending_rebase")
        if not pending:
            jj.inspect_worker(state, run, item, self.fence)
            target = g.ref_oid(repo, run["target_ref"])
            base = slice_base(run, item)
            if not target or not g.ancestor(repo, run["base_sha"], target):
                raise BbxError("rebase", "INVALID_REBASE_TARGET", run["target_ref"])
            if target == base:
                raise BbxError("rebase", "REBASE_TARGET_UNCHANGED", target)
            _budget.check_attempts(run, item)
            pending = {"old_base_sha": base, "old_head_sha": item["head_sha"], "target_tip": target,
                       "archive": str(wt.parent / f".recast-{sid}-g{item['generation']}"),
                       "session_id": item["session_id"], "patch_exported": False}
            item["pending_rebase"] = pending
            leases.save_run(state, run)
        ref = g.staged_ref(run_id, sid)
        if oid := g.ref_oid(repo, ref):
            g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)
        item.update(staged_oid=None, staged_round_id=None, pending_stage=None)
        target = pending["target_tip"]
        replacement = jj.rebuild(repo, state, run, item, pending, self.fence)
        if pending["old_head_sha"] != pending["old_base_sha"]:
            _export_patch(repo, wt, pending)
            pending["patch_exported"] = True
        previous = latest(item)
        if previous and previous["state"] == "started":
            previous.update(state="finished", ok=False, reason="SLICE_REBASED")
        item.update(base_sha=target, head_sha=target, pending_rebase=None, session_id=pending["session_id"],
                    **replacement)
        item.setdefault("rebases", []).append(pending)
        leases.save_run(state, run)
        note = f"Target rebased from {pending['old_base_sha']} to {target}. Review the new base."
        if pending["patch_exported"]:
            note += " Review .task-tmp/prior-slice.patch and reapply the portions still needed."
        return note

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
            item = item_for(run, sid)
            if reverify and auto_stage and (pending := item.get("pending_stage")) and not item.get("staged_oid"):
                attempt = latest(item)
                if expect_round is not None:
                    number = _check_expected_round(item, expect_round)
                    if attempt.get("round_id") != f"r{number}" or attempt.get("pinned_oid") != pending:
                        raise BbxError("round", "ROUND_CONFLICT", f"Pending stage does not match r{number}")
                staged = self._stage(repo, state, run_id, sid)
                return {**attempt, **staged, "resumed_pending_stage": True}
            if not reverify:
                _worker_policy(request, run, item)
            if rebase_target:
                rebase_note = self._rebase(repo, state, run, item, expect_round, continuation)
                note = "\n".join(filter(None, (note, rebase_note)))
            resume = bool(continuation or findings or rebase_target)
            run, item, attempt = self._start(request, run, resume=resume)
            attempt["note"] = note
            attempt.setdefault("findings", findings)
            can_retry = not request.lease_id and not reverify and attempt["budget"]["max_attempts"] >= 2

        while True:
            try:
                result = self._run_attempt(repo, state, run, item, attempt, track_progress=can_retry)
                if result["turn"]["pool_exited"] and result["turn"]["pool_instance_id"]:
                    leases.pool_lost(state, result["turn"]["pool_instance_id"], result["lease_id"])
                with state.slice_transaction(run_id, sid):
                    self._save(state, run_id, sid, result, finished=True)
                    retry = self._retry_request(request, item, result) if can_retry and not result["ok"] else None
                    if retry is None:
                        return self._receipt(repo, state, run_id, sid, result, auto_stage)
                    run, item, attempt = self._start(retry, state.run(run_id), resume=True)
                    attempt.update(note=note, findings=_retry_findings(result), auto_heal_from=result["round_id"])
                    can_retry = False
            except BaseException:
                with state.slice_transaction(run_id, sid):
                    self._release_interrupted(state, run_id, sid, attempt)
                raise

    @staticmethod
    def _retry_request(request, item, result):
        if leases.result_unknown(result["turn"]):
            return None
        timed_out = _turn_timed_out(result["turn"]["exit_code"], result["reason"])
        if timed_out:
            healable = result["fence_ok"] and resumable_turn_session_id(result) and result.get("draft_progress")
        else:
            healable = result["reason"] in AUTO_HEALABLE_REASONS or result["reason"] == "DELIVERABLES_MISSING"
        remaining = result["budget"]["max_attempts"] - _budget.charged(result)
        if remaining <= 0 or not healable:
            return None
        effective = result["turn"]["metrics"].get("effort")
        if effective is None:
            effective = result["effort"]
        try:
            raised = escalate_role_effort("worker", effective, max_effort=result["budget"]["max_effort"])
        except ValueError as exc:
            raise BbxError("run", "INVALID_EFFORT", str(exc)) from exc
        return replace(request, max_attempts=remaining, expect_round=len(item["rounds"]),
                       continuation=timed_out, fresh_session=request.fresh_session and not timed_out,
                       effort=raised, work_retry=False)

    def _turn(self, repo, state, run, item, attempt, *, track_progress):
        def save():
            with state.slice_transaction(run["run_id"], item["slice_id"]):
                self._save(state, run["run_id"], item["slice_id"], attempt, finished=False)

        def bind(binding):
            if (binding.lease_id != attempt["lease_id"] or binding.generation != attempt["generation"]
                    or not binding.thread_id or not binding.turn_id):
                raise BbxError("lease", "LEASE_MISMATCH", item["slice_id"])
            self.bind_lease(repo, binding, attempt_id=next(reversed(quota.states)))

        quota = _budget.WorkerBudget(repo, attempt, save, self.worker_events)
        budget = quota.budget
        try:
            if attempt.get("reason") == "BUDGET_PARALLEL_EXCEEDED":
                raise BbxError("budget", "BUDGET_PARALLEL_EXCEEDED")
            wt, graph = jj.inspect_worker_binding(state, run, item, self.fence)
            request = TurnRequest(
                cwd=str(wt), repo=str(repo), graph_dir=str(graph),
                prompt=_prompt(run, item, attempt, attempt["note"], attempt["findings"]),
                sandbox="worktree", role="worker", model=budget.frozen_model, effort=attempt["effort"],
                instructions=WORKER_HARNESS_INSTRUCTIONS, output_schema=WORKER_RECEIPT_SCHEMA,
                session_id=attempt["session_id"], budget=budget, timeout_sec=DEFAULT_TURN_TIMEOUT_SEC,
                lease_id=attempt["lease_id"], generation=attempt["generation"],
                reserve_attempt=quota.reserve_attempt, confirm_start=quota.confirm_start, on_pool_binding=bind,
            )
            before = set(candidate.draft_entries(wt, attempt["base_sha"])) if track_progress else None
            quota.reserve_attempt()
            try:
                turn = self.worker_turn(request)
            except BbxError as exc:
                turn = TurnResult(False, exc.exit_code, session_id=request.session_id,
                                  phase=exc.phase, reason=exc.code, detail=str(exc),
                                  start_unknown=exc.phase not in ("preflight", "budget", "ledger"))
            except Exception as exc:
                turn = TurnResult(False, 75, session_id=request.session_id, reason="TURN_INTERRUPTED",
                                  detail=str(exc), can_retry_salvage=True, start_unknown=True)
        except BbxError as exc:
            turn = TurnResult(False, exc.exit_code, phase=exc.phase, reason=exc.code, detail=str(exc))
            before = None
        return quota.settle(turn), before

    def _run_attempt(self, repo, state, run, item, attempt, *, track_progress=False):
        reverify = attempt["dispatch_kind"] == "reverify"
        if reverify:
            turn = TurnResult(True, 0, session_id=attempt["session_id"], worker_state="completed")
        else:
            turn, before = self._turn(repo, state, run, item, attempt, track_progress=track_progress)
        attempt.update(turn=_turn_data(turn), worker_state=turn.worker_state, ok=False, staged=False,
                       head_sha=item["head_sha"], fence_ok=False, delta_commits=[],
                       reason=turn.reason or "WORKER_NOT_COMPLETED")
        try:
            if leases.result_unknown(attempt["turn"]):
                raise BbxError("lease", "RESULT_UNKNOWN")
            if not reverify and (turn.ok or turn.can_retry_salvage):
                wt = jj.inspect_worker(state, run, item, self.fence)
                if turn.ok and (turn.worker_state == "completed" or turn.worker_state == "blocked" and turn.deliverables):
                    with state.slice_transaction(run["run_id"], item["slice_id"]):
                        current = state.run(run["run_id"])
                        _records.require_active_branch(state, current["target_ref"], run=current)
                        leases.require_owner(current, current["slices"][item["slice_id"]], attempt["lease_id"])
                    oid = candidate.export(repo, wt, run, item, attempt)
                    attempt.update(pinned_oid=oid, candidate_round_id=attempt["round_id"])
                elif _turn_timed_out(turn.exit_code, turn.reason):
                    paths, total = g.dirty_paths(wt, expected=attempt["base_sha"], worker=True)
                    if before is not None:
                        # Discarding earlier edits leaves no new draft entry to salvage.
                        attempt["draft_progress"] = bool(paths) and any(
                            entry not in before for entry in candidate.draft_entries(wt, attempt["base_sha"])
                        )
                    attempt.update(dirty_paths=paths, clean=not paths, fence_ok=True)
                    if total > len(paths):
                        attempt["dirty_paths_total"] = total
            if reverify or turn.worker_state == "blocked" and not turn.deliverables:
                self._reuse_candidate(item, attempt)
            # Persist the exact candidate before audit or verification. Recovery never rereads a draft.
            with state.slice_transaction(run["run_id"], item["slice_id"]):
                self._save(state, run["run_id"], item["slice_id"], attempt, finished=False)
                if attempt.get("pinned_oid"):
                    attempt.update(self._audit(repo, run, item, attempt))
            if attempt.get("pinned_oid") and turn.ok and turn.worker_state == "completed":
                if "reservation" in item:
                    # Only wait verifies the merged tree. The host has pinned and audited the source.
                    attempt.update(ok=True, reason="")
                else:
                    verified = _verify.verify(repo, attempt["pinned_oid"], attempt["spec"]["verify_cmd"])
                    attempt.update(ok=verified.ok, verify=asdict(verified), reason=verified.reason)
        except BbxError as exc:
            attempt.update(failure=exc.to_payload(), reason=exc.code)
        if "auto_heal_from" in attempt:
            attempt["auto_healed"] = attempt["ok"]
        attempt["state"] = "finished"
        return attempt

    @staticmethod
    def _reuse_candidate(item, attempt):
        for row in reversed(item["rounds"][:-1]):
            if (row.get("fence_ok") and row.get("pinned_oid") == item["head_sha"]
                    and row["base_sha"] == attempt["base_sha"] and row.get("candidate_round_id")):
                attempt.update(pinned_oid=row["pinned_oid"], candidate_round_id=row["candidate_round_id"])
                return
        if attempt["dispatch_kind"] == "reverify":
            raise BbxError("reverify", "NO_COMPLETED_CANDIDATE")

    def _receipt(self, repo, state, run_id, sid, result, auto_stage):
        if result["ok"] and auto_stage:
            try:
                result = {**result, **self._stage(repo, state, run_id, sid)}
            except BbxError as exc:
                result = {**result, "ok": False, "staged": False, "reason": exc.code, "stage_error": exc.to_payload()}
        return {"run_id": run_id, "slice_id": sid, **result}

    def _stage(self, repo, state, run_id, sid):
        # The caller holds the slice lock. The pending record survives a crash between ref and state writes.
        run = state.run(run_id)
        item = item_for(run, sid)
        if item.get("pending_rebase"):
            raise BbxError("stage", "REBASE_INTERRUPTED", sid)
        staged = item["staged_oid"]
        ref = g.staged_ref(run_id, sid)
        if staged is None:
            _require_run_open(run, phase="stage")
            attempt = latest(item)
            pending = item["pending_stage"]
            if not pending:
                require_open(run, item)
                if not attempt or not attempt.get("ok"):
                    raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
                if attempt["pinned_oid"] != item["head_sha"]:
                    raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
                if attempt["spec_version"] != item["spec_version"]:
                    raise BbxError("stage", "SPEC_VERSION_CONFLICT", sid)
                pending = attempt["pinned_oid"]
            if (not attempt.get("ok") or pending != attempt["pinned_oid"] or pending != item["head_sha"]
                    or attempt["spec_version"] != item["spec_version"]):
                raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
            candidate.audit(repo, run, item, attempt)
            if not item["pending_stage"]:
                item["pending_stage"] = pending
                leases.save_run(state, run)
            g.publish_ref(repo, ref, pending)
            item.update(staged_oid=pending, staged_round_id=attempt["round_id"], pending_stage=None)
            leases.save_run(state, run)
            staged = pending
        if run["landed"] is None and g.ref_oid(repo, ref) != staged:
            raise BbxError("stage", "STAGE_SHA_MISMATCH", ref)
        return {"ok": True, "run_id": run_id, "slice_id": sid, "staged": True, "staged_oid": staged,
                "staged_ref": ref, "round_id": item["staged_round_id"]}
