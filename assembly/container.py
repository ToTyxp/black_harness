"""Sole Composition Root wiring isolated V10 black boxes via contract ports."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import fcntl
from functools import partial
from hashlib import sha256
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from contracts.primitives import runtime_env
from boxes.agy_relay import AgyRelay
from boxes.codex_runner import DRAIN_TIMEOUT_SEC, PROCESS_SHUTDOWN_TIMEOUT_SEC, CodexRunner
from boxes.fact_ledger import FactLedger
from boxes.review_engine import ReviewEngine
from boxes.security_guard import SecurityGuard
from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.guard_contract import BranchBindingLookup, GuardVerdict, HostToolRequest
from contracts.ports.ledger_contract import FactEventInput
from contracts.ports.lead_contract import LeadPort
from contracts.ports.review_contract import ReviewPort
from contracts.ports.runner_contract import (
    RUNNER_AUTHORITY_PROTOCOL, AttemptIdentity, CodexRunnerPort, PoolLiveSnapshot, StopConfirmation, TurnResult,
    runner_authority_for,
)
from contracts.ports.worktree_contract import MergeConfirmation, MergeReceipt, WorkerEvents
from vocab import HEADS_PREFIX, BbxError, parse_branch_ref, parse_commit_oid


AGY_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
TURN_BUDGET_REJECTIONS = ("budget_rejected", "BUDGET_PARALLEL_EXCEEDED")
OCC_WRITERS_LOCK = ".occ-writers.lock"


@contextmanager
def occ_writer(config_dir: Path):
    """Keep an installed writer on the current snapshot through the end of its operation."""
    runtime = Path(__file__).resolve().parents[1]
    if runtime.name != "bbx-runtime":
        yield
        return
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(config_dir / OCC_WRITERS_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        runtime_env.verify_current_snapshot(runtime)
        yield fd
    finally:
        os.close(fd)


def drain_under_launch_lock(
    config_dir: Path, swap_fn: Callable[[], None],
    timeout_sec: float = DRAIN_TIMEOUT_SEC + 2 * PROCESS_SHUTDOWN_TIMEOUT_SEC,
) -> None:
    """Call after draining OCC writers and before running release smoke checks."""
    runner: CodexRunnerPort = CodexRunner(config_dir=resolve_config_dir(config_dir))
    runner.drain_under_launch_lock(swap_fn, timeout_sec)


def agy_brain_dir() -> Path:
    return runtime_env.resolve_host_home() / ".gemini" / "antigravity" / "brain"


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
        return runtime_env.expand_host_path(override).resolve()
    return runtime_env.resolve_log_dir()


def resolve_config_dir(override: Optional[Path] = None) -> Path:
    if override is not None:
        return runtime_env.expand_host_path(override).resolve()
    return runtime_env.resolve_config_dir()


def resolve_hooks_dir(override: Optional[Path] = None) -> Optional[Path]:
    if override is not None:
        return runtime_env.expand_host_path(override).resolve()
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
    review: ReviewPort
    relay: LeadPort
    hooks_dir: Path | None = None

    @property
    def branch_binding(self) -> BranchBindingLookup:
        """Keep delegation identity and active scopes together in OCC's worktree snapshot."""
        return self.occ

    def collect_garbage(self, repo: Path, *, apply: bool = False) -> dict[str, Any]:
        inventory = self.occ.gc(repo, apply=apply)
        primary = runtime_env.resolve_primary_worktree(repo)
        paths = runtime_env.lead_binding_paths(repo, primary) + tuple(map(Path, inventory["historical_worktrees"]))
        primary_keys = tuple(runtime_env.lead_binding_keys((primary,), identity)[0]
                             for identity in inventory["sealed_instances"])
        sealed_keys = tuple(key for identity in inventory["sealed_instances"]
                            for key in runtime_env.lead_binding_keys(paths, identity))
        return {**inventory, "runner": self.runner.gc(apply=apply),
                "relay": self.relay.gc(apply=apply, sealed_keys=sealed_keys, primary_keys=primary_keys)}

    def merge_main(self, repo: Path, branch: str, verified_sha: str, *, cleanup: bool,
                   confirm: Callable[[MergeConfirmation], bool]) -> MergeReceipt:
        receipt = self.occ.merge_main(repo, branch, verified_sha, cleanup=cleanup, confirm=confirm)
        if cleanup:
            self.cleanup_merged_trunk(repo, receipt)
        return receipt

    def cleanup_merged_trunk(self, repo: Path, receipt: MergeReceipt) -> None:
        try:
            self.occ.gc(repo, apply=True, instance_ids=(receipt.instance_id,))
        except Exception as exc:
            safe_append_event(self.ledger, FactEventInput(
                "bbx_cli", "other_tool", 1, True, "TOOL_EXEC_ERROR", repo=str(repo),
                raw_diag=f"merge cleanup failed: {type(exc).__name__}",
            ))

    def _confirm_absent(
        self, identity: AttemptIdentity, snapshot: PoolLiveSnapshot, binding: Mapping[str, Any],
    ) -> StopConfirmation:
        if not snapshot.reachable:
            return StopConfirmation(False, "binding_unknown")
        authority = binding.get("runner_authority")
        can_fence = (
            isinstance(authority, Mapping)
            and type(authority.get("protocol")) is int and authority["protocol"] >= RUNNER_AUTHORITY_PROTOCOL
            and authority.get("config_dir_sha256") == runner_authority_for(self.config_dir)["config_dir_sha256"]
        )
        if not snapshot.running:
            if can_fence and binding.get("host_exited") is True:
                return self.runner.fence_offline_unstarted(identity)
            return StopConfirmation(False, "binding_unknown")
        pool = snapshot.pool_instance_id
        if not isinstance(pool, str) or not pool.strip():
            return StopConfirmation(False, "binding_unknown")
        # A queued withdrawal may belong to an older pool. Only its full attempt identity is known here.
        return self.runner.interrupt_turn(
            pool_instance_id=None, lease_id=identity.lease_id, generation=identity.generation,
            request_id=identity.request_id, attempt_id=identity.attempt_id, allow_unstarted_fence=can_fence,
        )

    def confirm_stopped(self, binding: Mapping[str, Any]) -> StopConfirmation:
        """Prefer recorded evidence. Only the issuing runtime may fence an absent reservation."""
        pool = binding.get("pool_instance_id")
        lease = binding.get("lease_id")
        generation = binding.get("generation")
        request, attempt = binding.get("request_id"), binding.get("attempt_id")
        try:
            identity = AttemptIdentity(request, attempt, lease, generation)
        except ValueError:
            return StopConfirmation(False, "binding_unknown")
        thread, turn = binding.get("thread_id"), binding.get("turn_id")
        proof = self.runner.recorded_stop(request, attempt, lease, generation, pool, thread, turn)
        if proof.confirmed:
            return proof
        if pool is None:
            snapshot = self.runner.read_pool_live_status()
            matches = [row for row in snapshot.live_turns
                       if row.get("lease_id") == lease and row.get("generation") == generation]
            if not matches and thread is None and turn is None:
                return self._confirm_absent(identity, snapshot, binding)
            if len(matches) != 1:
                return StopConfirmation(False, "binding_unknown")
            live = matches[0]
            pool = live.get("pool_instance_id")
            if thread not in (None, live.get("session_id")) or turn not in (None, live.get("turn_id")):
                return StopConfirmation(False, "binding_mismatch")
            turn = live.get("turn_id")
            if turn is not None:
                thread = live.get("session_id")
        if not isinstance(pool, str) or not pool.strip():
            return StopConfirmation(False, "binding_unknown")
        # interrupt_turn waits for pool-side detach and returns a validated StopConfirmation.
        return self.runner.interrupt_turn(pool_instance_id=pool, lease_id=lease, generation=generation,
                                          thread_id=thread, turn_id=turn, request_id=request, attempt_id=attempt)


