#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
exec python3 -B - "$REPO_ROOT" "$@" <<'PY_PUBLISH'
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

REPO_ROOT = Path(sys.argv[1]).resolve()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from assembly._defaults import DEFAULT_CONFIG_DIR
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from assembly.container import OCC_WRITERS_LOCK
from boxes.codex_runner import CodexRunner
from boxes.codex_runner.transport import LAUNCH_LOCK
from contracts.primitives.json_strict import dumps_strict, loads_strict
from vocab import BbxError, COMMIT_OID_RE, parse_commit_oid

PLUGIN_BUNDLES = ("bbx-runtime", "bbx-conductor")
UNMOUNTED_PLUGIN_LINKS = ("bbx-observer",)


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


def _capture_host_state(releases_dir: Path, plugins_dir: Path) -> dict[str, Any]:
    return {
        "current": _read_symlink_or_none(releases_dir / "current"),
        "plugins": {
            name: _read_symlink_or_none(plugins_dir / name)
            for name in (*PLUGIN_BUNDLES, *UNMOUNTED_PLUGIN_LINKS)
        },
    }


def _restore_host_state(prev: dict[str, Any], releases_dir: Path, plugins_dir: Path) -> None:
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


def _check_snapshot_config_dir(snap_dir: Path, cfg_dir: Path, *, label: str) -> None:
    runtime_dir = snap_dir / "bbx-runtime"
    if not (runtime_dir / "assembly/container.py").is_file():
        raise RuntimeError(f"{label} snapshot is missing its config resolver: {runtime_dir}")
    # Import the snapshot resolver in a fresh process with the caller's environment and cwd.
    proc = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from assembly.container import resolve_config_dir\n"
            "sys.stdout.buffer.write(os.fsencode(resolve_config_dir()))\n",
            str(runtime_dir),
        ],
        stdout=subprocess.PIPE, check=True, timeout=15,
    )
    snapshot_cfg_dir = Path(os.fsdecode(proc.stdout))
    if snapshot_cfg_dir != cfg_dir:
        raise RuntimeError(
            f"{label} snapshot resolves its Codex pool directory to {str(snapshot_cfg_dir)!r}, "
            f"but the publisher selected {str(cfg_dir)!r}. "
            "Set BBX_CONFIG_DIR and CODEX_BLACKBOX_CONFIG_DIR to the same directory as the publisher."
        )


def _legacy_entries(current: Path, plugins: Path) -> tuple[Path, ...]:
    # BBX_RUNTIME_BIN can pin a historical snapshot even when current uses the writer lock.
    roots = {
        root for root in current.parent.iterdir()
        if COMMIT_OID_RE.fullmatch(root.name) and (root / "bbx-runtime").is_dir()
        and not (root / "bbx-runtime/assembly/bbx_job_host.py").is_file()
    }
    if current.is_symlink() and not (current / "bbx-runtime/assembly/bbx_job_host.py").is_file():
        roots.update((current.resolve(), current, plugins))
    return tuple(
        root / "bbx-runtime" / script
        for root in roots
        for script in ("bin/bbx", "runtime/bbx.py", "assembly/bbx_cli.py")
    )


def _legacy_writers(entries: tuple[Path, ...]) -> list[str]:
    # Historical V10 processes do not participate in the writer lock. Inspect only
    # the current user's runtime entries and never expose command arguments in errors.
    processes = subprocess.run(
        ["ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,command="],
        capture_output=True, check=True, timeout=5,
    )
    entry = re.compile(
        rb"(?:^|\s)(?:" + b"|".join(re.escape(os.fsencode(path)) for path in entries) + rb")\s+"
        rb"(?:branch|work|review|run|reverify|recast|update-spec|land-batch|merge-main|merge-branch|gc)(?:\s|$)"
    )
    writers = []
    for line in processes.stdout.splitlines():
        fields = line.split(None, 1)
        if len(fields) == 2 and entry.search(fields[1]):
            writers.append(fields[0].decode("ascii"))
    return writers


@contextmanager
def _drain_occ(cfg_dir: Path, current: Path, plugins: Path):
    # Writers can launch a pool, so always drain them before taking LAUNCH_LOCK.
    cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(cfg_dir / OCC_WRITERS_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("OCC writers failed to drain before cutover")
                time.sleep(0.1)
        entries = _legacy_entries(current, plugins)
        if entries:
            while writers := _legacy_writers(entries):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"V10 OCC writers still active: {writers}")
                time.sleep(0.1)
        yield entries
    finally:
        os.close(fd)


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


