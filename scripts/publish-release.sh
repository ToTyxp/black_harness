#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
exec python3 -B - "$REPO_ROOT" "$@" <<'PY_PUBLISH'
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

REPO_ROOT = Path(sys.argv[1]).resolve()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from assembly.build_release import build_release_snapshot, validate_release_snapshot
from boxes.codex_runner import CodexRunner
from boxes.codex_runner.transport import LAUNCH_LOCK
from vocab import BbxError, parse_commit_oid

PLUGIN_BUNDLES = ("bbx-runtime", "bbx-conductor")
UNMOUNTED_PLUGIN_LINKS = ("bbx-observer",)
LEGACY_V9_LAUNCHD_LABEL = "com.gemini-codex.triage-mailer"
STEWARD_LAUNCHD_LABEL = "com.bbx.posthoc-steward"


def _canon_dir(raw: str) -> Path:
    path = Path(raw).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _atomic_symlink(target: str, link_path: Path) -> None:
    tmp = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    tmp.unlink(missing_ok=True)
    os.symlink(target, tmp)
    os.replace(tmp, link_path)


def _read_symlink_or_none(path: Path) -> str | None:
    return os.readlink(path) if path.is_symlink() else None


def _capture_host_state(
    releases_dir: Path,
    plugins_dir: Path,
    sidecars_dir: Path,
    plist_path: Path,
    steward_plist_path: Path,
) -> dict[str, Any]:
    return {
        "current": _read_symlink_or_none(releases_dir / "current"),
        "plugins": {
            name: _read_symlink_or_none(plugins_dir / name)
            for name in (*PLUGIN_BUNDLES, *UNMOUNTED_PLUGIN_LINKS, "codex-blackbox")
        },
        "plist_exists": plist_path.is_file(),
        "plist_bytes": plist_path.read_bytes() if plist_path.is_file() else None,
        "steward_plist_exists": steward_plist_path.is_file(),
        "steward_plist_bytes": steward_plist_path.read_bytes() if steward_plist_path.is_file() else None,
        "retry_active": (sidecars_dir / "bbx-retry-attribution").exists(),
        "retry_retired": (sidecars_dir / ".retired-bbx-retry-attribution").exists(),
    }


def _restore_host_state(
    prev: dict[str, Any],
    releases_dir: Path,
    plugins_dir: Path,
    sidecars_dir: Path,
    plist_path: Path,
    steward_plist_path: Path,
    *,
    skip_launchctl: bool,
) -> None:
    current = releases_dir / "current"
    if prev["current"] is not None:
        _atomic_symlink(prev["current"], current)
    elif current.is_symlink():
        current.unlink(missing_ok=True)

    for name, target in prev["plugins"].items():
        link = plugins_dir / name
        if target is not None:
            _atomic_symlink(target, link)
        elif link.is_symlink():
            link.unlink(missing_ok=True)

    active_sc = sidecars_dir / "bbx-retry-attribution"
    retired_sc = sidecars_dir / ".retired-bbx-retry-attribution"
    if prev["retry_active"] and not active_sc.exists() and retired_sc.exists():
        retired_sc.rename(active_sc)
    elif not prev["retry_active"] and active_sc.exists() and not retired_sc.exists():
        active_sc.rename(retired_sc)

    for p_exists, p_bytes, p_path in (
        (prev["plist_exists"], prev["plist_bytes"], plist_path),
        (prev["steward_plist_exists"], prev["steward_plist_bytes"], steward_plist_path),
    ):
        if p_exists and p_bytes is not None:
            p_path.write_bytes(p_bytes)
            if not skip_launchctl and shutil.which("launchctl"):
                domain = f"gui/{os.getuid()}"
                subprocess.run(["launchctl", "bootout", domain, str(p_path)], capture_output=True)
                subprocess.run(["launchctl", "bootstrap", domain, str(p_path)], capture_output=True)
        else:
            if not skip_launchctl and shutil.which("launchctl") and p_path.exists():
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(p_path)], capture_output=True)
            p_path.unlink(missing_ok=True)


def _apply_launchctl(plist_path: Path, *, skip_launchctl: bool) -> None:
    if skip_launchctl:
        return
    launchctl = shutil.which("launchctl")
    if not launchctl:
        return
    domain = f"gui/{os.getuid()}"
    # bootout may return non-zero when the service was not previously loaded; ignore initial absence.
    subprocess.run([launchctl, "bootout", domain, str(plist_path)], capture_output=True)
    boot = subprocess.run([launchctl, "bootstrap", domain, str(plist_path)], capture_output=True, text=True)
    if boot.returncode != 0:
        detail = (boot.stderr or boot.stdout or "").strip()
        raise RuntimeError(f"launchctl bootstrap failed for {LEGACY_V9_LAUNCHD_LABEL} (rc={boot.returncode}): {detail}")


