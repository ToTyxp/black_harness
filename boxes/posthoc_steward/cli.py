"""Headless CLI for BBX post-hoc stewardship (enable, status, run-once, apply-notes, triage, schedule)."""

from __future__ import annotations

import argparse
from collections.abc import Callable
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
from .doc_archiver import apply_staged_notes, count_staged_notes, process_repo_sessions
from .patrol import check_codex_runtime_ready, resolve_runtime_bbx_bin, run_patrol
from .snapshot import (
    blob_oid_at_commit,
    first_parent_distance,
    materialize_commit_tree,
    resolve_default_branch_oid,
    resolve_git_toplevel,
)
from .store import CLOSED, DEFAULT_COMMIT_INTERVAL, PatrolStoreError, StewardWorkspace, TRIAGED, VERIFIED_DRAFT
from .triage_digest import (
    list_open_tickets,
    publish_digest_and_notify,
    record_steward_health,
    resolve_ticket,
    triage_ledger_anomalies,
)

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


def _enable_repo(steward: StewardWorkspace, repo_arg: Path, commit_interval: int) -> dict[str, Any]:
    canon_repo = resolve_git_toplevel(repo_arg)
    steward.ensure_repo_outside_state(canon_repo)
    ref, oid = resolve_default_branch_oid(canon_repo)
    with TemporaryDirectory(prefix="bbx-enable-seed-") as tmp_str:
        snap = materialize_commit_tree(canon_repo, oid, Path(tmp_str) / "tree", ref=ref)
        sweep = sweep_snapshot_dead_code(steward, canon_repo, snap.tree_dir, seed_baseline=True)
    entry = steward.register_repo(
        canon_repo,
        commit_interval=commit_interval,
        initial_oid=oid,
        knip_status=sweep["knip_status"],
    )
    return {"ok": True, "repo": entry, "initial_dead_code_seed": sweep}


def _repo_status_view(steward: StewardWorkspace, entry: dict[str, Any]) -> dict[str, Any]:
    repo_path = Path(entry["repo_path"])
    r_hash = entry["repo_hash"]
    baseline, in_repo = steward.load_dead_code_baseline(repo_path) if repo_path.exists() else ({}, False)
    debt = sum(sum(c.values()) for c in baseline.values())
    p_store = steward.patrol_store(repo_path) if repo_path.exists() else None
    issues = p_store.read_issues() if p_store is not None else []
    staged_cnt = count_staged_notes(steward.repo_dir(r_hash) / "archive" / "staged_notes")
    return {
        **entry,
        "baseline_in_repo": in_repo,
        "active_baseline_debt": debt,
        "open_patrol_drafts": sum(1 for i in issues if i.get("status") == VERIFIED_DRAFT),
        "staged_notes_pending": staged_cnt,
    }


def _run_once_repo(
    steward: StewardWorkspace,
    ledger: FactLedgerPort,
    entry: dict[str, Any],
    *,
    force: bool,
    no_llm: bool,
    flush_sessions: bool,
    llm_ready: bool,
    bbx_bin: Path,
) -> dict[str, Any]:
    repo_path = Path(entry["repo_path"])
    r_hash = entry["repo_hash"]
    if not repo_path.is_dir():
        return {"repo_hash": r_hash, "repo_name": entry.get("repo_name", ""), "skipped": "missing_repo_dir"}

    canon_repo = resolve_git_toplevel(repo_path)
    ref, head_oid = resolve_default_branch_oid(canon_repo)
    last_mech = str(entry.get("last_mechanical_oid") or "")
    last_patrol = str(entry.get("last_patrol_oid") or "")
    interval = int(entry.get("commit_interval") or DEFAULT_COMMIT_INTERVAL)

    rel, distance = first_parent_distance(canon_repo, last_patrol, head_oid)
    if rel == "diverged":
        steward.update_repo(r_hash, last_patrol_oid=head_oid)
        last_patrol = head_oid
        distance = 0

    mech_due = force or (head_oid != last_mech)
    patrol_due = (not no_llm and llm_ready) and (force or (rel == "advanced" and distance >= interval))

    dead_res: dict[str, Any] = {"skipped": "watermark_unchanged", "added_findings": [], "retired_count": 0}
    patrol_res: dict[str, Any] = {"skipped": "not_due", "created_issue_ids": []}

    with TemporaryDirectory(prefix="bbx-steward-pass-") as tmp_str:
        snap_dir: Path | None = None
        if mech_due or patrol_due:
            snap_dir = Path(tmp_str) / "clean-tree"
            materialize_commit_tree(canon_repo, head_oid, snap_dir, ref=ref, init_git=bool(patrol_due or (not no_llm and llm_ready)))

        if mech_due and snap_dir is not None:
            prev_knip = str(entry.get("knip_status") or "unscanned")
            dead_res = sweep_snapshot_dead_code(
                steward,
                canon_repo,
                snap_dir,
                seed_baseline=False,
                prev_knip_status=prev_knip,
            )
            next_knip = prev_knip if (prev_knip == "ok" and dead_res["knip_status"] != "ok") else dead_res["knip_status"]
            steward.update_repo(r_hash, last_mechanical_oid=head_oid, knip_status=next_knip)

        if patrol_due and snap_dir is not None:
            p_store = steward.patrol_store(canon_repo)
            patrol_res = run_patrol(
                canon_repo,
                p_store,
                pinned_oid=head_oid,
                snapshot_dir=snap_dir,
                mode="simplification",
                bbx_bin=bbx_bin,
            )
            if patrol_res.get("status") == "COMPLETED":
                steward.update_repo(r_hash, last_patrol_oid=head_oid)

        arch_res = process_repo_sessions(
            steward,
            ledger,
            canon_repo,
            snapshot_dir=snap_dir,
            no_llm=no_llm or not llm_ready,
            flush_sessions=flush_sessions,
            bbx_bin=bbx_bin,
        )

    return {
        "repo_hash": r_hash,
        "repo_name": canon_repo.name,
        "head_oid": head_oid,
        "commits_since_patrol": distance,
        "dead_code": dead_res,
        "patrol": patrol_res,
        "archive": arch_res,
    }


