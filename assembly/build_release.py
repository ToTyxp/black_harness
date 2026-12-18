"""Export and verify immutable chmod a-w three-plugin V10 release snapshots."""

from __future__ import annotations

from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

from assembly._defaults import HOOK_TIMEOUT_SEC
from assembly.bbx_mcp import _read_contract_version
from boxes.security_guard import RELEASE_RULE_FILES
from contracts.cli_contract import MCP_HOST_TIMEOUT_SEC
from contracts.guard_contract import GUARD_POLICY_PATH, load_guard_policy
from contracts.model_policy import MODEL_POLICY_PATH, load_model_policy
from contracts.review_contract import REVIEW_POLICY_PATH, load_review_policy
from vocab import BbxError, parse_commit_oid

BUNDLES = ("bbx-runtime", "bbx-conductor", "bbx-observer")
RUNTIME_BOXES = ("security_guard", "worktree_occ", "codex_runner", "fact_ledger", "review_engine")
RETIRED_POSTHOC_SOURCE_PATHS = (
    "boxes/posthoc_steward", "boxes/arch_atlas", "contracts/atlas_contract.py", "assembly/steward_cli.py",
)
RETIRED_POSTHOC_SNAPSHOT_PATHS = ("bbx-steward", "bbx-runtime/contracts/atlas_contract.py")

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
                        "timeout": HOOK_TIMEOUT_SEC,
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
                        "timeout": HOOK_TIMEOUT_SEC,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "type": "command",
                "command": "python3 -B ./runtime/runtime_hook.py --event Stop",
                "timeout": HOOK_TIMEOUT_SEC,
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
            "timeoutSeconds": MCP_HOST_TIMEOUT_SEC,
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
HOOK_WRAPPER = CLI_WRAPPER.replace("assembly.bbx_cli", "assembly.runtime_hook")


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

            for relative in RETIRED_POSTHOC_SOURCE_PATHS:
                if os.path.lexists(src_root / relative):
                    raise BbxError(
                        "release",
                        "LEGACY_POSTHOC_SOURCE",
                        f"Refusing to build three-bundle release from legacy post-hoc tree ({relative})",
                    )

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
                for name in (MODEL_POLICY_PATH.name, REVIEW_POLICY_PATH.name, GUARD_POLICY_PATH.name):
                    policy = src_root / name
                    if policy.is_symlink() or not policy.is_file():
                        raise BbxError("release", "MISSING_SOURCE_FILE", f"Expected regular {name} in {oid}")
                    shutil.copyfile(policy, rt_dir / name)
                _copy_clean_tree(src_root / "vocab", rt_dir / "vocab")
                _copy_clean_tree(src_root / "contracts", rt_dir / "contracts")
                (rt_dir / "boxes" / "__init__.py").write_text('"""Exported runtime boxes."""\n', encoding="utf-8")
                for box in RUNTIME_BOXES:
                    _copy_clean_tree(src_root / "boxes" / box, rt_dir / "boxes" / box)
                if (src_root / "boxes/agy_relay").is_dir():
                    _copy_clean_tree(src_root / "boxes/agy_relay", rt_dir / "boxes/agy_relay")
                (rt_dir / "assembly").mkdir(parents=True, exist_ok=True)
                for mod in ("__init__.py", "container.py", "bbx_cli.py", "bbx_mcp.py", "bbx_job_host.py",
                            "runtime_hook.py"):
                    if not (src_root / "assembly" / mod).is_file():
                        raise BbxError("release", "MISSING_SOURCE_FILE", f"Missing assembly/{mod} in {oid}")
                    shutil.copyfile(src_root / "assembly" / mod, rt_dir / "assembly" / mod)
                # Historical V10 trees can carry defaults inline.
                defaults = src_root / "assembly" / "_defaults.py"
                if defaults.is_file():
                    shutil.copyfile(defaults, rt_dir / "assembly" / defaults.name)
                for name in ("confirmation.py", "codex_project.py", "codex_hook.py"):
                    source = src_root / "assembly" / name
                    if source.is_file():
                        shutil.copyfile(source, rt_dir / "assembly" / name)
                _copy_clean_tree(src_root / "boxes" / "worktree_occ" / "hooks", rt_dir / "hooks")

                bin_bbx = rt_dir / "bin" / "bbx"
                bin_bbx.write_text(CLI_WRAPPER, encoding="utf-8")
                bin_mcp = rt_dir / "bin" / "bbx-mcp"
                bin_mcp.write_text(MCP_WRAPPER, encoding="utf-8")
                manager = src_root / "scripts" / "codex-mode.py"
                if manager.is_file():
                    installed = rt_dir / "bin" / "bbx-codex-mode"
                    shutil.copyfile(manager, installed)
                    executables.add(installed.resolve())
                hook_entry = rt_dir / "runtime" / "runtime_hook.py"
                hook_entry.write_text(HOOK_WRAPPER, encoding="utf-8")

                executables.update({
                    bin_bbx.resolve(),
                    bin_mcp.resolve(),
                    hook_entry.resolve(),
                    (rt_dir / "hooks" / "pre-commit").resolve(),
                    (rt_dir / "hooks" / "commit-msg").resolve(),
                    (rt_dir / "boxes" / "worktree_occ" / "hooks" / "pre-commit").resolve(),
                    (rt_dir / "boxes" / "worktree_occ" / "hooks" / "commit-msg").resolve(),
                })

                cd_dir = staging_dir / "bbx-conductor"
                _copy_clean_tree(src_root / "boxes" / "conductor", cd_dir)

                ob_dir = staging_dir / "bbx-observer"
                _copy_clean_tree(src_root / "boxes" / "observer_ui", ob_dir)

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