def _unload_launchctl(plist_path: Path, *, skip_launchctl: bool) -> None:
    if skip_launchctl:
        return
    launchctl = shutil.which("launchctl")
    if launchctl and plist_path.exists():
        subprocess.run([launchctl, "bootout", f"gui/{os.getuid()}", str(plist_path)], capture_output=True)


def _drain_under_launch_lock(cfg_dir: Path, swap_fn: Any) -> None:
    cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = cfg_dir / LAUNCH_LOCK
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not CodexRunner(config_dir=cfg_dir).drain_pool(15.0):
            raise RuntimeError("Codex pool failed to drain within timeout; aborting pointer switch")
        swap_fn()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _run_smoke_checks(plugins_dir: Path, cfg_dir: Path, releases_dir: Path) -> None:
    smoke_base = os.environ.get("BBX_SMOKE_TMPDIR") or None
    with TemporaryDirectory(prefix="bbx-smoke-logs-", dir=smoke_base) as smoke_logs:
        env = dict(os.environ)
        env["BBX_LOG_DIR"] = smoke_logs
        env["CODEX_BLACKBOX_LOG_DIR"] = smoke_logs
        env["CODEX_BLACKBOX_CONFIG_DIR"] = str(cfg_dir)
        bbx_bin = plugins_dir / "bbx-runtime" / "bin" / "bbx"
        hook_bin = plugins_dir / "bbx-runtime" / "runtime" / "runtime_hook.py"
        subprocess.run([sys.executable, "-B", str(bbx_bin), "status", "--pool"], env=env, check=True, capture_output=True)
        subprocess.run(
            [sys.executable, "-B", str(hook_bin), "--event", "Stop"],
            input="{}",
            text=True,
            env=env,
            check=True,
            capture_output=True,
        )
        steward_bin = releases_dir / "current" / "bbx-steward" / "bin" / "bbx-steward"
        if steward_bin.is_file():
            subprocess.run(
                [sys.executable, "-B", str(steward_bin), "--state-dir", smoke_logs, "status"],
                env=env,
                check=True,
                capture_output=True,
            )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Atomic single-pointer publisher and rollback tool for BBX V10")
    parser.add_argument("--target-sha", default="")
    parser.add_argument("--releases-dir", default=os.environ.get("BBX_RELEASES_DIR") or "~/.gemini-codex-runs/releases")
    parser.add_argument("--plugins-dir", default=os.environ.get("BBX_PLUGINS_DIR") or "~/.gemini/config/plugins")
    parser.add_argument("--sidecars-dir", default=os.environ.get("BBX_SIDECARS_DIR") or "~/.gemini/config/sidecars")
    parser.add_argument("--config-dir", default=os.environ.get("CODEX_BLACKBOX_CONFIG_DIR") or "~/.config/bbx-runtime")
    parser.add_argument("--launchagents-dir", default=os.environ.get("BBX_LAUNCHAGENTS_DIR") or "~/Library/LaunchAgents")
    parser.add_argument("--skip-launchctl", action="store_true")
    parser.add_argument("--rollback", default="")
    parser.add_argument("--rollback-v9", action="store_true")
    args = parser.parse_args(argv)

    releases_dir = _canon_dir(args.releases_dir)
    plugins_dir = _canon_dir(args.plugins_dir)
    sidecars_dir = _canon_dir(args.sidecars_dir)
    cfg_dir = _canon_dir(args.config_dir)
    launchagents_dir = _canon_dir(args.launchagents_dir)
    plist_path = launchagents_dir / f"{LEGACY_V9_LAUNCHD_LABEL}.plist"
    steward_plist_path = launchagents_dir / f"{STEWARD_LAUNCHD_LABEL}.plist"
    pre_v10_meta_path = releases_dir / ".pre-v10-state.json"
    pre_v10_target_file = releases_dir / ".pre-v10-target"

    if args.rollback_v9:
        if not pre_v10_target_file.is_file():
            print(f"Missing V9 rollback record: {pre_v10_target_file}", file=sys.stderr)
            return 1
        v9_target = Path(pre_v10_target_file.read_text(encoding="utf-8").strip())
        if not v9_target.is_dir():
            print(f"Recorded V9 snapshot directory does not exist: {v9_target}", file=sys.stderr)
            return 1
        meta: dict[str, Any] = {}
        if pre_v10_meta_path.is_file():
            meta = json.loads(pre_v10_meta_path.read_text(encoding="utf-8"))

        def _swap_to_v9() -> None:
            for bundle in (*PLUGIN_BUNDLES, *UNMOUNTED_PLUGIN_LINKS):
                (plugins_dir / bundle).unlink(missing_ok=True)
            _atomic_symlink(str(v9_target), plugins_dir / "codex-blackbox")
            retired = sidecars_dir / ".retired-bbx-retry-attribution"
            active = sidecars_dir / "bbx-retry-attribution"
            if retired.exists() and not active.exists():
                retired.rename(active)

        try:
            _drain_under_launch_lock(cfg_dir, _swap_to_v9)
            _unload_launchctl(steward_plist_path, skip_launchctl=args.skip_launchctl)
            steward_plist_path.unlink(missing_ok=True)
            bak_plist = releases_dir / ".pre-v10-plist.bak"
            if meta.get("had_plist", bak_plist.is_file()) and bak_plist.is_file():
                shutil.copyfile(bak_plist, plist_path)
                _apply_launchctl(plist_path, skip_launchctl=args.skip_launchctl)
            else:
                _unload_launchctl(plist_path, skip_launchctl=args.skip_launchctl)
                plist_path.unlink(missing_ok=True)
        except Exception as exc:
            print(f"rollback-v9 failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "mode": "rollback-v9", "restored": str(v9_target)}))
        return 0

    mode = "rollback_v10" if args.rollback else "publish"
    target_sha = args.rollback or args.target_sha
    try:
        if mode == "publish":
            if not target_sha:
                branch = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "symbolic-ref", "-q", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                if branch != "main":
                    raise RuntimeError(
                        f"Refusing unpinned publish outside main branch (current: {branch or 'detached'}); pass --target-sha"
                    )
                dirty = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                if dirty:
                    raise RuntimeError("Refusing publish from dirty working tree")
                target_sha = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
            snap_dir = build_release_snapshot(REPO_ROOT, releases_dir, target_sha, from_git=True)
        else:
            oid = str(parse_commit_oid(target_sha, phase="rollback"))
            snap_dir = releases_dir / oid
            validate_release_snapshot(snap_dir, allow_legacy_three_bundle=True)
    except Exception as exc:
        print(f"Release preparation failed: {exc}", file=sys.stderr)
        return 1

    current_link = releases_dir / "current"
    prev_state = _capture_host_state(releases_dir, plugins_dir, sidecars_dir, plist_path, steward_plist_path)

    # Record V9 cutover baseline once when migrating from codex-blackbox symlink
    v9_link = plugins_dir / "codex-blackbox"
    if v9_link.is_symlink() and not pre_v10_target_file.exists():
        resolved_v9 = str(v9_link.resolve())
        pre_v10_target_file.write_text(resolved_v9 + "\n", encoding="utf-8")
        had_plist = plist_path.is_file()
        if had_plist:
            shutil.copyfile(plist_path, releases_dir / ".pre-v10-plist.bak")
        pre_v10_meta_path.write_text(
            json.dumps(
                {
                    "v9_target": resolved_v9,
                    "had_plist": had_plist,
                    "had_retry_sidecar": (sidecars_dir / "bbx-retry-attribution").exists(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def _swap_pointers() -> None:
        _atomic_symlink(str(snap_dir), current_link)
        for bundle in PLUGIN_BUNDLES:
            _atomic_symlink(str(current_link / bundle), plugins_dir / bundle)
        for bundle in UNMOUNTED_PLUGIN_LINKS:
            stale_link = plugins_dir / bundle
            if stale_link.is_symlink():
                stale_link.unlink()
        if v9_link.is_symlink():
            v9_link.unlink()
        legacy_sc = sidecars_dir / "bbx-retry-attribution"
        retired_sc = sidecars_dir / ".retired-bbx-retry-attribution"
        if legacy_sc.exists() and not retired_sc.exists():
            legacy_sc.rename(retired_sc)

    swapped = False
    try:
        _drain_under_launch_lock(cfg_dir, _swap_pointers)
        swapped = True
        # Retire legacy V9 triage-mailer plist; if rolling back to an early 3-bundle V10 snapshot lacking bbx-steward, also retire steward plist.
        _unload_launchctl(plist_path, skip_launchctl=args.skip_launchctl)
        plist_path.unlink(missing_ok=True)
        if not (snap_dir / "bbx-steward" / "bin" / "bbx-steward").is_file():
            _unload_launchctl(steward_plist_path, skip_launchctl=args.skip_launchctl)
            steward_plist_path.unlink(missing_ok=True)
        _run_smoke_checks(plugins_dir, cfg_dir, releases_dir)
    except Exception as exc:
        if swapped:
            _restore_host_state(
                prev_state,
                releases_dir,
                plugins_dir,
                sidecars_dir,
                plist_path,
                steward_plist_path,
                skip_launchctl=args.skip_launchctl,
            )
        print(f"Release cutover failed (rolled back): {exc}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "mode": mode,
                "target_sha": snap_dir.name,
                "current": str(current_link),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[2:]))
PY_PUBLISH
