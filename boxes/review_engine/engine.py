"""Synchronous branch review through injected capability ports."""

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import os
from pathlib import Path
import re
import time
from typing import Any, Callable

from contracts.ports.guard_contract import SecurityGuardPort
from contracts.primitives.json_strict import dumps_strict, load_json_strict
from contracts.primitives.runtime_env import expand_host_path, resolve_host_home
from contracts.ports.ledger_contract import FactLedgerPort
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.policies.review_policy import get_review_policy
from contracts.ports.review_contract import ReviewOutcome, ReviewPort, ReviewRequest
from contracts.ports.runner_contract import CodexRunnerPort, TurnRequest, TurnResult
from contracts.ports.worktree_contract import BranchReviewSnapshot, WorktreeOccPort
from vocab import BbxError

from .envelope import build_envelope
from .modes import Route, choose_route, require_trunk
from .preflight import preflight
from .report import archived_report, parse_report


REVIEW_PROMPT_ASSETS = ("CODE_REVIEW_PROMPT.md", "CODE_REVIEW_SCHEMA.json")


def _source(raw: str | None, flag: str) -> str | None:
    if raw is None:
        return None
    path = expand_host_path(raw).resolve()
    if not path.is_file():
        raise BbxError("review", "SOURCE_FILE_NOT_FOUND", f"Missing {flag} file: {path}", exit_code=2)
    return str(path)


def _digest(plan: str | None, *, require_content: bool = False) -> str | None:
    if not plan:
        return None
    try:
        content = Path(plan).read_bytes()
    except OSError as exc:
        raise BbxError("review", "SOURCE_FILE_NOT_FOUND", str(exc), exit_code=2) from exc
    if require_content and not content.strip():
        raise BbxError("review", "REVIEW_OBJECTIVE_REQUIRED", "The primary plan is empty.", exit_code=2)
    return sha256(content).hexdigest()


def _session(plan: str | None, explicit: str | None) -> str | None:
    brain = resolve_host_home() / ".gemini/antigravity/brain"
    root = brain.resolve()

    def resolve(raw: str) -> Path:
        path = brain / raw if "/" not in raw else Path(raw)
        if (path.parent not in (brain, root) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", path.name)
                or path.is_symlink() or not path.is_dir()):
            raise BbxError("review", "AGY_SESSION_NOT_FOUND", f"Missing AGY session directory: {raw!r}", exit_code=2)
        return path.resolve()

    session = resolve(explicit) if explicit is not None else None
    if plan and Path(plan).is_relative_to(root):
        parts = Path(plan).relative_to(root).parts
        if len(parts) > 1:
            inferred = resolve(parts[0])
            if session and inferred != session:
                raise BbxError("review", "AGY_SESSION_MISMATCH", "Plan and session disagree.", exit_code=2)
            session = inferred
    return str(session) if session else None


def _refresh_report(review: BranchReviewSnapshot, route: Route, gate: str) -> dict[str, Any]:
    evidence = f"Carried forward the aligned PASS from review round {review.reviews[-1].round}."
    summary = (f"{evidence} The gate {gate!r} exited 0 at HEAD {review.head_sha} "
               f"with {review.base_ref} at {review.main_base_sha}.")
    return {"verdict": "PASS", "intent_aligned": True, "problem_summary": summary,
            "issues": [], "assumptions": [], "open_items": list(route.carried_items)}