def safe_append_event(ledger: FactLedger, event: FactEventInput) -> str:
    if event.action == "turn_preflight":
        return str(ledger.append_event(event) or "")
    try:
        return str(ledger.append_event(event))
    except Exception:
        return ""


def safe_append_events(ledger: FactLedger, events: Sequence[FactEventInput]) -> tuple[str, ...]:
    try:
        return ledger.append_events(events)
    except Exception:
        return ()


def record_hook_verdict(
    ledger: FactLedger, req: HostToolRequest, verdict: GuardVerdict, *, provider: str, fallback: str,
) -> str:
    """Keep the host diagnostic and local evidence aligned without logging tool arguments."""
    denied = verdict.action == "deny"
    reason = verdict.reason or fallback
    if verdict.rule:
        reason = f"[{verdict.rule}] {reason}"
    safe_append_event(ledger, FactEventInput(
        component="runtime_hook", action=f"pre_tool_{verdict.action}", provider=provider,
        exit_code=1 if denied else 0, is_anomaly=denied,
        anomaly_type="SUBAGENT_GUARD_DENY" if denied else "NONE",
        workspace=req.workspace, repo=req.workspace, conversation_id=req.conversation_id,
        transcript_path=req.transcript_path, raw_diag=f"[{req.tool_name}] {reason}",
    ))
    return reason


