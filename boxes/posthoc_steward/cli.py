"""Standalone post-hoc steward command line and daily schedule."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

from contracts.ledger_contract import FactLedgerPort

from .dead_code import sweep_snapshot_dead_code
from .events import advance_patrol, discover, process_events, queue_patrol
from .judge import check_codex_runtime_ready, resolve_runtime_bbx_bin
from .notify import publish_digest_and_notify
from .snapshot import first_parent_distance, materialize_commit_tree, resolve_default_branch_oid, resolve_git_toplevel
from .store import DEFAULT_COMMIT_INTERVAL, PatrolStoreError, StewardWorkspace


STEWARD_LAUNCHD_LABEL = "com.bbx.posthoc-steward"
DEFAULT_RELEASE_STEWARD_BIN = "~/.gemini-codex-runs/releases/current/bbx-steward/bin/bbx-steward"


def _build_curated_path() -> str:
    dirs: list[str] = []
    for extra_tool in ("codex", "node", "knip", "vulture"):
        hit = shutil.which(extra_tool)
        if hit:
            parent = str(Path(hit).resolve().parent)
            if parent not in dirs:
                dirs.append(parent)
    for raw in os.environ.get("PATH", os.defpath).split(os.pathsep):
        cleaned = raw.strip()
        if cleaned and cleaned not in dirs:
            dirs.append(cleaned)
    for std_dir in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if std_dir not in dirs and Path(std_dir).is_dir():
            dirs.append(std_dir)
    return os.pathsep.join(dirs)


def install_launch_agent(
    *,
    hour: int = 3,
    minute: int = 30,
    plist_dir: Path | None = None,
    entry_bin: Path | None = None,
    state_dir: Path | None = None,
    skip_launchctl: bool = False,
) -> Path:
    if sys.version_info < (3, 11):
        raise PatrolStoreError(f"Python >= 3.11 required for LaunchAgent (current: {sys.version.split()[0]})")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise PatrolStoreError("hour must be 0..23 and minute must be 0..59")

    target_dir = Path(plist_dir or "~/Library/LaunchAgents").expanduser().resolve()
    target_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    plist_path = target_dir / f"{STEWARD_LAUNCHD_LABEL}.plist"
    steward_bin = Path(entry_bin or DEFAULT_RELEASE_STEWARD_BIN).expanduser()

    env_vars: dict[str, str] = {"PATH": _build_curated_path()}
    if state_dir is not None:
        env_vars["BBX_STEWARD_STATE_DIR"] = str(Path(state_dir).expanduser().resolve())
    for env_key in ("BBX_PROXY_HOST", "BBX_PROXY_PORT", "BBX_LOG_DIR", "CODEX_BLACKBOX_CONFIG_DIR"):
        if os.environ.get(env_key):
            env_vars[env_key] = os.environ[env_key]

    payload = {
        "Label": STEWARD_LAUNCHD_LABEL,
        "ProgramArguments": [sys.executable, "-B", str(steward_bin), "run-once"],
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "EnvironmentVariables": env_vars,
    }
    tmp_plist = target_dir / f".{STEWARD_LAUNCHD_LABEL}.{os.getpid()}.plist.tmp"
    try:
        tmp_plist.write_bytes(plistlib.dumps(payload))
        os.chmod(tmp_plist, 0o600)
        os.replace(tmp_plist, plist_path)
    finally:
        tmp_plist.unlink(missing_ok=True)

    if not skip_launchctl and shutil.which("launchctl"):
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", domain, str(plist_path)], capture_output=True)
        boot = subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], capture_output=True, text=True)
        if boot.returncode != 0:
            raise PatrolStoreError(f"launchctl bootstrap failed: {(boot.stderr or boot.stdout).strip()}")
    return plist_path


def uninstall_launch_agent(*, plist_dir: Path | None = None, skip_launchctl: bool = False) -> bool:
    target_dir = Path(plist_dir or "~/Library/LaunchAgents").expanduser().resolve()
    plist_path = target_dir / f"{STEWARD_LAUNCHD_LABEL}.plist"
    if not skip_launchctl and shutil.which("launchctl") and plist_path.exists():
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path)], capture_output=True)
    existed = plist_path.exists()
    plist_path.unlink(missing_ok=True)
    return existed


def _enable_repo(steward: StewardWorkspace, ledger: FactLedgerPort, repo: Path, interval: int) -> dict[str, Any]:
    if interval < 1:
        raise PatrolStoreError("commit_interval must be a positive integer")
    with steward.repo_lock(repo):
        previous = steward.get_repo(repo)
        tail = ledger.current_tail_cursor()
        ref, oid = resolve_default_branch_oid(repo)
        seed = None
        if previous is None:
            with TemporaryDirectory(prefix="bbx-steward-seed-") as scratch:
                snap = materialize_commit_tree(repo, oid, Path(scratch) / "tree", ref=ref)
                seed = sweep_snapshot_dead_code(steward, repo, snap.tree_dir, seed_baseline=True)
        entry = steward.register_repo(
            repo, tail_cursor=tail, commit_interval=interval, initial_oid=oid,
            knip_status=seed["knip_status"] if seed else "unscanned",
        )
        return {"ok": True, "repo": entry, "initial_dead_code_seed": seed}


def _repo_status_view(steward: StewardWorkspace, entry: dict[str, Any]) -> dict[str, Any]:
    repo = Path(entry["repo_path"])
    baseline, in_repo = steward.load_dead_code_baseline(repo)
    state = steward.load_events(entry["repo_hash"])
    return {
        **entry,
        "baseline_in_repo": in_repo,
        "active_baseline_debt": sum(sum(counts.values()) for counts in baseline.values()),
        "llm_event_counts": dict(Counter(event["state"] for event in state["events"].values())),
    }


def _dead_code(
    steward: StewardWorkspace, repo: Path, entry: dict[str, Any], head_oid: str, force: bool,
) -> dict[str, Any]:
    if not force and head_oid == entry["last_mechanical_oid"]:
        return {"skipped": "watermark_unchanged"}
    previous_knip = entry["knip_status"]
    with TemporaryDirectory(prefix="bbx-steward-mechanical-") as scratch:
        snapshot = materialize_commit_tree(repo, head_oid, Path(scratch) / "tree")
        sweep = sweep_snapshot_dead_code(steward, repo, snapshot.tree_dir, prev_knip_status=previous_knip)
    new_knip = sweep["knip_status"]
    previous = entry.get("dead_regressions", {})
    current: dict[str, int] = {}
    if new_knip not in {"ok", "not_applicable"}:
        current.update({key: count for key, count in previous.items() if not key.startswith("python:")})
    new = []
    for finding in sweep["added_findings"]:
        identity = (finding["file"], finding["rule_id"], finding["symbol"])
        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        key = f"{finding['ecosystem']}:{digest}"
        current[key] = current.get(key, 0) + 1
        if current[key] > previous.get(key, 0):
            new.append(finding)
    steward.update_repo(
        entry["repo_hash"], last_mechanical_oid=head_oid, dead_regressions=current,
        knip_status="ok" if previous_knip == "ok" and new_knip != "ok" else new_knip,
    )
    return {**sweep, "new_regressions": new}


def _run_repo(
    steward: StewardWorkspace, ledger: FactLedgerPort, repo: Path, args: argparse.Namespace,
) -> dict[str, Any]:
    with steward.repo_lock(repo):
        entry = steward.get_repo(repo)
        if not entry or entry["enabled"] is not True:
            return {"repo_name": repo.name, "skipped": "disabled" if entry else "unregistered"}
        if not repo.is_dir() or resolve_git_toplevel(repo) != repo:
            return {"repo_name": repo.name, "skipped": "missing_repo_dir"}

        delivered_ref, head_oid = resolve_default_branch_oid(repo)
        state = steward.load_events(entry["repo_hash"])
        patrol_only = args.subcommand == "patrol-run"
        bbx_bin = resolve_runtime_bbx_bin()
        llm_ready, llm_error = (False, "") if getattr(args, "no_llm", False) else check_codex_runtime_ready(bbx_bin)
        report: dict[str, Any] = {
            "repo_hash": entry["repo_hash"], "repo_name": repo.name, "delivered_ref": delivered_ref, "head_oid": head_oid,
        }
        if llm_error:
            report["llm_unavailable"] = llm_error
        if patrol_only:
            queue_patrol(steward, entry, state, head_oid, args.mode, args.focus)
        else:
            discover(steward, ledger, entry, state)
            relation, distance = first_parent_distance(repo, entry["last_patrol_oid"], head_oid)
            if llm_ready and (args.force or relation == "diverged" or distance >= entry["commit_interval"]):
                queue_patrol(steward, entry, state, head_oid, "simplification", "")
            try:
                report["dead_code"] = _dead_code(steward, repo, entry, head_oid, args.force)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                report["dead_code"] = {"error": str(exc)}

        report.update(process_events(
            steward, repo, entry, state, head_oid=head_oid, bbx_bin=bbx_bin, llm_ready=llm_ready,
            flush_sessions=getattr(args, "flush_sessions", False), patrol_only=patrol_only,
        ))
        advance_patrol(steward, entry, state, head_oid)
        return report


def build_steward_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="BBX decoupled post-hoc stewardship")
    parser.add_argument("--state-dir", type=Path, help="override ~/.local/state/bbx/steward")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    enable = sub.add_parser("enable", help="opt a repository in at the current ledger tail")
    enable.add_argument("repo", type=Path)
    enable.add_argument("--commit-interval", type=int, default=DEFAULT_COMMIT_INTERVAL)

    sub.add_parser("disable", help="pause stewardship for a repository").add_argument("repo", type=Path)
    sub.add_parser("status", help="show repository opt-in and event counts").add_argument("repo", nargs="?", type=Path)

    run = sub.add_parser("run-once", help="process new evidence and reconcile published documents")
    run.add_argument("--repo", type=Path)
    run.add_argument("--force", action="store_true", help="scan dead code and request patrol regardless of watermarks")
    run.add_argument("--no-llm", action="store_true", help="skip new model calls")
    run.add_argument("--flush-sessions", action="store_true", help="skip the session idle wait")

    patrol = sub.add_parser("patrol-run", help="request immediate patrol on the default branch")
    patrol.add_argument("repo", type=Path)
    patrol.add_argument("--mode", choices=("simplification", "bug"), default="simplification")
    patrol.add_argument("--focus", default="")

    install = sub.add_parser("install-schedule", help="install the daily steward LaunchAgent")
    install.add_argument("--hour", type=int, default=3)
    install.add_argument("--minute", type=int, default=30)
    install.add_argument("--plist-dir", type=Path)
    install.add_argument("--entry-bin", type=Path)
    install.add_argument("--skip-launchctl", action="store_true")

    uninstall = sub.add_parser("uninstall-schedule", help="remove the daily steward LaunchAgent")
    uninstall.add_argument("--plist-dir", type=Path)
    uninstall.add_argument("--skip-launchctl", action="store_true")
    return parser


def main(
    argv: list[str] | None = None, *, ledger: FactLedgerPort, smtp_sender: Callable[..., None] | None = None,
) -> int:
    args = build_steward_parser().parse_args(argv)
    steward = StewardWorkspace(args.state_dir)
    try:
        command = args.subcommand
        if command == "enable":
            out = _enable_repo(steward, ledger, resolve_git_toplevel(args.repo), args.commit_interval)
        elif command == "disable":
            repo = resolve_git_toplevel(args.repo)
            with steward.repo_lock(repo):
                out = {"ok": True, "repo": steward.disable_repo(repo)}
        elif command == "status":
            entries = steward.list_repos()
            if args.repo is not None:
                repo = resolve_git_toplevel(args.repo)
                entries = [entry for entry in entries if Path(entry["repo_path"]) == repo]
            out = {"ok": True, "state_dir": str(steward.root),
                   "repos": [_repo_status_view(steward, entry) for entry in entries]}
        elif command in {"run-once", "patrol-run"}:
            targets = (
                [resolve_git_toplevel(args.repo)] if args.repo is not None
                else [Path(entry["repo_path"]) for entry in steward.list_repos(enabled_only=True)]
            )
            reports = []
            for repo in targets:
                try:
                    reports.append(_run_repo(steward, ledger, repo, args))
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    reports.append({"repo_name": repo.name, "error": str(exc)})
            digest = publish_digest_and_notify(steward, reports, smtp_sender=smtp_sender)
            if command == "patrol-run":
                out = {"ok": "error" not in reports[0], "run": reports[0], "digest": digest}
            else:
                out = {"ok": True, "repos": reports, "digest": digest}
        elif command == "install-schedule":
            plist = install_launch_agent(
                hour=args.hour, minute=args.minute, plist_dir=args.plist_dir, entry_bin=args.entry_bin,
                state_dir=args.state_dir, skip_launchctl=args.skip_launchctl,
            )
            out = {"ok": True, "plist": str(plist), "label": STEWARD_LAUNCHD_LABEL}
        else:
            removed = uninstall_launch_agent(plist_dir=args.plist_dir, skip_launchctl=args.skip_launchctl)
            out = {"ok": True, "removed": removed, "label": STEWARD_LAUNCHD_LABEL}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    print(json.dumps(out, ensure_ascii=False, allow_nan=False))
    return 0 if out["ok"] else 1
