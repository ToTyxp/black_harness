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
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

REPO_ROOT = Path(sys.argv[1]).resolve()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from assembly._defaults import STABLE_RELEASES
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from assembly.container import OCC_WRITERS_LOCK, build_runtime, drain_under_launch_lock, resolve_config_dir
from contracts.primitives.atomic_io import file_lock
from contracts.primitives.runtime_env import (
    clean_git_env, expand_host_path, resolve_plugins_dir, resolve_releases_dir, resolve_smoke_tmpdir,
)
from contracts.primitives.json_strict import dumps_strict, loads_strict
from vocab import COMMIT_OID_RE, parse_commit_oid

PLUGIN_BUNDLES = ("bbx-runtime", "bbx-conductor")


def _canon_dir(raw: Path) -> Path:
    path = expand_host_path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _atomic_symlink(target: str, link_path: Path) -> None:
    if _read_symlink_or_none(link_path) == target:
        return
    if not link_path.is_symlink() and link_path.exists():
        raise FileExistsError(f"Expected a symlink or missing path: {link_path}")
    tmp = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    tmp.unlink(missing_ok=True)
    os.symlink(target, tmp)
    try:
        os.replace(tmp, link_path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_symlink_or_none(path: Path) -> str | None:
    return os.readlink(path) if path.is_symlink() else None


def _capture_host_state(releases_dir: Path, plugins_dir: Path) -> dict[str, Any]:
    return {
        "current": _read_symlink_or_none(releases_dir / "current"),
        "plugins": {
            name: _read_symlink_or_none(plugins_dir / name)
            for name in PLUGIN_BUNDLES
        },
    }


def _restore_host_state(state: dict[str, Any], releases_dir: Path, plugins_dir: Path) -> None:
    links = {releases_dir / "current": state["current"]}
    links.update({plugins_dir / name: target for name, target in state["plugins"].items()})
    for link, target in links.items():
        if target is not None:
            _atomic_symlink(target, link)
        elif link.is_symlink():
            link.unlink(missing_ok=True)
    _verify_host_state(state, releases_dir, plugins_dir)


def _verify_host_state(state: dict[str, Any], releases_dir: Path, plugins_dir: Path) -> None:
    if _capture_host_state(releases_dir, plugins_dir) != state:
        raise RuntimeError("Release pointer or plugin symlink mismatch")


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
            "Set BBX_CONFIG_DIR to the same directory as the publisher."
        )


def _writer_diagnostics(lock: Path) -> str:
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-Fpcfl", "--", str(lock)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    candidates = []
    pid = command = ""
    for line in result.stdout[:8192].decode(errors="replace").splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid, command = value, ""
        elif field == "c":
            command = value[:64]
        elif field == "l" and pid.isdecimal() and pid != str(os.getpid()):
            candidates.append(f"pid={pid} command={command!r} lock={value[:1]!r}")
            if len(candidates) == 8:
                break
    return "; candidates: " + ", ".join(candidates) if candidates else ""


