"""Provide shared pool status and telemetry."""

from pathlib import Path

from bbx_hook_events import classify_bridge_outcome
from bbx_pool_home import get_config_dir
from telemetry_store import append_event


def record(action, rc, elapsed, workspace="", rollout="", metrics=None, err_str="", raw_diag="", *, repo: str = ""):
    is_anomaly, anomaly = classify_bridge_outcome(rc, err_str)
    try:
        return append_event(
            component="codex_bridge", action=action, exit_code=rc, is_anomaly=is_anomaly,
            anomaly_type=anomaly, workspace=workspace, repo=repo, codex_rollout=rollout,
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