def _historical_guard_rules(runtime: Path) -> set[str]:
    # Resolve sibling imports without running contracts/__init__.py and its CLI imports.
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c",
         "import json, sys, types; from pathlib import Path; "
         "sys.path.insert(0, sys.argv[1]); "
         "contracts = types.ModuleType('contracts'); "
         "contracts.__path__ = [str(Path(sys.argv[1]) / 'contracts')]; "
         "sys.modules['contracts'] = contracts; "
         "from contracts.guard_contract import load_guard_policy; "
         "print(json.dumps(load_guard_policy().host_confirmation.release_rule_files))",
         str(runtime.resolve())],
        capture_output=True, text=True,
    )
    if result.returncode:
        raise ValueError(f"Invalid historical guard-policy.json: {result.stderr.strip()}")
    return set(json.loads(result.stdout))


def validate_release_snapshot(release_dir: Path, *, rollback: bool = False) -> None:
    root = Path(release_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a real release directory: {root}")
    for relative in RETIRED_POSTHOC_SNAPSHOT_PATHS:
        if os.path.lexists(root / relative):
            raise ValueError(f"Retired post-hoc release entry: {relative}")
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

    runtime = root / "bbx-runtime"
    version = _read_contract_version(runtime / "bin/bbx")
    historical = rollback and version is not None and version.startswith(("10.", "11."))
    guard_contract = runtime / "contracts/guard_contract.py"
    guard_policy = runtime / GUARD_POLICY_PATH.name
    if not guard_contract.is_file():
        raise ValueError(f"Missing release file: {guard_contract.relative_to(root)}")
    # Only a rollback to a contract predating the policy may omit it.
    if rollback and not guard_policy.exists():
        source = guard_contract.read_text(encoding="utf-8")
        if "GUARD_POLICY_VERSION" in source or "load_guard_policy" in source:
            raise ValueError(f"Missing release file: {guard_policy.relative_to(root)}")
        expected_rules = set(RELEASE_RULE_FILES)
    else:
        if not guard_policy.is_file():
            raise ValueError(f"Missing release file: {guard_policy.relative_to(root)}")
        if historical:
            expected_rules = _historical_guard_rules(runtime)
        else:
            expected_rules = set(load_guard_policy(guard_policy).host_confirmation.release_rule_files)

    for bundle in ("bbx-conductor", "bbx-observer"):
        # Historical observer snapshots may include a Python query helper.
        if rollback and bundle == "bbx-observer":
            continue
        if any((root / bundle).rglob("*.py")):
            raise ValueError(f"{bundle} snapshot must contain zero Python files")
    rules_dir = root / "bbx-conductor/rules"
    rules = list(rules_dir.iterdir()) if rules_dir.is_dir() else []
    if {p.name for p in rules} != expected_rules or not all(p.is_file() for p in rules):
        raise ValueError(f"bbx-conductor/rules must contain exactly {sorted(expected_rules)}")

    for relative in ("bbx-runtime/mcp_config.json", "bbx-runtime/assembly/bbx_mcp.py"):
        if not (root / relative).is_file():
            raise ValueError(f"Missing release file: {relative}")

    # Only a historical V10 CLI may be rolled back without a detached job host.
    if not (rollback and version and version.startswith("10.")):
        if not (runtime / "assembly/bbx_job_host.py").is_file():
            raise ValueError("Missing release file: bbx-runtime/assembly/bbx_job_host.py")
    # Pre-policy V10 snapshots contain neither file. A partial pair is always invalid.
    contract = runtime / "contracts/model_policy.py"
    policy = runtime / MODEL_POLICY_PATH.name
    if not rollback or contract.exists() or policy.exists():
        for entry in (contract, policy):
            if not entry.is_file():
                raise ValueError(f"Missing release file: {entry.relative_to(root)}")
        if historical:
            # Historical model policies use the validator bundled with the immutable snapshot.
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-S", "-c",
                 "import runpy, sys; from pathlib import Path; "
                 "runpy.run_path(sys.argv[1])['load_model_policy'](Path(sys.argv[2]))",
                 str(contract), str(policy)],
                capture_output=True, text=True,
            )
            if result.returncode:
                raise ValueError(f"Invalid historical model-policy.json: {result.stderr.strip()}")
        else:
            load_model_policy(policy)

    review_contract = runtime / "contracts/review_contract.py"
    review_policy = runtime / REVIEW_POLICY_PATH.name
    engine = runtime / "boxes/review_engine"
    # Historical releases predate the entire review package.
    if not rollback or review_contract.exists() or review_policy.exists() or engine.exists():
        for entry in (review_contract, review_policy, engine / "__init__.py", engine / "engine.py"):
            if not entry.is_file():
                raise ValueError(f"Missing release file: {entry.relative_to(root)}")
        load_review_policy(review_policy)

    if (root / "bbx-runtime/bin/bbx-codex-mode").is_file():
        for relative in ("bbx-runtime/assembly/codex_hook.py", "bbx-runtime/assembly/codex_project.py",
                         "bbx-runtime/assembly/confirmation.py", "bbx-runtime/boxes/agy_relay/__init__.py",
                         "bbx-conductor/agents/bbx-relay.md", "bbx-conductor/prompts/CODEX.md"):
            if not (root / relative).is_file():
                raise ValueError(f"Missing Codex release file: {relative}")

    expected_execs = (
        "bbx-runtime/bin/bbx",
        "bbx-runtime/bin/bbx-mcp",
        "bbx-runtime/runtime/runtime_hook.py",
        "bbx-runtime/hooks/pre-commit",
        "bbx-runtime/hooks/commit-msg",
    )
    for rel_exec in expected_execs:
        target = root / rel_exec
        if not target.is_file() or not (target.stat().st_mode & 0o111):
            raise ValueError(f"Missing or non-executable release entry: {rel_exec}")