@contextmanager
def _drain_occ(cfg_dir: Path):
    # Writers can launch a pool, so always drain them before blocking pool launches.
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
                    detail = _writer_diagnostics(cfg_dir / OCC_WRITERS_LOCK)
                    raise RuntimeError(f"OCC writers failed to drain before cutover{detail}")
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def _run_smoke_checks(plugins_dir: Path, *, mode: str = "publish") -> None:
    smoke_base = resolve_smoke_tmpdir()
    with TemporaryDirectory(prefix="bbx-smoke-logs-", dir=smoke_base) as smoke_logs:
        env = clean_git_env()
        env["BBX_LOG_DIR"] = smoke_logs
        bbx_bin = plugins_dir / "bbx-runtime" / "bin" / "bbx"
        hook_bin = plugins_dir / "bbx-runtime" / "runtime" / "runtime_hook.py"
        subprocess.run([sys.executable, "-B", str(bbx_bin), "status", "--pool"], env=env, check=True, capture_output=True, timeout=15)
        subprocess.run(
            [sys.executable, "-B", str(hook_bin), "--event", "Stop"],
            input="{}",
            text=True,
            env=env,
            check=True,
            capture_output=True,
            timeout=15,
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


def _retire_snapshots(releases: Path, prev: dict[str, Any]) -> list[Path]:
    protected = {(releases / "current").resolve(strict=True)}
    protected.update(releases / oid for oid in STABLE_RELEASES)
    if prev["current"] is not None:
        protected.add((releases / prev["current"]).resolve())

    trash = []
    for entry in list(releases.iterdir()):
        oid = entry.name
        if not COMMIT_OID_RE.fullmatch(oid) or entry in protected:
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            with file_lock(releases / f".build-{oid}.lock", blocking=False):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                retired = releases / f".trash-{os.getpid()}-{oid}"
                os.replace(entry, retired)
                trash.append(retired)
        except BlockingIOError:
            continue
        except (OSError, ValueError) as exc:
            print(f"Warning: cannot retire {entry}: {exc}", file=sys.stderr)
    return trash


def _remove_retired(trash: list[Path]) -> None:
    for path in trash:
        try:
            for _, _, _, fd in os.fwalk(path, follow_symlinks=False):
                os.fchmod(fd, os.fstat(fd).st_mode | 0o300)
            shutil.rmtree(path)
        except OSError as exc:
            print(f"Warning: cannot remove {path}: {exc}", file=sys.stderr)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Atomic single-pointer publisher and rollback tool for BBX V10")
    parser.add_argument("--target-sha", default="")
    parser.add_argument("--releases-dir", type=Path)
    parser.add_argument("--plugins-dir", type=Path)
    parser.add_argument("--config-dir", type=Path)
    parser.add_argument("--rollback")
    args = parser.parse_args(argv)

    releases_dir = _canon_dir(args.releases_dir or resolve_releases_dir())
    plugins_dir = _canon_dir(args.plugins_dir or resolve_plugins_dir())
    cfg_dir = resolve_config_dir(args.config_dir)
    try:
        with file_lock(releases_dir / ".publish.lock"):
            return _publish(args, releases_dir, plugins_dir, cfg_dir)
    except (OSError, ValueError) as exc:
        print(f"Release transaction failed: {exc}", file=sys.stderr)
        return 1


def _publish(args: argparse.Namespace, releases_dir: Path, plugins_dir: Path, cfg_dir: Path) -> int:
    current_link = releases_dir / "current"

    mode = "rollback_v10" if args.rollback is not None else "publish"
    target_sha = args.rollback if args.rollback is not None else args.target_sha
    try:
        if mode == "publish":
            if not target_sha:
                git_env = clean_git_env()
                branch = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "symbolic-ref", "-q", "--short", "HEAD"],
                    capture_output=True, env=git_env,
                    text=True,
                ).stdout.strip()
                if branch != "main":
                    raise RuntimeError(
                        f"Refusing unpinned publish outside main branch (current: {branch or 'detached'}); pass --target-sha"
                    )
                dirty = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
                    capture_output=True, env=git_env,
                    text=True,
                    check=True,
                ).stdout.strip()
                if dirty:
                    raise RuntimeError("Refusing publish from dirty working tree")
                target_sha = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "HEAD"],
                    capture_output=True, env=git_env,
                    text=True,
                    check=True,
                ).stdout.strip()
            snap_dir = build_release_snapshot(REPO_ROOT, releases_dir, target_sha, from_git=True)
        else:
            oid = str(parse_commit_oid(target_sha, phase="rollback"))
            if oid not in STABLE_RELEASES:
                raise RuntimeError(f"Rollback target {oid} is not in STABLE_RELEASES")
            snap_dir = releases_dir / oid
            if not os.path.lexists(snap_dir):
                snap_dir = build_release_snapshot(REPO_ROOT, releases_dir, oid, from_git=True, rollback=True)
            validate_release_snapshot(snap_dir, rollback=True)
        _check_snapshot_config_dir(snap_dir, cfg_dir, label="Target")
        if current_link.is_symlink():
            _check_snapshot_config_dir(current_link.resolve(), cfg_dir, label="Current")
    except Exception as exc:
        print(f"Release preparation failed: {exc}", file=sys.stderr)
        return 1

    target_state = {
        "current": str(snap_dir),
        "plugins": {name: str(current_link / name) for name in PLUGIN_BUNDLES},
    }

    def switch() -> None:
        try:
            _restore_host_state(target_state, releases_dir, plugins_dir)
        except BaseException:
            _restore_host_state(prev_state, releases_dir, plugins_dir)
            raise

    def restore() -> None:
        nonlocal restoring
        restoring = True
        _restore_host_state(prev_state, releases_dir, plugins_dir)

    try:
        with _drain_occ(cfg_dir):
            if mode == "rollback_v10":
                # Offline fencing takes the launch lock itself. Keep writers drained throughout.
                runtime = build_runtime(config_dir=cfg_dir)
                runtime.occ.settle_context_leases(runtime.confirm_stopped)
            prev_state = _capture_host_state(releases_dir, plugins_dir)
            drain_under_launch_lock(cfg_dir, switch)
            try:
                _run_smoke_checks(plugins_dir, mode=mode)
                _verify_host_state(target_state, releases_dir, plugins_dir)
            except BaseException as smoke_error:
                restoring = False
                try:
                    drain_under_launch_lock(cfg_dir, restore)
                except Exception as exc:
                    reason = "指针恢复失败" if restoring else "二次排空未完成、指针未回退"
                    raise RuntimeError(f"Smoke failed: {smoke_error}; {reason}: {exc}") from exc
                raise
            try:
                trash = _retire_snapshots(releases_dir, prev_state)
            except Exception as exc:
                print(f"Warning: cannot retire snapshots: {exc}", file=sys.stderr)
                trash = []
    except Exception as exc:
        print(f"Release cutover failed: {exc}", file=sys.stderr)
        return 1

    _remove_retired(trash)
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