def build_steward_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="BBX V10 decoupled post-hoc stewardship CLI")
    parser.add_argument("--state-dir", type=Path, default=None, help="override ~/.local/state/bbx/steward")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_en = sub.add_parser("enable", help="opt-in a repository 0-day and freeze initial dead-code baseline")
    p_en.add_argument("repo", type=Path)
    p_en.add_argument("--commit-interval", type=int, default=DEFAULT_COMMIT_INTERVAL)

    p_dis = sub.add_parser("disable", help="pause post-hoc checks and archival for a repository")
    p_dis.add_argument("repo", type=Path)

    p_st = sub.add_parser("status", help="show post-hoc steward status, baselines, staged notes, and tickets")
    p_st.add_argument("repo", nargs="?", type=Path)

    p_run = sub.add_parser("run-once", help="execute one idempotent post-hoc batch pass")
    p_run.add_argument("--repo", type=Path, default=None)
    p_run.add_argument("--force", action="store_true", help="run mechanical & patrol pass regardless of commit watermark")
    p_run.add_argument("--no-llm", action="store_true", help="run mechanical dead-code, session dehydration, and triage only")
    p_run.add_argument("--flush-sessions", action="store_true", help="process sessions immediately without 30-min idle wait")

    p_pat = sub.add_parser("patrol-run", help="run an immediate Explorer -> Skeptic patrol on a repository")
    p_pat.add_argument("repo", type=Path)
    p_pat.add_argument("--mode", choices=("simplification", "bug"), default="simplification")
    p_pat.add_argument("--focus", default="")

    p_rec = sub.add_parser("patrol-recover", help="rebuild patrol projections from append-only journals")
    p_rec.add_argument("repo", type=Path)

    p_ist = sub.add_parser("issue-status", help="triage or close a patrol draft issue")
    p_ist.add_argument("repo", type=Path)
    p_ist.add_argument("issue_id")
    p_ist.add_argument("status", choices=(TRIAGED, CLOSED))

    p_sup = sub.add_parser("suppress", help="suppress a patrol rule on the current blob hash of a file")
    p_sup.add_argument("repo", type=Path)
    p_sup.add_argument("--rule", required=True)
    p_sup.add_argument("--path", required=True)
    p_sup.add_argument("--ttl-days", type=int, default=30)

    p_app = sub.add_parser("apply-notes", help="land staged .agents/notes/ drafts and archive moves into target repo")
    p_app.add_argument("repo", type=Path)

    p_res = sub.add_parser("triage-resolve", help="resolve an open runtime anomaly ticket")
    p_res.add_argument("ticket_id")
    p_res.add_argument("--sha", default="manual")
    p_res.add_argument("--note", default="")

    p_ins = sub.add_parser("install-schedule", help="install daily LaunchAgent pointing to immutable release binary")
    p_ins.add_argument("--hour", type=int, default=3)
    p_ins.add_argument("--minute", type=int, default=30)
    p_ins.add_argument("--plist-dir", type=Path, default=None)
    p_ins.add_argument("--entry-bin", type=Path, default=None)
    p_ins.add_argument("--skip-launchctl", action="store_true")

    p_uni = sub.add_parser("uninstall-schedule", help="unload and remove LaunchAgent")
    p_uni.add_argument("--plist-dir", type=Path, default=None)
    p_uni.add_argument("--skip-launchctl", action="store_true")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    ledger: FactLedgerPort,
    smtp_sender: Callable[..., None] | None = None,
) -> int:
    parser = build_steward_parser()
    args = parser.parse_args(argv)
    steward = StewardWorkspace(args.state_dir)

    try:
        cmd = args.subcommand
        if cmd == "enable":
            out = _enable_repo(steward, args.repo, args.commit_interval)
        elif cmd == "disable":
            canon = resolve_git_toplevel(args.repo)
            rec = steward.disable_repo(canon)
            out = {"ok": True, "repo": rec}
        elif cmd == "status":
            if args.repo is not None:
                canon = resolve_git_toplevel(args.repo)
                rec = steward.get_repo(canon)
                repos_view = [_repo_status_view(steward, rec)] if rec else []
            else:
                repos_view = [_repo_status_view(steward, r) for r in steward.list_repos()]
            out = {
                "ok": True,
                "state_dir": str(steward.root),
                "repos": repos_view,
                "open_anomaly_tickets": list_open_tickets(steward),
            }
        elif cmd == "run-once":
            with steward.try_run_lock() as acquired:
                if not acquired:
                    out = {"ok": True, "skipped": "already_running"}
                else:
                    triage_res = triage_ledger_anomalies(steward, ledger)
                    bbx_bin = resolve_runtime_bbx_bin()
                    llm_ready = False
                    if not args.no_llm:
                        llm_ready, reason = check_codex_runtime_ready(bbx_bin)
                        record_steward_health(steward, "ok" if llm_ready else "degraded_no_codex", reason)
                    if args.repo is not None:
                        canon = resolve_git_toplevel(args.repo)
                        rec = steward.get_repo(canon)
                        if rec is None or not rec.get("enabled"):
                            raise PatrolStoreError(f"Repository is not enabled in bbx-steward: {canon}")
                        targets = [rec]
                    else:
                        targets = steward.list_repos(enabled_only=True)
                    summaries: list[dict[str, Any]] = []
                    for entry in targets:
                        try:
                            summaries.append(
                                _run_once_repo(
                                    steward,
                                    ledger,
                                    entry,
                                    force=bool(args.force),
                                    no_llm=bool(args.no_llm),
                                    flush_sessions=bool(args.flush_sessions),
                                    llm_ready=llm_ready,
                                    bbx_bin=bbx_bin,
                                )
                            )
                        except (OSError, ValueError, subprocess.SubprocessError) as repo_exc:
                            summaries.append({
                                "repo_hash": entry.get("repo_hash", "unknown"),
                                "repo_name": entry.get("repo_name", ""),
                                "error": str(repo_exc)[:240],
                            })
                    digest_res = publish_digest_and_notify(steward, summaries, smtp_sender=smtp_sender)
                    out = {
                        "ok": True,
                        "triage": triage_res,
                        "repos": summaries,
                        "digest": digest_res,
                    }
        elif cmd == "patrol-run":
            canon = resolve_git_toplevel(args.repo)
            store = steward.patrol_store(canon)
            res = run_patrol(canon, store, mode=args.mode, focus=args.focus)
            out = {"ok": res.get("status") != "FAILED", "run": res}
        elif cmd == "patrol-recover":
            canon = resolve_git_toplevel(args.repo)
            out = {"ok": True, "state": steward.patrol_store(canon).recover()}
        elif cmd == "issue-status":
            canon = resolve_git_toplevel(args.repo)
            updated = steward.patrol_store(canon).set_issue_status(args.issue_id, args.status)
            out = {"ok": True, "issue": updated}
        elif cmd == "suppress":
            canon = resolve_git_toplevel(args.repo)
            _, oid = resolve_default_branch_oid(canon)
            digest = blob_oid_at_commit(canon, oid, args.path)
            if digest is None:
                raise PatrolStoreError(f"Path {args.path!r} does not exist at {oid[:12]}")
            sup = steward.patrol_store(canon).add_suppression(
                stable_rule_id=args.rule,
                norm_rel_path=args.path,
                target_content_hash=digest,
                ttl_days=args.ttl_days,
            )
            out = {"ok": True, "suppression": sup}
        elif cmd == "apply-notes":
            out = {"ok": True, **apply_staged_notes(steward, args.repo)}
        elif cmd == "triage-resolve":
            resolved = resolve_ticket(steward, args.ticket_id, commit_sha=args.sha, note=args.note)
            out = {"ok": True, "ticket": resolved}
        elif cmd == "install-schedule":
            plist = install_launch_agent(
                hour=args.hour,
                minute=args.minute,
                plist_dir=args.plist_dir,
                entry_bin=args.entry_bin,
                state_dir=args.state_dir,
                skip_launchctl=bool(args.skip_launchctl),
            )
            out = {"ok": True, "plist": str(plist), "label": STEWARD_LAUNCHD_LABEL}
        else:
            removed = uninstall_launch_agent(plist_dir=args.plist_dir, skip_launchctl=bool(args.skip_launchctl))
            out = {"ok": True, "removed": removed, "label": STEWARD_LAUNCHD_LABEL}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    print(json.dumps(out, ensure_ascii=False, allow_nan=False))
    return 0 if out.get("ok", True) else 1
