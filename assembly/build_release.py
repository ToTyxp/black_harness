#!/usr/bin/env python3
"""Export and verify immutable chmod a-w three-plugin V10 release snapshots."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from boxes.security_guard import RELEASE_RULE_FILES
from vocab import BbxError, parse_commit_oid

BUNDLES = ("bbx-runtime", "bbx-conductor", "bbx-observer", "bbx-steward")
LEGACY_THREE_BUNDLES = ("bbx-runtime", "bbx-conductor", "bbx-observer")
RUNTIME_BOXES = ("security_guard", "worktree_occ", "codex_runner", "fact_ledger")

RUNTIME_PLUGIN_JSON = {
    "name": "bbx-runtime",
    "displayName": "BBX Runtime · 无头沙箱工兵底座",
    "version": "10.0.0",
    "description": "BBX V10 无头物理执行底座：三级 Git 工作树 OCC、临时检出副本验测、回环代理闭锁、常驻 Codex 热池、槽 2 单调安全守卫与追加事实账本。",
}

RUNTIME_HOOKS_JSON = {
    "bbx-runtime-lifecycle": {
        "PreToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": "python3 -B ./runtime/runtime_hook.py --event PreToolUse",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": "python3 -B ./runtime/runtime_hook.py --event PostToolUse",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "type": "command",
                "command": "python3 -B ./runtime/runtime_hook.py --event Stop",
                "timeout": 10,
            }
        ],
    }
}

RUNTIME_MCP_CONFIG = {
    "mcpServers": {
        "bbx": {
            "command": "python3",
            "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
            "cwd": "${PLUGIN_ROOT}",
            "timeoutSeconds": 960,
        },
    },
}

CLI_WRAPPER = """#!/usr/bin/env python3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assembly.bbx_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
"""

MCP_WRAPPER = CLI_WRAPPER.replace("assembly.bbx_cli", "assembly.bbx_mcp")

HOOK_WRAPPER = """#!/usr/bin/env python3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assembly.runtime_hook import main

if __name__ == "__main__":
    raise SystemExit(main())