def _run_smoke_checks(plugins_dir: Path) -> None:
    smoke_base = os.environ.get("BBX_SMOKE_TMPDIR") or None
    with TemporaryDirectory(prefix="bbx-smoke-logs-", dir=smoke_base) as smoke_logs:
        env = dict(os.environ)
        env["BBX_LOG_DIR"] = smoke_logs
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
        expected_proc = subprocess.run(
            [
                sys.executable, "-B", "-c",
                "from contracts.primitives.json_strict import dumps_strict; "
                "from contracts.cli.cli_contract import MCP_EXPOSED_SUBCOMMANDS, mcp_tool_name; "
                "print(dumps_strict([mcp_tool_name(c) for c in MCP_EXPOSED_SUBCOMMANDS]))",
            ],
            cwd=plugins_dir / "bbx-runtime",
            text=True, env=env, check=True, capture_output=True, timeout=15,
        )
        expected_tools = loads_strict(expected_proc.stdout)
        requests = (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-u", str(mcp_bin)],
            input="".join(dumps_strict(request) + "\n" for request in requests),
            text=True, env=env, check=True, capture_output=True, timeout=15,
        )
        initialized, listed = map(loads_strict, proc.stdout.splitlines())
        actual_tools = [tool.get("name") for tool in listed.get("result", {}).get("tools", ())]
        if (initialized.get("id") != 1 or initialized["result"]["serverInfo"]["name"] != "bbx"
                or listed.get("id") != 2 or not expected_tools or actual_tools != expected_tools):
            raise RuntimeError("BBX MCP handshake smoke check failed")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Atomic single-pointer publisher and rollback tool for BBX V10")
    parser.add_argument("--target-sha", default="")
    parser.add_argument("--releases-dir", default=os.environ.get("BBX_RELEASES_DIR") or "~/.gemini-codex-runs/releases")
    parser.add_argument("--plugins-dir", default=os.environ.get("BBX_PLUGINS_DIR") or "~/.gemini/config/plugins")
    parser.add_argument("--config-dir", default=os.environ.get("BBX_CONFIG_DIR", "").strip() or DEFAULT_CONFIG_DIR)
    parser.add_argument("--rollback", default="")
    args = parser.parse_args(argv)

    releases_dir = _canon_dir(args.releases_dir)
    plugins_dir = _canon_dir(args.plugins_dir)
    cfg_dir = Path(args.config_dir).expanduser().resolve()
    current_link = releases_dir / "current"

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
            validate_release_snapshot(snap_dir, rollback=True)
        _check_snapshot_config_dir(snap_dir, cfg_dir, label="Target")
        if current_link.is_symlink():
            _check_snapshot_config_dir(current_link.resolve(), cfg_dir, label="Current")
    except Exception as exc:
        print(f"Release preparation failed: {exc}", file=sys.stderr)
        return 1

    def _swap_pointers() -> None:
        _atomic_symlink(str(snap_dir), current_link)
        for bundle in PLUGIN_BUNDLES:
            _atomic_symlink(str(current_link / bundle), plugins_dir / bundle)
        for bundle in UNMOUNTED_PLUGIN_LINKS:
            stale_link = plugins_dir / bundle
            if stale_link.is_symlink():
                stale_link.unlink()

    try:
        with _drain_occ(cfg_dir, current_link, plugins_dir) as legacy:
            prev_state = _capture_host_state(releases_dir, plugins_dir)
            try:
                _drain_under_launch_lock(cfg_dir, _swap_pointers)
                # Catch V10 writers entering between the last scan and pointer replacement.
                if legacy and (writers := _legacy_writers(legacy)):
                    raise RuntimeError(f"V10 OCC writers entered during cutover: {writers}")
                _run_smoke_checks(plugins_dir)
            except Exception:
                _restore_host_state(prev_state, releases_dir, plugins_dir)
                raise
    except Exception as exc:
        print(f"Release cutover failed (rolled back): {exc}", file=sys.stderr)
        return 1

    print(
        dumps_strict(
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
