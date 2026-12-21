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
from vocab import BbxError, parse_commit_oid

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


@contextmanager
def _drain_occ(cfg_dir: Path):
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
        yield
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


def _run_smoke_checks(plugins_dir: Path, *, mode: str = "publish") -> None:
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
        empty_pre = subprocess.run(
            [sys.executable, "-B", str(hook_bin), "--event", "PreToolUse"],
            input="",
            text=True,
            env=env,
            check=True,
            capture_output=True,
            timeout=15,
        )
        if loads_strict(empty_pre.stdout).get("decision") != "deny":
            raise RuntimeError("BBX PreToolUse fail-closed smoke check failed")
        if mode == "publish":
            smoke_dir = Path(smoke_logs)
            preamble = (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
                "It is provided by the system as important information to pay attention to.\n\n"
            )
            boost_transcript = smoke_dir / "boost_transcript_full.jsonl"
            boost_transcript.write_text(
                dumps_strict({
                    "step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE",
                    "content": preamble + "<SYSTEM_MESSAGE>\nThis is a periodic system reminder.\n</SYSTEM_MESSAGE>",
                }) + "\n"
                + dumps_strict({
                    "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                    "content": (
                        preamble
                        + "<SYSTEM_MESSAGE>\n"
                        + "[Message] timestamp=2026-12-21T05:05:13Z sender=smoke-parent "
                        + "priority=MESSAGE_PRIORITY_HIGH content=**Task**: /boost smoke check\n</SYSTEM_MESSAGE>"
                    ),
                }) + "\n",
                encoding="utf-8",
            )
            bad_lock_transcript = smoke_dir / "bad_lock_transcript_full.jsonl"
            bad_lock_transcript.write_text(
                dumps_strict({
                    "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                    "content": preamble + "<SYSTEM_MESSAGE>\n[Message] sender=smoke-parent content=[SUBAGENT_LOCK role=unknown]\n</SYSTEM_MESSAGE>",
                }) + "\n",
                encoding="utf-8",
            )
            pre_cases = (
                (
                    "host subagent nested invoke_subagent",
                    {
                        "cwd": smoke_logs,
                        "workspacePaths": [smoke_logs],
                        "transcriptPath": str(boost_transcript),
                        "toolCall": {
                            "name": "invoke_subagent",
                            "args": {"TypeName": "DeepInvestigatorWorkerL0", "Prompt": "smoke"},
                        },
                    },
                    "allow",
                    "",
                ),
                (
                    "host subagent read-only shell",
                    {
                        "cwd": smoke_logs,
                        "workspacePaths": [smoke_logs],
                        "transcriptPath": str(boost_transcript),
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                    },
                    "allow",
                    "",
                ),
                (
                    "host subagent bbx mutation denial",
                    {
                        "cwd": smoke_logs,
                        "workspacePaths": [smoke_logs],
                        "transcriptPath": str(boost_transcript),
                        "toolCall": {
                            "name": "bbx-runtime_bbx_bbx_branch",
                            "args": {"repo": smoke_logs, "branch": "feat/smoke", "goal": "smoke", "gate": "true"},
                        },
                    },
                    "deny",
                    "guard:host.bbx_role_denied",
                ),
                (
                    "broken subagent lock fail-closed",
                    {
                        "cwd": smoke_logs,
                        "workspacePaths": [smoke_logs],
                        "transcriptPath": str(bad_lock_transcript),
                        "toolCall": {
                            "name": "invoke_subagent",
                            "args": {"TypeName": "DeepInvestigatorWorkerL0", "Prompt": "smoke"},
                        },
                    },
                    "deny",
                    "guard:host.untrusted",
                ),
            )
            for label, payload, expected_decision, expected_rule in pre_cases:
                pre_proc = subprocess.run(
                    [sys.executable, "-B", str(hook_bin), "--event", "PreToolUse"],
                    input=dumps_strict(payload),
                    text=True,
                    env=env,
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                verdict = loads_strict(pre_proc.stdout)
                if verdict.get("decision") != expected_decision or expected_rule not in str(verdict.get("reason", "")):
                    raise RuntimeError(f"BBX PreToolUse smoke check failed ({label}): {verdict}")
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
        with _drain_occ(cfg_dir):
            prev_state = _capture_host_state(releases_dir, plugins_dir)
            try:
                _drain_under_launch_lock(cfg_dir, _swap_pointers)
                _run_smoke_checks(plugins_dir, mode=mode)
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
