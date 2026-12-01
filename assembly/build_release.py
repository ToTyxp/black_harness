#!/usr/bin/env python3
"""Export and verify immutable chmod a-w four-bundle V10 release snapshots."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from boxes.security_guard import RELEASE_RULE_FILES
from vocab import parse_commit_oid

BUNDLES = ("bbx-runtime", "bbx-conductor", "bbx-observer", "triage-alerter")
RUNTIME_BOXES = ("security_guard", "worktree_occ", "codex_runner", "fact_ledger")
ALERTER_BOXES = ("fact_ledger", "triage_alerter")

RUNTIME_PLUGIN_JSON = {
    "name": "bbx-runtime",
    "displayName": "BBX Runtime · 无头沙箱工兵底座",
    "version": "10.0.0",
    "description": "BBX V10 无头物理执行铁笼：三级 Git 工作树 OCC、Seatbelt 沙箱验测、回环代理闭锁、常驻 Codex 热池、槽 2 单调安全守卫与追加事实账本。",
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

ALERTER_WRAPPER = """#!/usr/bin/env python3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assembly.alerter_entry import main

if __name__ == "__main__":
    raise SystemExit(main())
"""

RESOLVE_TICKET_WRAPPER = """#!/usr/bin/env python3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from boxes.triage_alerter.resolve_ticket import main

if __name__ == "__main__":
    raise SystemExit(main())
"""


def _copy_clean_tree(src: Path, dst: Path) -> None:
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


def build_release_snapshot(repo_root: Path, releases_dir: Path, target_sha: str) -> Path:
    oid = str(parse_commit_oid(target_sha, phase="release"))
    repo_root = repo_root.resolve()
    releases_dir = releases_dir.expanduser().resolve()
    releases_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    final_dir = releases_dir / oid
    staging_dir = releases_dir / f".staging-{oid}-{os.getpid()}"
    if staging_dir.exists():
        _make_writable_recursive(staging_dir)
        shutil.rmtree(staging_dir)

    executables: set[Path] = set()
    try:
        rt_dir = staging_dir / "bbx-runtime"
        for sub in ("bin", "runtime", "hooks", "boxes"):
            (rt_dir / sub).mkdir(parents=True, exist_ok=True)
        (rt_dir / "plugin.json").write_text(json.dumps(RUNTIME_PLUGIN_JSON, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (rt_dir / "hooks.json").write_text(json.dumps(RUNTIME_HOOKS_JSON, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _copy_clean_tree(repo_root / "vocab", rt_dir / "vocab")
        _copy_clean_tree(repo_root / "contracts", rt_dir / "contracts")
        (rt_dir / "boxes" / "__init__.py").write_text('"""Exported runtime boxes."""\n', encoding="utf-8")
        for box in RUNTIME_BOXES:
            _copy_clean_tree(repo_root / "boxes" / box, rt_dir / "boxes" / box)
        (rt_dir / "assembly").mkdir(parents=True, exist_ok=True)
        for mod in ("__init__.py", "container.py", "bbx_cli.py", "runtime_hook.py"):
            shutil.copyfile(repo_root / "assembly" / mod, rt_dir / "assembly" / mod)
        _copy_clean_tree(repo_root / "boxes" / "worktree_occ" / "hooks", rt_dir / "hooks")

        bin_bbx = rt_dir / "bin" / "bbx"
        bin_bbx.write_text(CLI_WRAPPER, encoding="utf-8")
        compat_bbx = rt_dir / "runtime" / "bbx.py"
        compat_bbx.write_text(CLI_WRAPPER, encoding="utf-8")
        hook_entry = rt_dir / "runtime" / "runtime_hook.py"
        hook_entry.write_text(HOOK_WRAPPER, encoding="utf-8")

        executables.update({
            bin_bbx.resolve(),
            compat_bbx.resolve(),
            hook_entry.resolve(),
            (rt_dir / "hooks" / "pre-commit").resolve(),
            (rt_dir / "hooks" / "commit-msg").resolve(),
            (rt_dir / "boxes" / "worktree_occ" / "hooks" / "pre-commit").resolve(),
            (rt_dir / "boxes" / "worktree_occ" / "hooks" / "commit-msg").resolve(),
            (rt_dir / "boxes" / "worktree_occ" / "step-git.sh").resolve(),
        })

        cd_dir = staging_dir / "bbx-conductor"
        _copy_clean_tree(repo_root / "boxes" / "conductor", cd_dir)

        ob_dir = staging_dir / "bbx-observer"
        _copy_clean_tree(repo_root / "boxes" / "observer_ui", ob_dir)

        ta_dir = staging_dir / "triage-alerter"
        (ta_dir / "boxes").mkdir(parents=True, exist_ok=True)
        (ta_dir / "assembly").mkdir(parents=True, exist_ok=True)
        _copy_clean_tree(repo_root / "vocab", ta_dir / "vocab")
        _copy_clean_tree(repo_root / "contracts", ta_dir / "contracts")
        (ta_dir / "boxes" / "__init__.py").write_text('"""Exported alerter boxes."""\n', encoding="utf-8")
        for box in ALERTER_BOXES:
            _copy_clean_tree(repo_root / "boxes" / box, ta_dir / "boxes" / box)
        shutil.copyfile(repo_root / "assembly" / "__init__.py", ta_dir / "assembly" / "__init__.py")
        shutil.copyfile(repo_root / "assembly" / "alerter_entry.py", ta_dir / "assembly" / "alerter_entry.py")
        alerter_py = ta_dir / "alerter.py"
        alerter_py.write_text(ALERTER_WRAPPER, encoding="utf-8")
        resolve_py = ta_dir / "resolve_ticket.py"
        resolve_py.write_text(RESOLVE_TICKET_WRAPPER, encoding="utf-8")
        executables.update({alerter_py.resolve(), resolve_py.resolve()})

        _freeze_readonly_recursive(staging_dir, executables)
        validate_release_snapshot(staging_dir)

        if final_dir.exists():
            _make_writable_recursive(final_dir)
            shutil.rmtree(final_dir)
        os.replace(staging_dir, final_dir)
        validate_release_snapshot(final_dir)
        return final_dir
    except Exception:
        if staging_dir.exists():
            _make_writable_recursive(staging_dir)
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def validate_release_snapshot(release_dir: Path) -> None:
    root = Path(release_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a real release directory: {root}")
    for bundle in BUNDLES:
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
        raise ValueError("Dormant exp_patrol must not be exported in Stage 1 release snapshot")

    for rel_exec in (
        "bbx-runtime/bin/bbx",
        "bbx-runtime/runtime/bbx.py",
        "bbx-runtime/runtime/runtime_hook.py",
        "bbx-runtime/hooks/pre-commit",
        "bbx-runtime/hooks/commit-msg",
        "triage-alerter/alerter.py",
        "triage-alerter/resolve_ticket.py",
    ):
        target = root / rel_exec
        if not target.is_file() or not (target.stat().st_mode & 0o111):
            raise ValueError(f"Missing or non-executable release entry: {rel_exec}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--releases-dir", type=Path, default=Path("~/.gemini-codex-runs/releases"))
    parser.add_argument("--target-sha", required=True)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)
    if args.verify_only:
        snap = args.releases_dir.expanduser().resolve() / str(parse_commit_oid(args.target_sha, phase="release"))
        validate_release_snapshot(snap)
        print(json.dumps({"ok": True, "snapshot": str(snap)}))
        return 0
    built = build_release_snapshot(args.repo, args.releases_dir, args.target_sha)
    print(json.dumps({"ok": True, "snapshot": str(built)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
