"""Worker prompt, authorization and runner callbacks."""

from dataclasses import replace
import stat

from contracts.policies.model_policy import get_worker_context_policy
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from vocab import BbxError, TEMP_FAILURE_EXIT_CODE, WORKER_CWD_DIR

from . import _budget, _context_pack, _git as g
from ._spec import spec_fields
from ._state import directory


WORKER_HARNESS_INSTRUCTIONS = (
    "Work only from the frozen JSON context. Follow root AGENTS.md or CLAUDE.md. No tools or shell. "
    "Read documents.plan and documents.prior_review as read-only sources and resolve all P0/P1 blocking issues. "
    "For plan_role background_only follow branch_goal. Otherwise follow the primary plan or branch_goal. "
    "Use intent to narrow the task. Edit only scope.allowed and respect scope.protected at both rename endpoints. "
    "Return need_context with reads for more one-based inclusive base lines. Line number prefixes are annotations. "
    "Return completed with all edits relative to base_sha, including prior rounds. For rebase_conflicts, "
    "return edit operations only for every conflicted path against target. The host keeps clean changes. "
    "Use create only for missing paths. Use replace with full new text for existing 0-byte files or "
    "whole-file rewrites of small text files. For edit, use either a short unique nonempty old anchor "
    "or a 1-based inclusive start_line..end_line range with old=null for large or repetitive blocks. "
    "Ranges replace whole base lines. Use new=\"\" to delete them. Keep edits non-overlapping and avoid no-ops. "
    "Use null for unused fields. Blocked or failed requires empty edits and reads. "
    "Start summary with SCOPE_BLOCKED: if scope prevents a sound fix. The host runs verification."
)


def _identity(run, item, attempt):
    return dict(instance_id=run["instance_id"], run_id=run["run_id"], slice_id=item["slice_id"],
                round_id=attempt["round_id"], base_sha=attempt["base_sha"])


def _prompt(repo, state, run, item, attempt, policy):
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
        **_identity(run, item, attempt), "expected_head_sha": attempt["expected_head_sha"],
        "spec_version": attempt["spec_version"], **prompt_spec,
        "findings": attempt["findings"] or "", "note": attempt["note"],
    }
    if (
        run["goal"]
        and not frozen_spec.get("plan")
        and not frozen_spec.get("goal")
        and run["goal"] != frozen_spec.get("intent")
    ):
        payload["goal"] = run["goal"]
    staged = {**attempt, "dynamic_read_pins": list(attempt["dynamic_read_pins"])}
    payload.update(_context_pack.initial(repo, state, run, staged, policy))
    if "rebase_conflicts" in attempt:
        payload.pop("edits", None)
        payload["rebase_conflicts"] = attempt["rebase_conflicts"]
    # Keep shared inputs ahead of slice-specific fields for prompt caching.
    shared = ("instance_id", "base_sha", "branch_goal", "plan_role", "documents")
    prefix = {key: payload[key] for key in shared if key in payload}
    prompt = _context_pack.encode(prefix | payload, policy.max_initial_bytes)
    attempt["dynamic_read_pins"] = staged["dynamic_read_pins"]
    if "missing_context_refs" in staged:
        attempt["missing_context_refs"] = staged["missing_context_refs"]
    return prompt


