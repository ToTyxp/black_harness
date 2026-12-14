"""Sole Composition Root wiring isolated V10 black boxes via contract ports."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time
from typing import Optional

from assembly._defaults import DEFAULT_CONFIG_DIR, DEFAULT_LOG_DIR
from boxes.agy_relay import AgyRelay
from boxes.codex_runner import CodexRunner
from boxes.fact_ledger import FactLedger
from boxes.security_guard import SecurityGuard
from boxes.worktree_occ import WorktreeOccEngine
from contracts.ledger_contract import FactEventInput
from contracts.lead_contract import LeadPort
from contracts.runner_contract import (
    AUTO_ESCALATE_MAX_EFFORT, WORKER_REASONING_EFFORTS, BudgetEnvelope, TurnRequest, TurnResult,
)
from contracts.worktree_contract import BranchContract, DEFAULT_BATCH_MAX_ATTEMPTS
from vocab import BbxError, parse_branch_ref, parse_commit_oid


AGY_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def agy_brain_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "brain"


def find_agy_session(raw: str) -> Path | None:
    brain = agy_brain_dir()
    path = brain / raw if AGY_SESSION_ID_RE.fullmatch(raw) else Path(raw)
    try:
        root = brain.resolve()
        if (path.is_absolute() and path.parent in (brain, root) and AGY_SESSION_ID_RE.fullmatch(path.name)
                and not path.is_symlink() and path.is_dir()):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def resolve_log_dir(override: Optional[Path] = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    raw = os.environ.get("BBX_LOG_DIR", "").strip() or DEFAULT_LOG_DIR
    return Path(raw).expanduser().resolve()


def resolve_config_dir(override: Optional[Path] = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    raw = os.environ.get("BBX_CONFIG_DIR", "").strip() or DEFAULT_CONFIG_DIR
    return Path(raw).expanduser().resolve()


def resolve_hooks_dir(override: Optional[Path] = None) -> Optional[Path]:
    if override is not None:
        return Path(override).expanduser().resolve()
    runtime_root = Path(__file__).resolve().parents[1]
    bundled = runtime_root / "hooks"
    if (bundled / "pre-commit").is_file() and (bundled / "commit-msg").is_file():
        return bundled
    return None


@dataclass(frozen=True)
class RuntimeContainer:
    guard: SecurityGuard
    ledger: FactLedger
    runner: CodexRunner
    occ: WorktreeOccEngine
    config_dir: Path
    log_dir: Path
    prompts_dir: Path
    relay: LeadPort
    hooks_dir: Path | None = None

    def worker_engine(self, attempts: int, width: int) -> WorktreeOccEngine:
        return _worker_engine(self.guard, self.runner, self.ledger, self.hooks_dir, attempts, width)


def safe_append_event(ledger: FactLedger, event: FactEventInput) -> str:
    if event.action == "turn_preflight":
        return str(ledger.append_event(event) or "")
    try:
        return str(ledger.append_event(event))
    except Exception:
        return ""


def record_rejection(code: str, *, ledger: FactLedger | None = None, repo: str = "", budget: bool = False) -> None:
    safe_append_event(
        ledger if ledger is not None else FactLedger(resolve_log_dir()),
        FactEventInput(
            "bbx_cli", "budget_rejected" if budget else "cli_rejected", 2, True,
            "BUDGET_REJECTED" if budget else "TOOL_EXEC_ERROR", repo=repo, raw_diag=code,
        ),
    )


def merge_receipt_key(repo: str | Path, branch: str, verified_sha: str) -> str | None:
    """Identify a successful merge by its canonical repository, target ref, and commit."""
    try:
        ref = parse_branch_ref(branch)
        if "/" not in branch:
            ref = parse_branch_ref(f"feat/{branch}")
        oid = parse_commit_oid(verified_sha)
    except BbxError:
        return None
    if not ref.startswith("refs/heads/feat/"):
        return None
    digest = sha256(f"{repo}\0{ref}\0{oid}".encode("utf-8", "surrogateescape")).hexdigest()
    return f"merge_cli_{digest}"


def _turn_anomaly_type(turn: TurnResult) -> str:
    if turn.reason == "LEDGER_WRITE_FAILED":
        return "LEDGER_WRITE_FAILED"
    if turn.ok or turn.reason == "turn_cancelled":
        return "NONE"
    if turn.reason == "turn_timeout":
        return "TURN_TIMEOUT"
    if turn.reason == "turn_loop_breaker":
        return "TURN_LOOP_BREAKER"
    if "proxy" in turn.reason.lower():
        return "PROXY_PREFLIGHT_FAIL"
    return "TURN_EXEC_ERROR"


def record_codex_turn_event(ledger: FactLedger, repo: str | Path, turn: TurnResult, started: float,
                            attempt_id: str | None = None) -> str:
    duration_ms = int((time.monotonic() - started) * 1000)
    anomaly = _turn_anomaly_type(turn)
    repo_path = str(repo)
    rejected = turn.reason == "budget_rejected"
    if rejected:
        anomaly = "BUDGET_REJECTED"
    return safe_append_event(
        ledger,
        FactEventInput(
            component="codex_runner",
            correlation_id=attempt_id,
            idempotency_key=f"{attempt_id}:finish" if attempt_id else None,
            action="budget_rejected" if rejected else "turn_complete" if turn.ok else "turn_failed",
            exit_code=turn.exit_code,
            is_anomaly=anomaly != "NONE",
            anomaly_type=anomaly,
            workspace=repo_path,
            repo=repo_path,
            raw_diag=turn.detail or turn.reason,
            duration_ms=duration_ms,
            metrics=turn.metrics,
            preflight_event_id=turn.preflight_event_id,
        ),
    )


def build_runtime(
    *,
    config_dir: Optional[Path] = None,
    log_dir: Optional[Path] = None,
    snapshot_root: Optional[str] = None,
    hooks_dir: Optional[Path] = None,
) -> RuntimeContainer:
    cfg = resolve_config_dir(config_dir)
    logs = resolve_log_dir(log_dir)
    runtime_root = Path(__file__).resolve().parents[1]
    root_marker = snapshot_root or str(runtime_root)
    source_prompts = runtime_root / "boxes" / "conductor" / "prompts"
    prompts_dir = source_prompts if source_prompts.is_dir() else runtime_root.parent / "bbx-conductor" / "prompts"
    guard = SecurityGuard()
    ledger = FactLedger(logs)
    runner = CodexRunner(
        approval_handler=guard.evaluate_rpc_approval,
        config_dir=cfg,
        snapshot_root=root_marker,
        seatbelt_denied_paths=guard.worker_seatbelt_denied_paths,
    )

    hooks = resolve_hooks_dir(hooks_dir)
    occ = _worker_engine(guard, runner, ledger, hooks, DEFAULT_BATCH_MAX_ATTEMPTS, 1)
    return RuntimeContainer(
        guard=guard,
        ledger=ledger,
        runner=runner,
        occ=occ,
        config_dir=cfg,
        log_dir=logs,
        prompts_dir=prompts_dir,
        relay=AgyRelay(cfg),
        hooks_dir=hooks,
    )


def check_budget(contract: BranchContract, model: str | None, effort: str | None,
                 attempts: int, width: int) -> None:
    levels = WORKER_REASONING_EFFORTS
    if (attempts < 1 or (contract.max_attempts is not None and attempts > contract.max_attempts)
            or (contract.max_parallel is not None and width > contract.max_parallel)
            or (contract.deadline_ts is not None and time.time() >= contract.deadline_ts)
            or (model and contract.frozen_model and model != contract.frozen_model)
            or (effort and contract.max_effort and levels.index(effort) > levels.index(contract.max_effort))):
        raise BbxError("budget", "BUDGET_REJECTED", exit_code=2)


def _worker_engine(guard: SecurityGuard, runner: CodexRunner, ledger: FactLedger, hooks: Path | None,
                   attempts: int, width: int) -> WorktreeOccEngine:
    # Each CLI dispatch owns its retry window. OCC persists actual starts across dispatches.
    consumed = {}

    def logged_worker_turn(req: TurnRequest) -> TurnResult:
        prompt = json.loads(req.prompt)
        rid, sid = prompt["run_id"], prompt["slice_id"]
        run = occ.status(Path(req.repo), rid, sid)["run"]
        contract = BranchContract(**run["branch_contract"])
        rounds = run["slices"][sid]["rounds"]
        remaining = attempts - consumed.get((rid, sid), 0)
        if contract.max_attempts is not None:
            # A recovered worker without a start report cannot prove unused quota.
            reports = [row.get("turn", {}).get("metrics", {}).get("started_attempt_ids")
                       for row in rounds[:-1] if row["dispatch_kind"] == "worker"]
            used = sum(len(ids) if ids is not None else contract.max_attempts for ids in reports)
            remaining = min(remaining, contract.max_attempts - used)
        prefix = f'{run["instance_id"]}:{rid}:{sid}:{prompt["round_id"]}'
        reserved = []
        failure = None

        def reserve(previous: str | None) -> str:
            nonlocal failure
            if previous != (reserved[-1] if reserved else None) or len(reserved) >= remaining:
                raise BbxError("budget", "BUDGET_REJECTED")
            attempt_id = f"{prefix}:{len(reserved) + 1}"
            try:
                event_id = safe_append_event(ledger, FactEventInput(
                    "codex_runner", "turn_preflight", 0, repo=req.repo, workspace=req.repo,
                    idempotency_key=f"{attempt_id}:reserve", correlation_id=attempt_id,
                ))
                if not event_id:
                    raise BbxError("ledger", "LEDGER_WRITE_FAILED")
            except (BbxError, OSError) as exc:
                failure = BbxError("ledger", "LEDGER_WRITE_FAILED")
                raise failure from exc
            reserved.append(attempt_id)
            return attempt_id

        started = time.monotonic()
        try:
            check_budget(contract, req.model, req.effort, remaining, width)
            budget = BudgetEnvelope(
                frozen_model=contract.frozen_model, max_effort=contract.max_effort or AUTO_ESCALATE_MAX_EFFORT,
                max_attempts=remaining, max_parallel=contract.max_parallel or width,
                deadline_ts=contract.deadline_ts, attempt_id=reserve(None),
            )
            res = runner.run_turn(replace(req, budget=budget, reserve_attempt=reserve))
            if failure:
                res = replace(res, ok=False, exit_code=1, reason=failure.code, phase=failure.phase)
        except BbxError as exc:
            reason = "budget_rejected" if exc.phase == "budget" else exc.code
            res = TurnResult(False, exc.exit_code, session_id=req.session_id, phase=exc.phase, reason=reason)

        ids = res.started_attempt_ids
        consumed[rid, sid] = consumed.get((rid, sid), 0) + len(ids)
        res = replace(res, metrics={**res.metrics, "started_attempt_ids": list(ids)})
        for attempt_id in reserved[:-1]:
            record_codex_turn_event(ledger, req.repo, TurnResult(False, 1, reason="tier_retry"), started, attempt_id)
        evt_id = record_codex_turn_event(ledger, req.repo, res, started, reserved[-1] if reserved else None)
        return replace(res, preflight_event_id=res.preflight_event_id or evt_id or None)

    occ = WorktreeOccEngine(worker_turn=logged_worker_turn, git_fence=guard.check_git_fence, hooks_dir=hooks)
    return occ