def record_rejection(code: str, *, ledger: FactLedger | None = None, repo: str = "",
                     budget: bool = False, exit_code: int = 2) -> str:
    return safe_append_event(
        ledger if ledger is not None else FactLedger(resolve_log_dir()),
        FactEventInput(
            "bbx_cli", "budget_rejected" if budget else "cli_rejected", exit_code, True,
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
    if not ref.startswith(HEADS_PREFIX + "feat/"):
        return None
    digest = sha256(f"{repo}\0{ref}\0{oid}".encode("utf-8", "surrogateescape")).hexdigest()
    return f"merge_cli_{digest}"


def record_merge_session(ledger: FactLedger, event: FactEventInput, verified_sha: str) -> None:
    """Preserve the original commit spelling for readers matching exact references."""
    prefix = f"merge_sess_{event.conversation_id}_"
    commit = verified_sha[:12]
    safe_append_event(ledger, replace(
        event, action="merge_main", idempotency_key=prefix + commit.lower(), preflight_event_id=prefix + commit,
    ))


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


def record_repo_registration(ledger: FactLedger, repo: Path) -> None:
    # Delegation events retain only a workspace hash. Discovery needs just the local repository.
    safe_append_event(ledger, FactEventInput("bbx_cli", "other_tool", 0, repo=str(repo), workspace=str(repo)))


def record_worker_audit(ledger: FactLedger, repo: Path, result: Mapping[str, Any]) -> None:
    failure = result.get("failure")
    turn = result.get("turn")
    lease = result.get("lease_id")
    if (result.get("dispatch_kind") != "worker" or result.get("ok") is not False
            or not isinstance(turn, Mapping) or turn.get("ok") is not True
            or not isinstance(failure, Mapping) or failure.get("phase") != "audit"
            or failure.get("code") != "GIT_FENCE_DENY" or not isinstance(lease, str) or not lease):
        return
    safe_append_event(ledger, FactEventInput(
        "worktree_occ", "verify_failed", 1, True, "GIT_FENCE_DENY",
        repo=str(repo), workspace=str(repo), correlation_id=lease,
        metrics={"lease_id": lease, "session_id": turn.get("session_id")},
    ))


_review_branch = ContextVar("review_branch", default=None)


@contextmanager
def review_branch(branch: str):
    """Bind the synchronous review callback to this CLI invocation."""
    token = _review_branch.set(branch)
    try:
        yield
    finally:
        _review_branch.reset(token)


def record_codex_turn_event(ledger: FactLedger, repo: str | Path, turn: TurnResult, started: float,
                            attempt_id: str | None = None, *, branch: str | None = None) -> str:
    duration_ms = int((time.monotonic() - started) * 1000)
    anomaly = _turn_anomaly_type(turn)
    repo_path = str(repo)
    metrics = dict(turn.metrics)
    if turn.session_id:
        metrics["session_id"] = turn.session_id
    if label := branch or _review_branch.get():
        metrics["branch"] = label
    rejected = turn.reason in TURN_BUDGET_REJECTIONS
    if rejected:
        anomaly = "BUDGET_REJECTED"
    return safe_append_event(
        ledger,
        FactEventInput(
            component="codex_runner",
            provider="codex",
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
            metrics=metrics,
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
        sandbox_resolver=guard.resolve_turn_sandbox,
        config_dir=cfg,
        snapshot_root=root_marker,
        seatbelt_denied_paths=guard.worker_seatbelt_denied_paths,
    )

    hooks = resolve_hooks_dir(hooks_dir)

    def preflight(repo: str, attempt_id: str) -> str:
        return safe_append_event(ledger, FactEventInput(
            "codex_runner", "turn_preflight", 0, repo=repo, workspace=repo, provider="codex",
            idempotency_key=f"{attempt_id}:reserve", correlation_id=attempt_id,
        ))

    occ = WorktreeOccEngine(
        config_dir=cfg, active_cow_paths=runner.active_cow_paths,
        worker_turn=lambda request: runner.run_turn(request, request_id=occ.worker_request_id(request)),
        worker_events=WorkerEvents(preflight, partial(record_codex_turn_event, ledger),
                                   partial(record_worker_audit, ledger)),
        git_fence=guard.check_git_fence, hooks_dir=hooks,
        validate_verify_command=guard.validate_verify_command,
    )
    return RuntimeContainer(
        guard=guard,
        ledger=ledger,
        runner=runner,
        occ=occ,
        config_dir=cfg,
        log_dir=logs,
        review=ReviewEngine(occ=occ, runner=runner, guard=guard, ledger=ledger,
                            prompts_dir=prompts_dir, record_turn_event=record_codex_turn_event),
        relay=AgyRelay(cfg),
        hooks_dir=hooks,
    )