def _turn(rounds, repo, state, run, item, attempt, prompt, session, number, previous, policy):
    reservation = attempt
    if number:
        budget = attempt["budget"]
        key = _budget.context_id(budget["attempt_id"], number)
        reservation = {"budget": dict(budget, attempt_id=key, max_attempts=1), "attempt_states": {}}

    def save():
        with state.slice_transaction(run["run_id"], item["slice_id"]):
            if number:
                attempt["context_attempt_states"].update(reservation["attempt_states"])
                attempt["context_rounds"] = number
            rounds._save(state, run["run_id"], item["slice_id"], attempt, finished=False, prior_turn=previous)

    bound = None

    def bind(binding):
        nonlocal bound
        if (quota.closed or binding.lease_id != attempt["lease_id"] or binding.generation != attempt["generation"]
                or not binding.thread_id or not binding.turn_id):
            raise BbxError("lease", "LEASE_MISMATCH", item["slice_id"])
        rounds.bind_lease(repo, binding, attempt_id=next(reversed(quota.states)))
        bound = binding

    quota = _budget.WorkerBudget(repo, reservation, save, rounds.worker_events)
    budget = quota.budget
    try:
        if not number:
            prompt = _prompt(repo, state, run, item, attempt, policy)
        cwd = directory(state.workspace_root / WORKER_CWD_DIR, create=True)
        if cwd.resolve() != cwd or stat.S_IMODE(cwd.stat().st_mode) != 0o700 or any(cwd.iterdir()):
            raise BbxError("worktree", "WORKER_PATH_DENY", str(cwd))
    except (OSError, ValueError) as exc:
        return quota.settle(TurnResult(False, 1, phase="context", reason="INVALID_CONTEXT", detail=str(exc)))
    except BbxError as exc:
        return quota.settle(TurnResult(False, exc.exit_code, phase=exc.phase, reason=exc.code, detail=str(exc)))
    request = TurnRequest(
        cwd=str(cwd), repo=str(repo), prompt=prompt, sandbox="readonly", role="worker",
        model=budget.frozen_model, effort=attempt["effort"],
        instructions=WORKER_HARNESS_INSTRUCTIONS, output_schema=WORKER_RECEIPT_SCHEMA,
        expected_pool_instance_id=previous.pool_instance_id if number else None,
        session_id=session, budget=budget, timeout_sec=None,
        lease_id=attempt["lease_id"], generation=attempt["generation"],
        reserve_attempt=quota.reserve_attempt, confirm_start=quota.confirm_start, on_pool_binding=bind,
    )
    try:
        quota.reserve_attempt()
        try:
            turn = rounds.worker_turn(request)
        except BbxError as exc:
            turn = TurnResult(False, exc.exit_code, session_id=request.session_id,
                              phase=exc.phase, reason=exc.code, detail=str(exc),
                              start_unknown=exc.phase not in ("preflight", "budget", "ledger"))
        except Exception as exc:
            turn = TurnResult(False, TEMP_FAILURE_EXIT_CODE, session_id=request.session_id,
                              reason="TURN_INTERRUPTED", detail=str(exc), start_unknown=True)
    except BbxError as exc:
        turn = TurnResult(False, exc.exit_code, phase=exc.phase, reason=exc.code, detail=str(exc))
    if turn.ok and (number or turn.worker_state == "need_context") and (
            not bound or turn.session_id != bound.thread_id
            or turn.pool_instance_id and turn.pool_instance_id != bound.pool_instance_id
            or turn.turn_id and turn.turn_id != bound.turn_id):
        turn = TurnResult(False, TEMP_FAILURE_EXIT_CODE, phase="lease", reason="POOL_BINDING_MISMATCH",
                          start_unknown=True)
    if turn.ok and turn.worker_state == "need_context":
        turn = replace(turn, pool_instance_id=bound.pool_instance_id, turn_id=bound.turn_id)
    result = quota.settle(turn)
    if number:
        attempt["context_attempt_states"].update(quota.states)
    return result


def dispatch(rounds, repo, state, run, item, attempt):
    policy = get_worker_context_policy()
    number = total = 0
    session = attempt["session_id"]
    turn = None
    try:
        if attempt.get("reason"):
            raise BbxError("budget", attempt["reason"])
        prompt = None
        while True:
            turn = _turn(rounds, repo, state, run, item, attempt, prompt, session, number, turn, policy)
            if not turn.ok or not turn.can_release_checkout:
                return turn
            if turn.worker_state != "need_context":
                if turn.reads or turn.edits and turn.worker_state != "completed":
                    raise BbxError("worker", "INVALID_WORKER_RECEIPT")
                return turn
            if turn.edits or not turn.reads or not turn.session_id:
                raise BbxError("worker", "INVALID_WORKER_RECEIPT")
            session = turn.session_id
            number += 1
            identity = _identity(run, item, attempt)
            if intent := attempt["spec"]["intent"]:
                identity["intent"] = intent
            prompt = _context_pack.supplement(repo, attempt, turn.reads, policy, number, total, identity)
            total += len(prompt.encode())
    except (OSError, ValueError) as exc:
        return TurnResult(False, 1, phase="context", reason="INVALID_CONTEXT", detail=str(exc))
    except BbxError as exc:
        return replace(turn or TurnResult(False, exc.exit_code), ok=False, exit_code=exc.exit_code,
                       phase=exc.phase, reason=exc.code, detail=str(exc))
