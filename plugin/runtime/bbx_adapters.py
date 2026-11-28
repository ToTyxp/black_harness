#!/usr/bin/env python3
"""BBX V9.0 backend-agnostic worker/reviewer adapter boundary.

Separates orchestration from specific CLI/pool backends (default: codex; ready for ACP).
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
import json
import os
import re
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import RLock
import time
from types import SimpleNamespace

import bbx_codex_pool
import bbx_exec_supervisor
from bbx_git import patrol_oid_sandbox, review_cow_sandbox
from bbx_pool_bridge import probe_status, record
from bbx_pool_home import (
    clean_loopback_proxy_env, get_config_dir, loopback_proxy_host, prepare_home, proxy_env_digest, read_json, write_json,
)
from bbx_pool_policy import MAX_SOL_EXTENSIONS, SessionState
from bbx_pool_turn import ACTIONS, role_settings, watchdog_limits
from bbx_schema import SchemaError, UUID_RE, workspace_root
from guards.defaults import DEFAULT_BBX_PROXY_HOST, DEFAULT_BBX_PROXY_PORT, DEFAULT_PROXY_TCP_TIMEOUT_MS
from guards.policy import PATROL_STRIP_ENV_VARS
from telemetry_store import compact_line, summarize_probe_stats

from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_BACKEND = "codex"
RAW_DIAG_LIMIT = 4096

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
    model: Optional[str] = None
    readonly: Optional[bool] = None
    checkout_oid: Optional[str] = None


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
    preflight_event_id: Optional[str] = None


_WORKER_ROLES = frozenset(("sol", "astra"))
_CODEX_ENV_LOCK = RLock()
_CODEX_SHIM_SOURCES: Dict[str, str] = {}
_BOARD_METRICS = {
    "resolved_tier": "unknown", "spawn_ms": "-", "tok_per_sec": "-",
    "compaction_count": "-", "suppressed_output_bytes": "-",
}


class _PreflightError(Exception):
    def __init__(self, reason, detail, exit_code=75):
        super().__init__(detail)
        self.reason = reason
        self.exit_code = exit_code


def _find_codex():
    if "CODEX_BIN" in os.environ:
        configured = os.environ["CODEX_BIN"]
        return shutil.which(str(Path(configured).expanduser().absolute())) if configured else None
    if executable := shutil.which("codex"):
        return executable

    home = Path.home()
    standard = ("/opt/homebrew/bin", "/usr/local/bin", home / ".volta/bin", home / ".bun/bin",
                home / ".local/bin", home / "Library/pnpm")
    if executable := shutil.which("codex", path=os.pathsep.join(map(str, standard))):
        return executable

    def version_key(candidate, root):
        version = candidate.relative_to(root).parts[0]
        return tuple(int(part) if index % 2 else part for index, part in enumerate(re.split(r"(\d+)", version)))

    nvm = Path(os.environ.get("NVM_DIR") or home / ".nvm").expanduser()
    for root, pattern in (
        (nvm / "versions/node", "*/bin/codex"),
        (home / "Library/Application Support/fnm/node-versions", "*/installation/bin/codex"),
        (home / ".local/share/fnm/node-versions", "*/installation/bin/codex"),
    ):
        candidates = sorted(root.glob(pattern), key=lambda candidate: version_key(candidate, root), reverse=True)
        for candidate in candidates:
            if executable := shutil.which(str(candidate.absolute())):
                return executable
    return None


def _codex_path(*executables):
    search = os.get_exec_path()
    prefix = []
    for item in executables:
        if not item:
            continue
        directory = str(Path(item).parent)
        if directory not in search and directory not in prefix:
            prefix.append(directory)
    return os.pathsep.join((*prefix, *search)) if prefix else None


@contextmanager
def _codex_environment(**updates):
    updates = {name: value for name, value in updates.items() if value is not None}
    if not updates:
        yield
        return
    with _CODEX_ENV_LOCK:
        previous = {name: os.environ.get(name) for name in updates}
        os.environ.update(updates)
        try:
            yield
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def _codex_executable(*, resume=False, role=None):
    executable = _find_codex()
    if not executable:
        raise _PreflightError("codex_cli_missing", "Codex CLI is unavailable", 127)
    # Resolve symlinks so Codex Seatbelt helpers exec the canonical binary path while
    # keeping any npm shim bin directory on PATH for env-based shebangs.
    raw = str(Path(executable).absolute())
    resolved = os.path.realpath(raw)
    args = [resolved, "--no-daemon", "-a", "never", "exec"]
    if resume:
        args.append("resume")
    args.extend(("--ignore-user-config", "--skip-git-repo-check", "--disable", "plugins",
                 "--disable", "remote_plugin", "--disable", "system_proxy_fallback", "--help"))
    try:
        search = _codex_path(resolved, raw)
        env = dict(os.environ, PATH=search) if search is not None else None
        if role == "patrol":
            env = os.environ.copy() if env is None else env
            for key in PATROL_STRIP_ENV_VARS:
                env.pop(key, None)
        result = subprocess.run(args, capture_output=True, text=True, timeout=15, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _PreflightError("codex_cli_incompatible", str(exc), 77) from exc
    if result.returncode:
        raise _PreflightError("codex_cli_incompatible", result.stderr, 77)
    if Path(raw).parent != Path(resolved).parent:
        _CODEX_SHIM_SOURCES[resolved] = raw
    else:
        _CODEX_SHIM_SOURCES.pop(resolved, None)
    return resolved


def _proxy_preflight():
    try:
        host = loopback_proxy_host(os.environ.get("BBX_PROXY_HOST", DEFAULT_BBX_PROXY_HOST))
        port = int(os.environ.get("BBX_PROXY_PORT", str(DEFAULT_BBX_PROXY_PORT)))
        if not 1 <= port <= 65535:
            raise ValueError("BBX_PROXY_PORT must be between 1 and 65535")
        timeout_ms = int(os.environ.get("BBX_PROXY_TCP_TIMEOUT_MS", str(DEFAULT_PROXY_TCP_TIMEOUT_MS)))
        if timeout_ms <= 0:
            raise ValueError("BBX_PROXY_TCP_TIMEOUT_MS must be positive")
        with socket.create_connection((host, port), timeout=max(0.05, timeout_ms / 1000.0)):
            pass
    except (ValueError, OverflowError) as exc:
        raise _PreflightError("invalid_proxy_config", str(exc), 75) from exc
    except OSError as exc:
        raise _PreflightError("proxy_port_unreachable", f"Proxy at {host} port {port} is unreachable: {exc}", 75) from exc
    return {"bind_host": host, "proxy_port": port}


def check_proxy_health_silent() -> Dict[str, Any]:
    """Check the local proxy without starting the pool or writing telemetry."""
    try:
        return {"ok": True, **_proxy_preflight()}
    except _PreflightError as exc:
        return {"ok": False, "reason": exc.reason, "detail": str(exc)}


def _fallback(executable, home, request):
    with TemporaryDirectory(prefix="bbx-fallback-") as tmp:
        root = Path(tmp)
        args = SimpleNamespace(codex=executable, role=request["role"], cwd=request["cwd"],
                               repo=request.get("repo"),
                               effort=request["effort"], session=request["session_id"],
                               prompt=root / "prompt", output=root / "output", sid_out=root / "session",
                               schema=None, model=request.get("model"), readonly=request.get("readonly"),
                               proxy_env=request.get("proxy_env"))
        args.prompt.write_text(request["prompt"], encoding="utf-8")
        if request["output_schema"] is not None:
            args.schema = root / "schema.json"
            write_json(args.schema, request["output_schema"])
        status, rollout, metrics = bbx_exec_supervisor.fallback(args, home)
        metrics = dict(metrics)
        reason = metrics.pop("anomaly_reason", "")
        detail = metrics.pop("error_detail", "")
        session = args.sid_out.read_text().strip() if args.sid_out.is_file() else None
        if session is not None and (not UUID_RE.fullmatch(session)
                                    or (args.session and session.lower() != args.session.lower())):
            status, reason, detail = 75, "session_id_mismatch", "Exec returned an unexpected session UUID"
        elif status == 0 and args.session and session is None:
            status, reason = 75, "session_id_unconfirmed"
        final = ""
        if reason in ("session_id_mismatch", "session_id_unconfirmed"):
            session, rollout = None, ""
        elif args.output.is_file():
            final = args.output.read_text(encoding="utf-8")
        return {
            "status": status, "rollout": rollout, "metrics": metrics,
            "anomaly_reason": reason, "anomaly_detail": detail,
            "session_id": session or args.session, "final": final,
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


def _turn_diagnostic(result, pool_failure):
    values = (result.reason, result.detail)
    if pool_failure and not result.ok:
        values += tuple(pool_failure.get(key) for key in ("anomaly_reason", "anomaly_detail", "pool_error_detail"))
    parts = dict.fromkeys(line for value in values if value if (line := compact_line(str(value), RAW_DIAG_LIMIT)))
    diagnostic = " | ".join(parts)
    if len(diagnostic) <= RAW_DIAG_LIMIT:
        return diagnostic
    if pool_failure:
        # Give both failures room even when one backend returns a long message.
        limit = (RAW_DIAG_LIMIT - 3 * (len(parts) - 1)) // len(parts)
        return " | ".join(dict.fromkeys(part[:limit].rstrip() for part in parts))
    return diagnostic[:RAW_DIAG_LIMIT].rstrip()


def _codex_turn(req, *, worker):
    start = time.monotonic()
    role = req.tier
    action = ACTIONS.get(role)
    try:
        if role not in (_WORKER_ROLES if worker else {"reviewer", "plan-audit", "patrol"}):
            raise ValueError("Unsupported Codex role")
        model, _, service_tier, readonly = role_settings(role, req.effort, req.model, req.readonly)
        if req.session_id is not None and not UUID_RE.fullmatch(req.session_id):
            raise ValueError("Invalid Codex session ID")
        if not req.cwd or not Path(req.cwd).is_dir() or not req.repo or not Path(req.repo).is_dir():
            raise ValueError("Codex requires existing working and repository directories")
        if worker and req.checkout_oid is not None:
            raise ValueError("A pinned checkout is only supported for reviews")
        if worker and Path(req.cwd).resolve() == Path(req.repo).resolve():
            raise ValueError("A Codex worker requires an isolated working directory")
    except (TypeError, ValueError) as exc:
        return TurnResult(False, 64, req.backend, req.session_id, phase="preflight",
                          reason="invalid_codex_request", detail=str(exc))

    repo = workspace_root(req.repo)
    try:
        executable = _codex_executable(resume=bool(req.session_id), role=role)
        proxy = _proxy_preflight()
        config = Path(get_config_dir())
        if role == "reviewer" and req.readonly is None and req.session_id:
            state = read_json(config / "pool-sessions" / f"{req.session_id.lower()}.json", {})
            if (isinstance(state, dict) and state.get("family") == "reader"
                    and state.get("cwd") == str(Path(req.cwd).resolve())):
                readonly = True
                req = replace(req, readonly=True)
        source = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        search = _codex_path(executable, _CODEX_SHIM_SOURCES.get(executable))
        if isinstance(proxy, dict) and "bind_host" in proxy and ("proxy_port" in proxy or "bridge_port" in proxy):
            proxy_env = clean_loopback_proxy_env(
                str(proxy["bind_host"]), int(proxy.get("proxy_port", proxy.get("bridge_port"))),
            )
            expected_proxy_digest = proxy_env_digest(proxy_env)
        else:
            proxy_env = expected_proxy_digest = None
        with _codex_environment(PATH=search):
            home = prepare_home(config, source, executable, proxy).resolve()
    except _PreflightError as exc:
        result = TurnResult(False, exc.exit_code, req.backend, req.session_id, phase="preflight",
                            reason=exc.reason, detail=str(exc))
    except (OSError, ValueError, KeyError) as exc:
        result = TurnResult(False, 75, req.backend, req.session_id, phase="preflight",
                            reason="codex_home_preflight_failed", detail=str(exc))
    else:
        pinned = role == "patrol" or req.checkout_oid is not None
        isolated_review = pinned or (role == "reviewer" and not readonly)
        sandbox = nullcontext(req.cwd)
        if pinned:
            sandbox = patrol_oid_sandbox(req.cwd, req.checkout_oid, config_dir=config, session_id=req.session_id)
        elif isolated_review:
            sandbox = review_cow_sandbox(req.cwd, config_dir=config, session_id=req.session_id)
        try:
            with sandbox as cwd:
                dispatch = req
                if isolated_review:
                    dispatch = replace(req, cwd=str(cwd), repo=req.repo if pinned else repo)
                with _codex_environment(PATH=search):
                    result, rollout, pool_failure = _dispatch_codex(
                        dispatch, worker, config, executable, home, model, service_tier,
                        proxy_env=proxy_env, expected_proxy_digest=expected_proxy_digest,
                    )
        except (OSError, ValueError, subprocess.SubprocessError, SchemaError) as exc:
            if not isolated_review:
                raise
            result = TurnResult(False, 75, req.backend, req.session_id, phase="preflight",
                                reason="patrol_sandbox_failed" if pinned else "review_sandbox_failed", detail=str(exc))
        else:
            event_id = record(action, result.exit_code or int(not result.ok), time.monotonic() - start,
                              req.cwd, rollout, result.metrics, err_str=result.reason,
                              raw_diag=_turn_diagnostic(result, pool_failure),
                              repo=repo)
            if result.phase == "preflight":
                result.preflight_event_id = event_id
            return result
    result.preflight_event_id = record(action, result.exit_code, time.monotonic() - start,
                                       req.cwd, err_str=result.reason, raw_diag=result.reason, repo=repo)
    return result


def _dispatch_codex(
    req, worker, config, executable, home, model, service_tier, *, proxy_env=None, expected_proxy_digest=None,
):
    cwd = str(Path(req.cwd).resolve())
    schema = req.output_schema
    if schema is None and worker:
        schema = WORKER_RECEIPT_SCHEMA
    request = {"role": req.tier, "cwd": cwd, "repo": str(Path(req.repo).resolve()),
               "session_id": req.session_id or "", "effort": req.effort, "prompt": req.prompt,
               "output_schema": schema, "model": model, "service_tier": service_tier,
               "readonly": req.readonly, **watchdog_limits()}
    if proxy_env is not None:
        request["proxy_env"] = proxy_env
    if expected_proxy_digest is not None:
        request["proxy_digest"] = expected_proxy_digest
    extensions = max(0, min(req.compaction_extensions, MAX_SOL_EXTENSIONS))
    state = None
    if req.session_id:
        try:
            state = SessionState(config, req.session_id, cwd)
            status, extensions = state.resume_status(req.tier, extensions, readonly=req.readonly)
        except (OSError, ValueError) as exc:
            return TurnResult(False, 64, req.backend, req.session_id, phase="preflight",
                              reason="invalid_codex_session", detail=str(exc)), "", None
        if status:
            return _codex_response(req, {"status": status}, worker=worker, extensions=extensions), "", None

    pool_failure = None
    try:
        response = bbx_codex_pool.run_request(config, executable, home, request)
        if isinstance(response, dict) and response.get("fallback") is True:
            pool_failure = response
            response = _fallback(executable, home, {**request, "model": req.model})
        if state is not None:
            _, extensions = state.resume_status(req.tier, extensions, readonly=req.readonly)
    except Exception as exc:
        response = {"status": 75, "anomaly_reason": "app_server_disconnect", "anomaly_detail": str(exc)}
    rollout = response.get("rollout", "") if isinstance(response, dict) else ""
    return _codex_response(req, response, worker=worker, extensions=extensions), rollout, pool_failure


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
    model: Optional[str] = None,
    readonly: Optional[bool] = None,
    output_schema: Optional[Dict[str, Any]] = None,
    checkout_oid: Optional[str] = None,
) -> TurnResult:
    """Dispatch one review turn. Patrol pins HEAD when no checkout OID is provided."""
    if backend == DEFAULT_BACKEND:
        if role == "plan-audit":
            prompt_text = "# Target Plan Document for Review\n\n" + prompt_text
        request = TurnRequest(
            backend, role, repo_dir, repo_dir, prompt_text, session_id, effort,
            model=model, readonly=readonly, output_schema=output_schema, checkout_oid=checkout_oid,
        )
        return _codex_turn(request, worker=False)
    return TurnResult(False, 64, backend, session_id, phase="preflight", reason="backend_unsupported")


def probe_backend(backend: str = DEFAULT_BACKEND, *, include_stats: bool = False) -> Dict[str, Any]:
    """Check CLI, local proxy, and warm pool readiness for the backend."""
    if backend != DEFAULT_BACKEND:
        return {"ok": False, "backend": backend, "phase": "preflight", "reason": "backend_unsupported"}
    start = time.monotonic()
    health = {"cli": False, "proxy": False}
    try:
        _codex_executable()
        health["cli"] = True
        _proxy_preflight()
        health["proxy"] = True
        pool = probe_status()
    except _PreflightError as exc:
        event_id = record("pool_probe", exc.exit_code, time.monotonic() - start, err_str=exc.reason, raw_diag=exc.reason)
        result = {"ok": False, "backend": backend, "phase": "preflight", "reason": exc.reason,
                  "detail": str(exc), "health": health}
        if event_id:
            result["preflight_event_id"] = event_id
        return result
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
