"""Standalone post-hoc steward command line and daily schedule."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

from contracts.atlas_contract import ATLAS_BUILDS_SUBDIR, ATLAS_CURRENT_MANIFEST, AtlasBuildResult, AtlasPort
from contracts.ledger_contract import FactLedgerPort

from .dead_code import sweep_snapshot_dead_code
from .events import advance_patrol, discover, process_events, queue_patrol
from .judge import check_codex_runtime_ready, resolve_runtime_bbx_bin
from .notify import publish_digest_and_notify
from .snapshot import first_parent_distance, materialize_commit_tree, resolve_default_branch_oid, resolve_git_toplevel
from .store import (
    ATLAS_DEFAULTS, DEFAULT_COMMIT_INTERVAL, PatrolStoreError, StewardWorkspace, open_readonly_dir, open_regular_file,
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
    for env_key in ("BBX_PROXY_HOST", "BBX_PROXY_PORT", "BBX_LOG_DIR", "CODEX_BLACKBOX_CONFIG_DIR", "BBX_ATLAS_MODEL"):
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


def _enable_repo(
    steward: StewardWorkspace, ledger: FactLedgerPort, repo: Path, interval: int, atlas: AtlasPort | None,
) -> dict[str, Any]:
    if interval < 1:
        raise PatrolStoreError("commit_interval must be a positive integer")
    with steward.repo_lock(repo), ExitStack() as scratch:
        previous = steward.get_repo(repo)
        tail = ledger.current_tail_cursor()
        ref, oid = resolve_default_branch_oid(repo)
        seed = tree_dir = None
        if previous is None:
            root = Path(scratch.enter_context(TemporaryDirectory(prefix="bbx-steward-seed-")))
            tree_dir = materialize_commit_tree(repo, oid, root / "tree", ref=ref).tree_dir
            seed = sweep_snapshot_dead_code(steward, repo, tree_dir, seed_baseline=True)
        entry = steward.register_repo(
            repo, tail_cursor=tail, commit_interval=interval, initial_oid=oid,
            knip_status=seed["knip_status"] if seed else "unscanned",
        )
        report = {"ok": True, "repo": entry, "initial_dead_code_seed": seed}
        if atlas is not None and tree_dir is not None:
            report["initial_atlas"] = _atlas(steward, atlas, repo, entry, oid, lambda: tree_dir)
            report["repo"] = steward.get_repo(repo)
        return report


def _repo_status_view(steward: StewardWorkspace, entry: dict[str, Any]) -> dict[str, Any]:
    repo = Path(entry["repo_path"])
    baseline, in_repo = steward.load_dead_code_baseline(repo)
    repo_hash = entry["repo_hash"]
    state = steward.load_events(repo_hash)
    return {
        **ATLAS_DEFAULTS,
        **entry,
        "atlas_audit_path": _atlas_audit_path(steward.atlas_dir(repo_hash), entry.get("atlas_version_id", "")),
        "baseline_in_repo": in_repo,
        "active_baseline_debt": sum(sum(counts.values()) for counts in baseline.values()),
        "llm_event_counts": dict(Counter(event["state"] for event in state["events"].values())),
    }


def _dead_code(
    steward: StewardWorkspace, repo: Path, entry: dict[str, Any], head_oid: str, force: bool,
    get_head_tree: Callable[[], Path],
) -> dict[str, Any]:
    if not force and head_oid == entry["last_mechanical_oid"]:
        return {"skipped": "watermark_unchanged"}
    previous_knip = entry["knip_status"]
    sweep = sweep_snapshot_dead_code(steward, repo, get_head_tree(), prev_knip_status=previous_knip)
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


def _read_current_atlas_manifest(atlas_fd: int, version_id: str) -> dict[str, Any] | None:
    with open_regular_file(ATLAS_CURRENT_MANIFEST, dir_fd=atlas_fd) as fd:
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
            manifest = json.load(stream)
    return manifest if isinstance(manifest, dict) and manifest.get("version_id") == version_id else None


def _open_atlas_dir(stack: ExitStack, atlas_dir: Path) -> int:
    root_fd = stack.enter_context(open_readonly_dir(atlas_dir.parent.parent))
    repo_fd = stack.enter_context(open_readonly_dir(atlas_dir.parent.name, dir_fd=root_fd))
    return stack.enter_context(open_readonly_dir(atlas_dir.name, dir_fd=repo_fd))


def _current_atlas_manifest_intact(atlas_dir: Path, version_id: str) -> bool:
    if not version_id:
        return False
    try:
        with ExitStack() as stack:
            return _read_current_atlas_manifest(_open_atlas_dir(stack, atlas_dir), version_id) is not None
    except (OSError, ValueError, RecursionError):
        return False


def _atlas_audit_path(atlas_dir: Path, version_id: str) -> str | None:
    if not isinstance(version_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", version_id):
        return None
    try:
        with ExitStack() as stack:
            atlas_fd = _open_atlas_dir(stack, atlas_dir)
            manifest = _read_current_atlas_manifest(atlas_fd, version_id)
            if manifest is None:
                return None
            audit = manifest.get("audit_rel", manifest.get("audit_path"))
            if not isinstance(audit, str) or manifest.get("audit_path", audit) != audit or "\\" in audit:
                return None
            parts = audit.split("/")
            if (parts[:2] != [ATLAS_BUILDS_SUBDIR, version_id] or len(parts) < 3
                    or any(part in {"", ".", ".."} for part in parts)):
                return None
            directory = atlas_fd
            for part in parts[:-1]:
                directory = stack.enter_context(open_readonly_dir(part, dir_fd=directory))
            with open_regular_file(parts[-1], dir_fd=directory):
                return str(atlas_dir.joinpath(*parts))
    except (OSError, ValueError, RecursionError):
        return None


def _atlas(
    steward: StewardWorkspace, atlas: AtlasPort, repo: Path, entry: dict[str, Any], head_oid: str,
    get_head_tree: Callable[[], Path], *, force: bool = False, llm_bin: Path | None = None, model: str | None = None,
) -> dict[str, Any]:
    repo_hash = entry["repo_hash"]
    atlas_dir = steward.atlas_dir(repo_hash)
    manifest_intact = _current_atlas_manifest_intact(atlas_dir, entry.get("atlas_version_id", ""))
    last_fingerprint = entry.get("last_atlas_fingerprint", "")
    struct_check_due = force or head_oid != entry.get("last_atlas_checked_oid", "") or not manifest_intact
    pending_llm_review = llm_bin is not None and (
        entry.get("last_atlas_llm_fingerprint", "") != last_fingerprint or entry.get("atlas_mode") != "llm_enriched"
    )
    if not (struct_check_due or pending_llm_review):
        return {"skipped": "watermark_unchanged"}

    report: dict[str, Any] = {}
    try:
        tree_dir = get_head_tree()
        snapshot = atlas.extract_structural_snapshot(tree_dir, repo_root=repo, head_oid=head_oid)
        fingerprint_changed = snapshot.fingerprint != last_fingerprint
        if not (force or fingerprint_changed or pending_llm_review) and manifest_intact:
            if atlas.mark_checked_oid(atlas_dir, checked_oid=head_oid):
                steward.update_repo(repo_hash, last_atlas_checked_oid=head_oid)
                return {"skipped": "structural_fingerprint_unchanged"}

        enriched: AtlasBuildResult | None = None
        if llm_bin is not None and (pending_llm_review or fingerprint_changed or force):
            try:
                enriched = atlas.enrich_atlas_with_llm(
                    snapshot, atlas_dir, bbx_bin=llm_bin, repo_root=repo, snapshot_dir=tree_dir,
                    model=model or os.environ.get("BBX_ATLAS_MODEL") or None,
                )
            except Exception as exc:
                report["llm_error"] = str(exc) or type(exc).__name__
            else:
                if enriched.status != "ok":
                    report["llm_error"] = enriched.error or enriched.status
                    enriched = None

        result = enriched if enriched is not None else atlas.build_deterministic_atlas(
            snapshot, atlas_dir, repo_root=repo, checked_oid=head_oid,
        )
        if result.status != "ok":
            return {**report, "error": result.error or result.status}

        updates = {
            "last_atlas_checked_oid": head_oid,
            "last_atlas_oid": result.head_oid,
            "last_atlas_fingerprint": snapshot.fingerprint,
            "atlas_mode": result.mode,
            "atlas_version_id": result.version_id,
        }
        if enriched is not None and result.mode == "llm_enriched":
            updates["last_atlas_llm_fingerprint"] = result.llm_fingerprint
        steward.update_repo(repo_hash, **updates)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {**report, "error": str(exc) or type(exc).__name__}

    return {**report, "status": result.status, "mode": result.mode, "version_id": result.version_id,
            "head_oid": result.head_oid, "warnings": result.warnings}


def _run_atlas_command(
    steward: StewardWorkspace, atlas: AtlasPort | None, repo: Path, args: argparse.Namespace,
) -> dict[str, Any]:
    with steward.repo_lock(repo), ExitStack() as scratch:
        entry = steward.get_repo(repo)
        if entry is None:
            raise PatrolStoreError(f"Repository is not registered with the steward: {repo}")
        if entry.get("enabled") is not True:
            raise PatrolStoreError(f"Repository is disabled in the steward: {repo}")
        if atlas is None:
            raise PatrolStoreError("Architecture atlas support is unavailable")

        ref, head_oid = resolve_default_branch_oid(repo)
        bbx_bin = resolve_runtime_bbx_bin()
        llm_ready, llm_error = (False, "") if args.no_llm else check_codex_runtime_ready(bbx_bin)

        def get_head_tree() -> Path:
            root = Path(scratch.enter_context(TemporaryDirectory(prefix="bbx-steward-atlas-")))
            return materialize_commit_tree(repo, head_oid, root / "tree", ref=ref).tree_dir

        result = _atlas(
            steward, atlas, repo, entry, head_oid, get_head_tree,
            force=args.force, llm_bin=bbx_bin if llm_ready else None, model=args.model,
        )
        if llm_error:
            result["llm_unavailable"] = llm_error
        return {"ok": "error" not in result, "atlas": result}


def _run_repo(
    steward: StewardWorkspace, ledger: FactLedgerPort, repo: Path, args: argparse.Namespace, atlas: AtlasPort | None,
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
            with ExitStack() as scratch:
                head_tree: Path | Exception | None = None

                def get_head_tree() -> Path:
                    nonlocal head_tree
                    if head_tree is None:
                        try:
                            root = Path(scratch.enter_context(TemporaryDirectory(prefix="bbx-steward-mechanical-")))
                            head_tree = materialize_commit_tree(repo, head_oid, root / "tree", ref=delivered_ref).tree_dir
                        except (OSError, ValueError, subprocess.SubprocessError) as exc:
                            head_tree = exc
                    if isinstance(head_tree, Exception):
                        raise head_tree
                    return head_tree

                try:
                    report["dead_code"] = _dead_code(steward, repo, entry, head_oid, args.force, get_head_tree)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    report["dead_code"] = {"error": str(exc)}
                if atlas is not None:
                    report["atlas"] = _atlas(
                        steward, atlas, repo, entry, head_oid, get_head_tree,
                        force=args.force, llm_bin=bbx_bin if llm_ready else None,
                    )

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
    run.add_argument("--force", action="store_true", help="refresh dead code and atlas and request patrol regardless of watermarks")
    run.add_argument("--no-llm", action="store_true", help="skip new model calls")
    run.add_argument("--flush-sessions", action="store_true", help="skip the session idle wait")

    patrol = sub.add_parser("patrol-run", help="request immediate patrol on the default branch")
    patrol.add_argument("repo", type=Path)
    patrol.add_argument("--mode", choices=("simplification", "bug"), default="simplification")
    patrol.add_argument("--focus", default="")

    atlas = sub.add_parser("atlas", help="refresh the architecture atlas for an enabled repository")
    atlas.add_argument("repo", type=Path)
    atlas.add_argument("--force", action="store_true", help="refresh the atlas regardless of watermarks")
    atlas.add_argument("--no-llm", action="store_true", help="skip atlas model calls")
    atlas.add_argument("--model", help="override BBX_ATLAS_MODEL for atlas review")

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
    argv: list[str] | None = None, *, ledger: FactLedgerPort, atlas: AtlasPort | None = None,
    smtp_sender: Callable[..., None] | None = None,
) -> int:
    args = build_steward_parser().parse_args(argv)
    steward = StewardWorkspace(args.state_dir)
    try:
        command = args.subcommand
        if command == "enable":
            out = _enable_repo(steward, ledger, resolve_git_toplevel(args.repo), args.commit_interval, atlas)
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
        elif command == "atlas":
            out = _run_atlas_command(steward, atlas, resolve_git_toplevel(args.repo), args)
        elif command in {"run-once", "patrol-run"}:
            targets = (
                [resolve_git_toplevel(args.repo)] if args.repo is not None
                else [Path(entry["repo_path"]) for entry in steward.list_repos(enabled_only=True)]
            )
            reports = []
            for repo in targets:
                try:
                    reports.append(_run_repo(steward, ledger, repo, args, atlas))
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
