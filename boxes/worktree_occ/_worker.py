"""Worker prompt, authorization and runner callbacks."""

from contracts.primitives.json_strict import dumps_strict
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from vocab import BbxError, TEMP_FAILURE_EXIT_CODE

from . import _budget, _git as g, _jj_backend as jj
from ._spec import spec_fields


_PRIMARY_SOURCE_INSTRUCTIONS = (
    "First consult any primary-source files explicitly referenced by plan or prior_review "
    "as strictly read-only references; never modify them or scan unreferenced session logs. "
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
    "- If the allowed scope prevents a sound fix, return blocked with an empty deliverables list "
    "and start summary with SCOPE_BLOCKED: explaining the required scope change.\n"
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
        "instance_id": run["instance_id"],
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


def dispatch(rounds, repo, state, run, item, attempt):
    def save():
        with state.slice_transaction(run["run_id"], item["slice_id"]):
            rounds._save(state, run["run_id"], item["slice_id"], attempt, finished=False)

    def bind(binding):
        if (binding.lease_id != attempt["lease_id"] or binding.generation != attempt["generation"]
                or not binding.thread_id or not binding.turn_id):
            raise BbxError("lease", "LEASE_MISMATCH", item["slice_id"])
        rounds.bind_lease(repo, binding, attempt_id=next(reversed(quota.states)))

    quota = _budget.WorkerBudget(repo, attempt, save, rounds.worker_events)
    budget = quota.budget
    try:
        if attempt.get("reason") == "BUDGET_PARALLEL_EXCEEDED":
            raise BbxError("budget", "BUDGET_PARALLEL_EXCEEDED")
        wt, graph = jj.inspect_worker_binding(state, run, item, rounds.fence)
        request = TurnRequest(
            cwd=str(wt), repo=str(repo), graph_dir=str(graph),
            prompt=_prompt(run, item, attempt, attempt["note"], attempt["findings"]),
            sandbox="worktree", role="worker", model=budget.frozen_model, effort=attempt["effort"],
            instructions=WORKER_HARNESS_INSTRUCTIONS, output_schema=WORKER_RECEIPT_SCHEMA,
            session_id=attempt["session_id"], budget=budget, timeout_sec=None,
            lease_id=attempt["lease_id"], generation=attempt["generation"],
            reserve_attempt=quota.reserve_attempt, confirm_start=quota.confirm_start, on_pool_binding=bind,
        )
        quota.reserve_attempt()
        try:
            turn = rounds.worker_turn(request)
        except BbxError as exc:
            turn = TurnResult(False, exc.exit_code, session_id=request.session_id,
                              phase=exc.phase, reason=exc.code, detail=str(exc),
                              start_unknown=exc.phase not in ("preflight", "budget", "ledger"))
        except Exception as exc:
            turn = TurnResult(False, TEMP_FAILURE_EXIT_CODE, session_id=request.session_id,
                              reason="TURN_INTERRUPTED", detail=str(exc), can_retry_salvage=True, start_unknown=True)
    except BbxError as exc:
        turn = TurnResult(False, exc.exit_code, phase=exc.phase, reason=exc.code, detail=str(exc))
    return quota.settle(turn)
