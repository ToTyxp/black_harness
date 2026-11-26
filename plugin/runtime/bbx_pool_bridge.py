"""Provide shared pool status, telemetry, and receipt helpers."""

from pathlib import Path
import subprocess

from bbx_hook_events import classify_bridge_outcome
from bbx_pool_home import get_config_dir
from bbx_schema import HEX40_RE
from telemetry_store import append_event, compact_line

EMPTY_GIT_STAT = "0 files changed"


def record(action, rc, elapsed, workspace="", rollout="", metrics=None, err_str="", raw_diag=""):
    is_anomaly, anomaly = classify_bridge_outcome(rc, err_str)
    try:
        return append_event(
            component="codex_bridge", action=action, exit_code=rc, is_anomaly=is_anomaly,
            anomaly_type=anomaly, workspace=workspace, codex_rollout=rollout,
            duration_ms=round(elapsed * 1000), metrics=metrics, raw_diag=raw_diag,
        )
    except OSError:
        return None


def probe_status():
    from bbx_codex_pool import control

    status = control(Path(get_config_dir()), "status")
    active = status.get("active_turns")
    pid = status.get("pid")
    return {
        "running": status.get("running") is True,
        "stopping": status.get("stopping") is True,
        "active_turns": active if type(active) is int and active >= 0 else 0,
        "pid": pid if type(pid) is int and pid > 0 else None,
    }


def receipt_git_stat(repo, workspace, expected, head):
    if expected == head or not all(isinstance(sha, str) and HEX40_RE.fullmatch(sha) for sha in (expected, head)):
        return EMPTY_GIT_STAT
    rev_range = f"{expected}..{head}"
    targets = [["-C", repo]] if repo else []
    if workspace:
        step_repo = Path(workspace).resolve() / ".task-tmp" / "step-repo.git"
        if step_repo.is_dir():
            targets.append(["-C", workspace, f"--git-dir={step_repo}"])
    for target in targets:
        command = ["git", *target, "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv",
                   "--no-color", "--no-relative", "--stat=120,80,5", rev_range, "--"]
        try:
            lines = subprocess.check_output(command, text=True, errors="replace", stderr=subprocess.DEVNULL).splitlines()
        except (OSError, subprocess.CalledProcessError):
            continue
        if not lines:
            return EMPTY_GIT_STAT
        *rows, short = lines
        files = [line.rsplit(" | ", 1)[0].strip() for line in rows if " | " in line]
        if any(line.strip() == "..." for line in rows):
            files.append("…")
        short = short.strip()
        return compact_line(f"{short} ({', '.join(files)})" if files else short) or EMPTY_GIT_STAT
    return EMPTY_GIT_STAT
