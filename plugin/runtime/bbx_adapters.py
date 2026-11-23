#!/usr/bin/env python3
"""BBX V9.0 backend-agnostic worker/reviewer adapter boundary.

Separates orchestration from specific CLI/pool backends (default: codex; ready for ACP).
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
import time
from types import SimpleNamespace

import bbx_codex_pool
import bbx_exec_supervisor
from bbx_pool_bridge import probe_status, record
from bbx_pool_home import get_config_dir, prepare_home, write_json
from bbx_pool_policy import SessionState
from bbx_pool_turn import ACTIONS, role_settings, watchdog_limits
from bbx_schema import UUID_RE
from telemetry_store import compact_line, summarize_probe_stats

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_BACKEND = "codex"

WORKER_RECEIPT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions"],
    "properties": {
        "state": {"type": "string", "enum": ["completed", "blocked", "failed"]},
        "summary": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
    },
}


@dataclass
class TurnRequest:
    backend: str
    tier: str
    cwd: str
    repo: str
    prompt: str
    session_id: Optional[str] = None
    effort: Optional[str] = None
    output_schema: Optional[Dict[str, Any]] = None
    compaction_extensions: int = 0


@dataclass
class TurnResult:
    ok: bool
    exit_code: int
    backend: str
    session_id: Optional[str] = None
    worker_state: Optional[str] = None
    summary: str = ""
    assumptions: List[str] = field(default_factory=list)
    raw_text: str = ""
    phase: str = "turn"
    reason: str = ""
    detail: str = ""
    can_retry_salvage: bool = False
    compaction_exhausted: bool = False
    metrics: Dict[str, Any] = field(default_factory=dict)


_RUNTIME = Path(__file__).resolve().parent
_WORKER_ROLES = frozenset(("sol", "astra"))
_MAX_COMPACTION_EXTENSIONS = 1
_FALLBACK_ENV_LOCK = Lock()
_BOARD_METRICS = {
    "resolved_tier": "unknown", "spawn_ms": "-", "tok_per_sec": "-",
    "compaction_count": "-", "suppressed_output_bytes": "-",
}


class _PreflightError(Exception):
    def __init__(self, reason, detail, exit_code=75):
        super().__init__(detail)
        self.reason = reason
        self.exit_code = exit_code


def _codex_executable(*, resume=False):
    executable = shutil.which(os.environ.get("CODEX_BIN") or "codex")
    if not executable:
        raise _PreflightError("codex_cli_missing", "Codex CLI is unavailable", 127)
    executable = str(Path(executable).resolve())
    args = [executable, "--no-daemon", "-a", "never", "exec"]
    if resume:
        args.append("resume")
    args.extend(("--ignore-user-config", "--skip-git-repo-check", "--disable", "plugins",
                 "--disable", "remote_plugin", "--disable", "system_proxy_fallback", "--help"))
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _PreflightError("codex_cli_incompatible", str(exc), 77) from exc
    if result.returncode:
        raise _PreflightError("codex_cli_incompatible", result.stderr, 77)
    return executable


def _gateway_preflight():
    budget = os.environ.get("CODEX_GATEWAY_BUDGET_MS", "8000")
    script = _RUNTIME.parent / "scripts" / "codex_net_gateway.py"
    try:
        command = [sys.executable, "-B", str(script), "ensure-running",
                   "--budget-ms", budget, "--require-ready-port", "bridge"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=max(1, int(budget) / 1000) + 5)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise _PreflightError("gateway_preflight_failed", str(exc)) from exc

    response = {}
    for output in (result.stdout, result.stderr):
        try:
            parsed = json.loads(output)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            response = parsed
            break
    if result.returncode or response.get("ok") is False or not {"bind_host", "bridge_port"} <= response.keys():
        raise _PreflightError(response.get("error_code") or "gateway_preflight_failed",
                              response.get("error") or result.stderr or result.stdout)
    return response


@contextmanager
def _fallback_home(home):
    # The legacy supervisor reads the effective home from its inherited environment.
    with _FALLBACK_ENV_LOCK:
        previous = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(home)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = previous


def _fallback(executable, home, request):
    with TemporaryDirectory(prefix="bbx-fallback-") as tmp:
        root = Path(tmp)
        args = SimpleNamespace(codex=executable, role=request["role"], cwd=request["cwd"],
                               effort=request["effort"], session=request["session_id"],
                               prompt=root / "prompt", output=root / "output", sid_out=root / "session",
                               schema=None)
        args.prompt.write_text(request["prompt"], encoding="utf-8")
        if request["output_schema"] is not None:
            args.schema = root / "schema.json"
            write_json(args.schema, request["output_schema"])
        with _fallback_home(home):
            status, rollout, metrics = bbx_exec_supervisor.fallback(args, home)
        metrics = dict(metrics)
        return {
            "status": status, "rollout": rollout, "metrics": metrics,
            "anomaly_reason": metrics.pop("anomaly_reason", ""),
            "anomaly_detail": metrics.pop("error_detail", ""),
            "session_id": args.sid_out.read_text().strip() if args.sid_out.is_file() else args.session,
            "final": args.output.read_text(encoding="utf-8") if args.output.is_file() else "",
        }


def _receipt(text):
    try:
        receipt = json.loads(text)
    except ValueError:
        return None
    if (isinstance(receipt, dict) and receipt.keys() == WORKER_RECEIPT_SCHEMA["properties"].keys()
            and receipt["state"] in WORKER_RECEIPT_SCHEMA["properties"]["state"]["enum"]
            and isinstance(receipt["summary"], str) and isinstance(receipt["assumptions"], list)
            and all(isinstance(item, str) for item in receipt["assumptions"])):
        return receipt
    return None


def _codex_response(req, response, *, worker, extensions):
    if not isinstance(response, dict) or type(response.get("status")) is not int:
        response = {"status": 75, "anomaly_reason": "app_server_disconnect"}
    status = response["status"]
    default_reason = {74: "session_busy", 79: "compaction_escalation"}.get(status, "turn_failed" if status else "")
    reason = response.get("anomaly_reason") or default_reason
    detail = response.get("anomaly_detail") or response.get("pool_error_detail") or ""
    session = response.get("session_id") or req.session_id
    raw = response.get("final")
    raw = raw if isinstance(raw, str) else ""
    metrics = response.get("metrics")
    metrics = dict(metrics) if isinstance(metrics, dict) else {}
    exhausted = status == 79 or reason == "compaction_escalation"
    if worker:
        metrics["compaction_extensions"] = extensions
    result = TurnResult(not status and not reason, status, req.backend, session_id=session,
                        raw_text=raw, reason=reason, detail=detail, metrics=metrics,
                        can_retry_salvage=status in (75, 79) or exhausted,
                        compaction_exhausted=exhausted)
    if result.ok and worker:
        receipt = _receipt(raw)
        if receipt is None:
            result.ok, result.exit_code, result.phase = False, 70, "receipt"
            result.reason = "receipt_invalid" if raw else "receipt_missing"
        else:
            result.worker_state = receipt["state"]
            result.summary = receipt["summary"]
            result.assumptions = receipt["assumptions"]
    elif result.ok and not raw.strip():
        result.ok, result.exit_code, result.reason = False, 70, "review_output_missing"
    return result


def _codex_turn(req, *, worker):
    start = time.monotonic()
    role = req.tier
    action = ACTIONS.get(role)
    try:
        if role not in (_WORKER_ROLES if worker else {"reviewer", "plan-audit"}):
            raise ValueError("Unsupported Codex role")
        role_settings(role, req.effort)
        if req.session_id is not None and not UUID_RE.fullmatch(req.session_id):
            raise ValueError("Invalid Codex session ID")
        if not req.cwd or not Path(req.cwd).is_dir() or not req.repo or not Path(req.repo).is_dir():
            raise ValueError("Codex requires existing working and repository directories")
        if worker and Path(req.cwd).resolve() == Path(req.repo).resolve():
            raise ValueError("A Codex worker requires an isolated working directory")
    except (TypeError, ValueError) as exc:
        return TurnResult(False, 64, req.backend, req.session_id, phase="preflight",
                          reason="invalid_codex_request", detail=str(exc))

    try:
        executable = _codex_executable(resume=bool(req.session_id))
        gateway = _gateway_preflight()
        config = Path(get_config_dir())
        source = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        home = prepare_home(config, source, executable, gateway).resolve()
    except _PreflightError as exc:
        result = TurnResult(False, exc.exit_code, req.backend, req.session_id, phase="preflight",
                            reason=exc.reason, detail=str(exc))
    except (OSError, ValueError, KeyError) as exc:
        result = TurnResult(False, 75, req.backend, req.session_id, phase="preflight",
                            reason="codex_home_preflight_failed", detail=str(exc))
    else:
        result, rollout = _dispatch_codex(req, worker, config, executable, home)
        record(action, result.exit_code or int(not result.ok), time.monotonic() - start,
               req.cwd, rollout, result.metrics, raw_diag=compact_line(
                   " | ".join(str(value) for value in (result.reason, result.detail) if value), 4096))
        return result
    record(action, result.exit_code, time.monotonic() - start, req.cwd, raw_diag=result.reason)
    return result


def _dispatch_codex(req, worker, config, executable, home):
    cwd = str(Path(req.cwd).resolve())
    request = {"role": req.tier, "cwd": cwd, "repo": str(Path(req.repo).resolve()),
               "session_id": req.session_id or "", "effort": req.effort, "prompt": req.prompt,
               "output_schema": WORKER_RECEIPT_SCHEMA if worker else None, **watchdog_limits()}
    extensions = max(0, min(req.compaction_extensions, _MAX_COMPACTION_EXTENSIONS))
    if req.session_id:
        try:
            state = SessionState(config, req.session_id, cwd).data
            family = "worker" if worker else "reader"
            if state.get("family", family) != family:
                raise ValueError("Codex session belongs to a different role")
        except (OSError, ValueError) as exc:
            return TurnResult(False, 64, req.backend, req.session_id, phase="preflight",
                              reason="invalid_codex_session", detail=str(exc)), ""
        if req.tier == "sol":
            extensions = min(_MAX_COMPACTION_EXTENSIONS, max(extensions, state.get("allowed_compactions", 1) - 1))
            if state.get("compaction_escalated") and extensions == _MAX_COMPACTION_EXTENSIONS:
                return _codex_response(req, {"status": 79}, worker=worker, extensions=extensions), ""

    try:
        response = bbx_codex_pool.run_request(config, executable, home, request)
        if isinstance(response, dict) and response.get("fallback") is True:
            response = _fallback(executable, home, request)
        elif req.tier == "sol" and req.session_id:
            state = SessionState(config, req.session_id, cwd).data
            extensions = min(_MAX_COMPACTION_EXTENSIONS, max(extensions, state.get("allowed_compactions", 1) - 1))
    except Exception as exc:
        response = {"status": 75, "anomaly_reason": "app_server_disconnect", "anomaly_detail": str(exc)}
    rollout = response.get("rollout", "") if isinstance(response, dict) else ""
    return _codex_response(req, response, worker=worker, extensions=extensions), rollout


def run_turn(req: TurnRequest) -> TurnResult:
    """Dispatch one coding worker turn to the requested backend."""
    if req.backend == DEFAULT_BACKEND:
        return _codex_turn(req, worker=True)
    return TurnResult(False, 64, req.backend, req.session_id, phase="preflight", reason="backend_unsupported")


def run_review(
    *,
    backend: str,
    repo_dir: str,
    prompt_text: str,
    role: str = "reviewer",
    effort: Optional[str] = None,
    session_id: Optional[str] = None,
) -> TurnResult:
    """Dispatch one read-only reviewer or plan-audit turn to the requested backend."""
    if backend == DEFAULT_BACKEND:
        if role == "plan-audit":
            prompt_text = "# Target Plan Document for Review\n\n" + prompt_text
        request = TurnRequest(backend, role, repo_dir, repo_dir, prompt_text, session_id, effort)
        return _codex_turn(request, worker=False)
    return TurnResult(False, 64, backend, session_id, phase="preflight", reason="backend_unsupported")


def probe_backend(backend: str = DEFAULT_BACKEND, *, include_stats: bool = False) -> Dict[str, Any]:
    """Check CLI, gateway, and warm pool readiness for the backend."""
    if backend != DEFAULT_BACKEND:
        return {"ok": False, "backend": backend, "phase": "preflight", "reason": "backend_unsupported"}
    start = time.monotonic()
    health = {"cli": False, "gateway": False}
    try:
        _codex_executable()
        health["cli"] = True
        _gateway_preflight()
        health["gateway"] = True
        pool = probe_status()
    except _PreflightError as exc:
        record("pool_probe", exc.exit_code, time.monotonic() - start, raw_diag=exc.reason)
        return {"ok": False, "backend": backend, "phase": "preflight", "reason": exc.reason,
                "detail": str(exc), "health": health}
    record("pool_probe", 0, time.monotonic() - start)
    stats = summarize_probe_stats() if include_stats else {}
    return {**stats, "ok": True, "backend": backend, "health": health, "pool": pool}


def format_board(
    *,
    goal: str,
    intent: str,
    git_stat: str,
    metrics: Dict[str, Any],
    assumptions: List[str],
    summary: str = "",
) -> str:
    """Render the compact 3-line tracking board directly from this round's own metrics."""
    probe = " ".join(f"{key}={compact_line(str(metrics.get(key, default)))}"
                     for key, default in _BOARD_METRICS.items())
    reefs = [line for item in assumptions if (line := compact_line(item))]
    if line := compact_line(summary):
        reefs.append(line)
    return "\n".join((
        f"🎯 发信冻结: [{compact_line(goal) or '无'}] {compact_line(intent)}".rstrip(),
        f"📦 Git 真值: {compact_line(git_stat)} | {probe}",
        f"⚠️ 中文暗礁: {'；'.join(reefs) or '无'}",
    ))