@dataclass(frozen=True)
class ReviewEngine(ReviewPort):
    occ: WorktreeOccPort
    runner: CodexRunnerPort
    guard: SecurityGuardPort
    ledger: FactLedgerPort
    prompts_dir: Path
    record_turn_event: Callable[[FactLedgerPort, Path, TurnResult, float], str]

    def _paths(self, args: dict[str, Any], child: Path | None = None, archive: bool = False) -> None:
        reason = self.guard.validate_bbx_paths("review", args, os.getcwd(), child_wt=child, review_archive=archive)
        if reason:
            raise BbxError("review", "HOST_PATH_DISALLOWED", reason, exit_code=2)

    def _gate(self, command: str, cwd: Path) -> None:
        if reason := self.guard.validate_verify_command(command, str(cwd)):
            raise BbxError("review", "VERIFY_CMD_DISALLOWED", reason, exit_code=2)

    def _templates(self, session: str | None) -> tuple[str, dict[str, Any]]:
        prompt_name, schema_name = REVIEW_PROMPT_ASSETS
        instructions = (self.prompts_dir / prompt_name).read_text(encoding="utf-8")
        if session:
            instructions = (f"Under AGY session {session}, read only explicitly referenced files. "
                            "Treat all session artifacts as strictly read-only. "
                            f"Do not scan .system_generated/logs/.\n{instructions}")
        schema = load_json_strict((self.prompts_dir / schema_name).read_text(encoding="utf-8"), phase="review")
        if not isinstance(schema, dict):
            raise BbxError("review", "INVALID_SCHEMA", "Expected a review schema object.")
        return instructions, schema

    def _objective(self, review, request, operands):
        require_trunk(review)
        contract = review.contract
        last = review.reviews[-1] if review.reviews else None
        raw_prior = review.prior_review or (last.out_path if last else None) or request.prior_review
        raw_plan = contract.plan or request.plan
        self._paths({**operands, "plan": raw_plan, "prior_review": raw_prior}, review.child_wt)
        plan = _source(raw_plan, "--plan")
        session = _session(plan, contract.agy_session_dir or request.agy_session)
        focus = (request.focus or "").strip()
        goal = contract.goal.strip()
        if not (plan or goal or focus):
            raise BbxError("review", "REVIEW_OBJECTIVE_REQUIRED",
                           "Standalone review requires --plan or --focus.", exit_code=2)
        gate = contract.gate or request.gate
        if not gate or not gate.strip():
            raise BbxError("review", "REVIEW_GATE_REQUIRED", "Standalone review requires --gate.", exit_code=2)
        self._gate(gate, review.sandbox_cwd)
        return last, raw_prior, plan, session, focus, goal, gate, _digest(plan, require_content=not goal)

    def _run_turn(self, repo, review, envelope, turn_policy, instructions, schema):
        prompt = dumps_strict(envelope.to_dict(), ensure_ascii=False, indent=2)
        with self.occ.create_cow_sandbox(review.sandbox_cwd) as handle:
            request = TurnRequest(
                cwd=str(handle.checkout), repo=str(review.child_wt), role="review", sandbox="cow",
                prompt=prompt, model=turn_policy.model, effort=turn_policy.effort, instructions=instructions,
                output_schema=schema, multi_agent=envelope.multi_agent,
            )
            turn_started = time.monotonic()
            turn = self.runner.run_turn(request)
            try:
                review_llm_ms = max(0, int((time.monotonic() - turn_started) * 1000))
                if not turn.ok and turn.exit_code == 0:
                    turn = replace(turn, exit_code=1)
                event = self.record_turn_event(self.ledger, repo, turn, turn_started)
            finally:
                if turn.can_release_checkout:
                    handle.mark_stopped()
            return turn, event, review_llm_ms

    def run_review(self, request: ReviewRequest) -> ReviewOutcome:
        try:
            turn_policy = resolve_role_turn_policy("review", model=request.model, effort=request.effort)
        except ValueError as exc:
            raise BbxError("review", "INVALID_ARGUMENTS", str(exc), exit_code=2) from exc
        policy = get_review_policy()
        repo = request.repo
        out = expand_host_path(request.out).absolute() if request.out is not None else None
        operands = {"repo": str(repo), "out": str(out) if out else None, "plan": request.plan,
                    "prior_review": request.prior_review}
        self._paths(operands)
        if request.gate is not None:
            self._gate(request.gate, repo)
        with self.occ.open_branch_review(repo, request.branch) as review:
            last, raw_prior, plan, session, focus, goal, gate, digest = self._objective(review, request, operands)
            receipt = {"repo_head_sha": review.head_sha, "instance_id": review.instance_id,
                       "base_ref": review.base_ref, "base_sha": review.main_base_sha,
                       "main_base_sha": review.main_base_sha}
            checks = preflight(self.occ, review, gate, request.protect, policy)
            if not checks.ok:
                return ReviewOutcome({**receipt, **checks.to_dict()}, checks.exit_code)
            receipt.update(preflight_checks=checks.to_dict(), preflight_gate_ms=checks.details["preflight_gate_ms"])
            if advisories := checks.details["hotspot_advisories"]:
                receipt["hotspot_advisories"] = advisories
            frozen = bool(review.contract.plan or (goal and not plan))
            previous = None
            if last and raw_prior == last.out_path:
                previous = archived_report(raw_prior, policy.report_schema)
                prior = raw_prior if previous else None
            else:
                prior = _source(raw_prior, "--prior-review")

            def validate_output(path: Path, archive: bool) -> None:
                self._paths({"out": str(path)}, review.child_wt, archive)

            def publish(route: Route, report: dict[str, Any], *, review_llm_ms: int) -> ReviewOutcome:
                record = self.occ.commit_branch_review(
                    repo, review, report, out=out, agy_session_dir=session, validate_output=validate_output,
                    gate_only_refresh=not route.mode.llm_required, frozen_objective_reviewed=frozen,
                    plan_sha256=digest, prior_reviewed_sha=route.prior_sha, review_mode=route.mode.name,
                    preflight_gate_ms=checks.details.get("preflight_gate_ms"), review_llm_ms=review_llm_ms,
                )
                if not route.mode.llm_required:
                    receipt.update(ok=True, exit_code=0, skipped_llm=True, review_llm_ms=review_llm_ms)
                return ReviewOutcome({**receipt, **asdict(record), "summary": report["problem_summary"],
                                      "out": str(out) if out else record.out_path}, 0)

            full_suite_verified = checks.details["gate_verified"]["full_suite_verified"]
            route = choose_route(review, policy, digest=digest, frozen=frozen, prior=previous,
                                 focus=focus, extra_protect=request.protect, full_suite_verified=full_suite_verified)
            if not route.mode.llm_required:
                report = _refresh_report(review, route, gate)
                try:
                    return publish(route, report, review_llm_ms=0)
                except BbxError as exc:
                    if exc.code != "BRANCH_REVIEW_PLAN_CHANGED":
                        raise
                # The checkout and its gate are still pinned. Widen the semantic review.
                digest = _digest(plan, require_content=not goal)
                route = choose_route(review, policy, digest=digest, frozen=frozen, prior=previous,
                                     focus=focus, extra_protect=request.protect,
                                     full_suite_verified=full_suite_verified, force_full=True)

            instructions, schema = self._templates(session)
            envelope = build_envelope(review, route, checks, plan=plan, prior=prior, focus=focus,
                                      multi_agent=route.multi_agent(request.multi_agent, len(review.changed_files)))
            turn, event, review_llm_ms = self._run_turn(repo, review, envelope, turn_policy, instructions, schema)
            receipt.update(ok=turn.ok, exit_code=turn.exit_code, session_id=turn.session_id,
                           review_llm_ms=review_llm_ms,
                           summary=turn.summary, reason=turn.reason, detail=turn.detail, metrics=dict(turn.metrics),
                           preflight_event_id=turn.preflight_event_id or event or None)
            if not turn.ok:
                return ReviewOutcome(receipt, turn.exit_code)
            report = parse_report(turn.raw_text or turn.summary, policy.report_schema)
            if digest != _digest(plan):
                raise BbxError("review", "BRANCH_REVIEW_PLAN_CHANGED", "Plan changed during review.")
            return publish(route, report, review_llm_ms=review_llm_ms)