"""

STEWARD_WRAPPER = """#!/usr/bin/env python3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assembly.steward_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
"""


def _copy_clean_tree(src: Path, dst: Path) -> None:
    if not src.is_dir():
        raise BbxError("release", "MISSING_SOURCE_DIR", f"Missing required release source directory: {src}")

    def _ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in {"__pycache__", ".DS_Store", ".gitkeep"} or n.endswith((".pyc", ".pyo"))}

    shutil.copytree(src, dst, symlinks=False, ignore=_ignore, dirs_exist_ok=True)


def _make_writable_recursive(target: Path) -> None:
    if not target.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(target, topdown=True):
        os.chmod(dirpath, 0o700)
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                os.chmod(p, 0o600)


def _freeze_readonly_recursive(target: Path, executables: set[Path]) -> None:
    for dirpath, _dirnames, filenames in os.walk(target, topdown=False):
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                raise ValueError(f"Symlink forbidden inside immutable release snapshot: {p}")
            os.chmod(p, 0o555 if p.resolve() in executables else 0o444)
        os.chmod(dirpath, 0o555)


def _extract_git_commit_tree(repo_root: Path, oid: str, dest: Path) -> Path:
    verify = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{oid}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if verify.returncode != 0 or verify.stdout.strip().lower() != oid.lower():
        raise BbxError("release", "COMMIT_NOT_FOUND", f"Commit {oid} does not exist in {repo_root}")
    archive = subprocess.Popen(
        ["git", "-C", str(repo_root), "archive", "--format=tar", oid],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert archive.stdout is not None and archive.stderr is not None
    untar = subprocess.run(["tar", "-xf", "-", "-C", str(dest)], stdin=archive.stdout, capture_output=True)
    archive.stdout.close()
    err = archive.stderr.read().decode("utf-8", "replace").strip()
    archive.stderr.close()
    if archive.wait() != 0 or untar.returncode != 0:
        raise BbxError("release", "GIT_ARCHIVE_FAILED", err or "Failed to extract commit archive")
    if not (dest / "assembly" / "bbx_cli.py").is_file():
        raise BbxError(
            "release",
            "NOT_V10_COMMIT",
            f"Commit {oid} does not contain V10 assembly/bbx_cli.py and cannot be exported as a V10 snapshot",
        )
    return dest


def build_release_snapshot(
    repo_root: Path,
    releases_dir: Path,
    target_sha: str,
    *,
    from_git: bool = False,
) -> Path:
    oid = str(parse_commit_oid(target_sha, phase="release"))
    repo_root = repo_root.resolve()
    releases_dir = releases_dir.expanduser().resolve()
    releases_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    final_dir = releases_dir / oid
    lock_file = releases_dir / f".build-{oid}.lock"

    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # ISSUE-4: Never unfreeze or delete an existing snapshot directory; validate & reuse idempotently!
        if os.path.lexists(final_dir):
            validate_release_snapshot(final_dir)
            return final_dir

        with ExitStack() as stack:
            if from_git:
                extracted = Path(stack.enter_context(TemporaryDirectory(prefix="bbx-git-tree-")))
                src_root = _extract_git_commit_tree(repo_root, oid, extracted)
            else:
                src_root = repo_root

            staging_dir = releases_dir / f".staging-{oid}-{os.getpid()}"
            if staging_dir.exists():
                _make_writable_recursive(staging_dir)
                shutil.rmtree(staging_dir)

            executables: set[Path] = set()
            try:
                rt_dir = staging_dir / "bbx-runtime"
                for sub in ("bin", "runtime", "hooks", "boxes"):
                    (rt_dir / sub).mkdir(parents=True, exist_ok=True)
                (rt_dir / "plugin.json").write_text(
                    json.dumps(RUNTIME_PLUGIN_JSON, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                (rt_dir / "hooks.json").write_text(
                    json.dumps(RUNTIME_HOOKS_JSON, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                (rt_dir / "mcp_config.json").write_text(
                    json.dumps(RUNTIME_MCP_CONFIG, indent=2) + "\n", encoding="utf-8"
                )
                _copy_clean_tree(src_root / "vocab", rt_dir / "vocab")
                _copy_clean_tree(src_root / "contracts", rt_dir / "contracts")
                (rt_dir / "boxes" / "__init__.py").write_text('"""Exported runtime boxes."""\n', encoding="utf-8")
                for box in RUNTIME_BOXES:
                    _copy_clean_tree(src_root / "boxes" / box, rt_dir / "boxes" / box)
                (rt_dir / "assembly").mkdir(parents=True, exist_ok=True)
                for mod in ("__init__.py", "container.py", "bbx_cli.py", "bbx_mcp.py", "runtime_hook.py"):
                    if not (src_root / "assembly" / mod).is_file():
                        raise BbxError("release", "MISSING_SOURCE_FILE", f"Missing assembly/{mod} in {oid}")
                    shutil.copyfile(src_root / "assembly" / mod, rt_dir / "assembly" / mod)
                _copy_clean_tree(src_root / "boxes" / "worktree_occ" / "hooks", rt_dir / "hooks")

                bin_bbx = rt_dir / "bin" / "bbx"
                bin_bbx.write_text(CLI_WRAPPER, encoding="utf-8")
                bin_mcp = rt_dir / "bin" / "bbx-mcp"
                bin_mcp.write_text(MCP_WRAPPER, encoding="utf-8")
                compat_bbx = rt_dir / "runtime" / "bbx.py"
                compat_bbx.write_text(CLI_WRAPPER, encoding="utf-8")
                hook_entry = rt_dir / "runtime" / "runtime_hook.py"
                hook_entry.write_text(HOOK_WRAPPER, encoding="utf-8")

                executables.update({
                    bin_bbx.resolve(),
                    bin_mcp.resolve(),
                    compat_bbx.resolve(),
                    hook_entry.resolve(),
                    (rt_dir / "hooks" / "pre-commit").resolve(),
                    (rt_dir / "hooks" / "commit-msg").resolve(),
                    (rt_dir / "boxes" / "worktree_occ" / "hooks" / "pre-commit").resolve(),
                    (rt_dir / "boxes" / "worktree_occ" / "hooks" / "commit-msg").resolve(),
                    (rt_dir / "boxes" / "worktree_occ" / "step-git.sh").resolve(),
                })

                cd_dir = staging_dir / "bbx-conductor"
                _copy_clean_tree(src_root / "boxes" / "conductor", cd_dir)

                ob_dir = staging_dir / "bbx-observer"
                _copy_clean_tree(src_root / "boxes" / "observer_ui", ob_dir)

                st_dir = staging_dir / "bbx-steward"
                for sub in ("bin", "boxes", "assembly"):
                    (st_dir / sub).mkdir(parents=True, exist_ok=True)
                _copy_clean_tree(src_root / "vocab", st_dir / "vocab")
                _copy_clean_tree(src_root / "contracts", st_dir / "contracts")
                (st_dir / "boxes" / "__init__.py").write_text('"""Exported post-hoc steward boxes."""\n', encoding="utf-8")
                for st_box in ("fact_ledger", "posthoc_steward", "arch_atlas"):
                    _copy_clean_tree(src_root / "boxes" / st_box, st_dir / "boxes" / st_box)
                for st_mod in ("__init__.py", "steward_cli.py"):
                    if not (src_root / "assembly" / st_mod).is_file():
                        raise BbxError("release", "MISSING_SOURCE_FILE", f"Missing assembly/{st_mod} in {oid}")
                    shutil.copyfile(src_root / "assembly" / st_mod, st_dir / "assembly" / st_mod)
                bin_steward = st_dir / "bin" / "bbx-steward"
                bin_steward.write_text(STEWARD_WRAPPER, encoding="utf-8")
                executables.add(bin_steward.resolve())

                _freeze_readonly_recursive(staging_dir, executables)
                validate_release_snapshot(staging_dir)
                os.rename(staging_dir, final_dir)
                validate_release_snapshot(final_dir)
                return final_dir
            except BaseException:
                if staging_dir.exists():
                    _make_writable_recursive(staging_dir)
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def validate_release_snapshot(release_dir: Path, *, allow_legacy_three_bundle: bool = False) -> None:
    root = Path(release_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a real release directory: {root}")
    has_steward = (root / "bbx-steward").exists()
    required_bundles = LEGACY_THREE_BUNDLES if (allow_legacy_three_bundle and not has_steward) else BUNDLES
    for bundle in required_bundles:
        bdir = root / bundle
        if bdir.is_symlink() or not bdir.is_dir():
            raise ValueError(f"Missing release bundle directory: {bundle}")

    for dirpath, dirnames, filenames in os.walk(root):
        for entry in (Path(dirpath), *(Path(dirpath) / n for n in dirnames + filenames)):
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"Symlink forbidden inside release snapshot: {entry}")
            if mode & 0o222:
                raise ValueError(f"Writable entry forbidden inside immutable snapshot: {entry}")

    conductor = root / "bbx-conductor"
    if list(conductor.rglob("*.py")):
        raise ValueError("bbx-conductor snapshot must contain zero Python files")
    rules_dir = conductor / "rules"
    expected_rules = set(RELEASE_RULE_FILES)
    if not rules_dir.is_dir() or {p.name for p in rules_dir.iterdir()} != expected_rules:
        raise ValueError(f"bbx-conductor/rules must contain exactly {sorted(expected_rules)}")

    if list(root.rglob("*exp_patrol*")):
        raise ValueError("Dormant exp_patrol must not be exported in release snapshot")

    expected_execs = [
        "bbx-runtime/bin/bbx",
        "bbx-runtime/runtime/bbx.py",
        "bbx-runtime/runtime/runtime_hook.py",
        "bbx-runtime/hooks/pre-commit",
        "bbx-runtime/hooks/commit-msg",
    ]
    if "bbx-steward" in required_bundles:
        expected_execs.append("bbx-steward/bin/bbx-steward")
    if not allow_legacy_three_bundle:
        expected_execs.append("bbx-runtime/bin/bbx-mcp")
        for relative in ("bbx-runtime/mcp_config.json", "bbx-runtime/assembly/bbx_mcp.py"):
            if not (root / relative).is_file():
                raise ValueError(f"Missing release file: {relative}")
    for rel_exec in expected_execs:
        target = root / rel_exec
        if not target.is_file() or not (target.stat().st_mode & 0o111):
            raise ValueError(f"Missing or non-executable release entry: {rel_exec}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--releases-dir", type=Path, default=Path("~/.gemini-codex-runs/releases"))
    parser.add_argument("--target-sha", required=True)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--from-worktree", action="store_true", help="copy from working tree instead of git archive")
    args = parser.parse_args(argv)
    try:
        if args.verify_only:
            snap = args.releases_dir.expanduser().resolve() / str(parse_commit_oid(args.target_sha, phase="release"))
            validate_release_snapshot(snap)
            print(json.dumps({"ok": True, "snapshot": str(snap)}))
            return 0
        built = build_release_snapshot(
            args.repo,
            args.releases_dir,
            args.target_sha,
            from_git=not args.from_worktree,
        )
        print(json.dumps({"ok": True, "snapshot": str(built)}))
        return 0
    except (BbxError, ValueError, OSError) as exc:
        print(f"build_release error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
