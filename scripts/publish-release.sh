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
    steward_plist_path: Path,
) -> dict[str, Any]:
    return {
        "current": _read_symlink_or_none(releases_dir / "current"),
        "plugins": {
            name: _read_symlink_or_none(plugins_dir / name)
            for name in (*PLUGIN_BUNDLES, *UNMOUNTED_PLUGIN_LINKS)
        },
        "steward_plist_exists": steward_plist_path.is_file(),
        "steward_plist_bytes": steward_plist_path.read_bytes() if steward_plist_path.is_file() else None,
    }


def _restore_host_state(
    prev: dict[str, Any],
    releases_dir: Path,
    plugins_dir: Path,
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

    if prev["steward_plist_exists"] and prev["steward_plist_bytes"] is not None:
        steward_plist_path.write_bytes(prev["steward_plist_bytes"])
        if not skip_launchctl and shutil.which("launchctl"):
            domain = f"gui/{os.getuid()}"
            subprocess.run(["launchctl", "bootout", domain, str(steward_plist_path)], capture_output=True)
            subprocess.run(["launchctl", "bootstrap", domain, str(steward_plist_path)], capture_output=True)
    else:
        if not skip_launchctl and shutil.which("launchctl") and steward_plist_path.exists():
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(steward_plist_path)], capture_output=True)
        steward_plist_path.unlink(missing_ok=True)


def _is_launchctl_not_loaded(proc: subprocess.CompletedProcess[str]) -> bool:
    if proc.returncode == 0:
        return False
    output = f"{proc.stdout}\n{proc.stderr}".lower()
    return proc.returncode in {3, 113} or "could not find service" in output or "no such process" in output


def _unload_launchctl(plist_path: Path, *, skip_launchctl: bool) -> None:
    if skip_launchctl:
        return
    launchctl = shutil.which("launchctl")
    if not launchctl or not plist_path.exists():
        return

    domain = f"gui/{os.getuid()}"
    bootout_proc = subprocess.run([launchctl, "bootout", domain, str(plist_path)], capture_output=True, text=True)
    if bootout_proc.returncode == 0 or _is_launchctl_not_loaded(bootout_proc):
        return

    print_proc = subprocess.run(
        [launchctl, "print", f"{domain}/{STEWARD_LAUNCHD_LABEL}"], capture_output=True, text=True,
    )
    if _is_launchctl_not_loaded(print_proc):
        return

    outputs = (bootout_proc.stdout, bootout_proc.stderr, print_proc.stdout, print_proc.stderr)
    details = "\n".join(output.strip() for output in outputs if output.strip())
    raise RuntimeError(
        f"Failed to unload {STEWARD_LAUNCHD_LABEL} via launchctl "
        f"(bootout={bootout_proc.returncode}, print={print_proc.returncode}): {details}"
    )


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


def _run_smoke_checks(plugins_dir: Path, cfg_dir: Path) -> None:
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
        mcp_bin = plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        if mcp_bin.is_file():
            expected_proc = subprocess.run(
                [
                    sys.executable, "-B", "-c",
                    "import json; from contracts.cli_contract import MCP_EXPOSED_SUBCOMMANDS, mcp_tool_name; "
                    "print(json.dumps([mcp_tool_name(c) for c in MCP_EXPOSED_SUBCOMMANDS]))",
                ],
                cwd=plugins_dir / "bbx-runtime",
                text=True, env=env, check=True, capture_output=True, timeout=15,
            )
            expected_tools = json.loads(expected_proc.stdout)
            requests = (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-u", str(mcp_bin)],
                input="".join(json.dumps(request) + "\n" for request in requests),
                text=True, env=env, check=True, capture_output=True, timeout=15,
            )
            initialized, listed = map(json.loads, proc.stdout.splitlines())
            actual_tools = [tool.get("name") for tool in listed.get("result", {}).get("tools", ())]
            if (initialized.get("id") != 1 or initialized["result"]["serverInfo"]["name"] != "bbx"
                    or listed.get("id") != 2 or not expected_tools or actual_tools != expected_tools):
                raise RuntimeError("BBX MCP handshake smoke check failed")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Atomic single-pointer publisher and rollback tool for BBX V10")
    parser.add_argument("--target-sha", default="")
    parser.add_argument("--releases-dir", default=os.environ.get("BBX_RELEASES_DIR") or "~/.gemini-codex-runs/releases")
    parser.add_argument("--plugins-dir", default=os.environ.get("BBX_PLUGINS_DIR") or "~/.gemini/config/plugins")
    parser.add_argument("--config-dir", default=os.environ.get("CODEX_BLACKBOX_CONFIG_DIR") or "~/.config/bbx-runtime")
    parser.add_argument("--launchagents-dir", default=os.environ.get("BBX_LAUNCHAGENTS_DIR") or "~/Library/LaunchAgents")
    parser.add_argument("--skip-launchctl", action="store_true")
    parser.add_argument("--rollback", default="")
    args = parser.parse_args(argv)

    releases_dir = _canon_dir(args.releases_dir)
    plugins_dir = _canon_dir(args.plugins_dir)
    cfg_dir = _canon_dir(args.config_dir)
    launchagents_dir = _canon_dir(args.launchagents_dir)
    steward_plist_path = launchagents_dir / f"{STEWARD_LAUNCHD_LABEL}.plist"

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
            validate_release_snapshot(snap_dir, allow_legacy_rollback=True)
    except Exception as exc:
        print(f"Release preparation failed: {exc}", file=sys.stderr)
        return 1

    current_link = releases_dir / "current"
    prev_state = _capture_host_state(releases_dir, plugins_dir, steward_plist_path)

    def _swap_pointers() -> None:
        _atomic_symlink(str(snap_dir), current_link)
        for bundle in PLUGIN_BUNDLES:
            _atomic_symlink(str(current_link / bundle), plugins_dir / bundle)
        for bundle in UNMOUNTED_PLUGIN_LINKS:
            stale_link = plugins_dir / bundle
            if stale_link.is_symlink():
                stale_link.unlink()

    swapped = False
    try:
        _drain_under_launch_lock(cfg_dir, _swap_pointers)
        swapped = True
        # Unload the retired steward when switching to a three-bundle snapshot.
        if not (snap_dir / "bbx-steward" / "bin" / "bbx-steward").is_file():
            _unload_launchctl(steward_plist_path, skip_launchctl=args.skip_launchctl)
            steward_plist_path.unlink(missing_ok=True)
        _run_smoke_checks(plugins_dir, cfg_dir)
    except Exception as exc:
        if swapped:
            _restore_host_state(
                prev_state,
                releases_dir,
                plugins_dir,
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
