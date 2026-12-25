"""Export and verify immutable chmod a-w two-plugin V10 release snapshots."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

from assembly._defaults import HOOK_TIMEOUT_SEC
from contracts.cli.cli_contract import derive_mcp_timeouts
from contracts.policies.guard_policy import GUARD_POLICY_PATH, load_guard_policy
from contracts.policies.model_policy import MODEL_POLICY_PATH, load_model_policy
from contracts.policies.review_policy import REVIEW_POLICY_PATH, load_review_policy
from contracts.primitives.json_strict import dumps_strict, loads_strict
from contracts.primitives.runtime_env import clean_git_env, expand_host_path
from contracts.primitives.schema import check_keys, str_tuple
from vocab import BbxError, parse_commit_oid

BUNDLES = ("bbx-runtime", "bbx-conductor")
RUNTIME_BOXES = ("security_guard", "worktree_occ", "codex_runner", "fact_ledger", "review_engine", "agy_relay")
RUNTIME_MODULES = (
    "__init__.py", "container.py", "bbx_cli.py", "bbx_mcp.py", "bbx_job_host.py", "runtime_hook.py",
    "_defaults.py", "confirmation.py", "codex_project.py", "codex_hook.py",
)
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


def _runtime_mcp_config(src_root: Path, *, from_git: bool) -> dict:
    turn_sec = (_target_policy(src_root).turn_sec if from_git
                else load_model_policy(src_root / MODEL_POLICY_PATH.name).timeouts["turn_sec"])
    _, host_timeout = derive_mcp_timeouts(turn_sec)
    return {
        "mcpServers": {
            "bbx": {
                "command": "python3",
                "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
                "cwd": "${PLUGIN_ROOT}",
                "timeoutSeconds": host_timeout,
            },
        },
    }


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
    env = clean_git_env()
    verify = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{oid}^{{commit}}"],
        capture_output=True, env=env,
        text=True,
    )
    if verify.returncode != 0 or verify.stdout.strip().lower() != oid.lower():
        raise BbxError("release", "COMMIT_NOT_FOUND", f"Commit {oid} does not exist in {repo_root}")
    archive = subprocess.Popen(
        ["git", "-C", str(repo_root), "archive", "--format=tar", oid],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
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
    releases_dir = expand_host_path(releases_dir).resolve()
    releases_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    final_dir = releases_dir / oid
    lock_file = releases_dir / f".build-{oid}.lock"

    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # ISSUE-4: Never unfreeze or delete an existing snapshot directory; validate & reuse idempotently!
        if os.path.lexists(final_dir):
            validate_release_snapshot(final_dir, from_git=from_git)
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
                        f"Refusing to build two-bundle release from legacy post-hoc tree ({relative})",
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
                    dumps_strict(RUNTIME_PLUGIN_JSON, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                (rt_dir / "hooks.json").write_text(
                    dumps_strict(RUNTIME_HOOKS_JSON, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                for name in (MODEL_POLICY_PATH.name, REVIEW_POLICY_PATH.name, GUARD_POLICY_PATH.name):
                    policy = src_root / name
                    if policy.is_symlink() or not policy.is_file():
                        raise BbxError("release", "MISSING_SOURCE_FILE", f"Expected regular {name} in {oid}")
                    shutil.copyfile(policy, rt_dir / name)
                (rt_dir / "mcp_config.json").write_text(
                    dumps_strict(_runtime_mcp_config(src_root, from_git=from_git), indent=2) + "\n", encoding="utf-8"
                )
                _copy_clean_tree(src_root / "vocab", rt_dir / "vocab")
                _copy_clean_tree(src_root / "contracts", rt_dir / "contracts")
                (rt_dir / "boxes" / "__init__.py").write_text('"""Exported runtime boxes."""\n', encoding="utf-8")
                for box in RUNTIME_BOXES:
                    _copy_clean_tree(src_root / "boxes" / box, rt_dir / "boxes" / box)
                (rt_dir / "assembly").mkdir(parents=True, exist_ok=True)
                for mod in RUNTIME_MODULES:
                    if not (src_root / "assembly" / mod).is_file():
                        raise BbxError("release", "MISSING_SOURCE_FILE", f"Missing assembly/{mod} in {oid}")
                    shutil.copyfile(src_root / "assembly" / mod, rt_dir / "assembly" / mod)
                _copy_clean_tree(src_root / "boxes" / "worktree_occ" / "hooks", rt_dir / "hooks")

                bin_bbx = rt_dir / "bin" / "bbx"
                bin_bbx.write_text(CLI_WRAPPER, encoding="utf-8")
                bin_mcp = rt_dir / "bin" / "bbx-mcp"
                bin_mcp.write_text(MCP_WRAPPER, encoding="utf-8")
                # Keep the entry point paired with codex_project.py from the pinned tree.
                manager = src_root / "scripts" / "codex-mode.py"
                if not manager.is_file():
                    raise BbxError("release", "MISSING_SOURCE_FILE", f"Missing scripts/codex-mode.py in {oid}")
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

                _freeze_readonly_recursive(staging_dir, executables)
                validate_release_snapshot(staging_dir, from_git=from_git)
                os.rename(staging_dir, final_dir)
                validate_release_snapshot(final_dir, from_git=from_git)
                return final_dir
            except BaseException:
                if staging_dir.exists():
                    _make_writable_recursive(staging_dir)
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


@dataclass(frozen=True)
class _TargetPolicy:
    turn_sec: float
    release_rule_files: tuple[str, ...]


def _target_policy(runtime: Path) -> _TargetPolicy:
    # Resolve policy modules and their default paths exclusively from the target runtime.
    script = """
import sys
sys.path.insert(0, ".")
from contracts.policies.guard_policy import load_guard_policy
from contracts.policies.model_policy import load_model_policy
from contracts.policies.review_policy import load_review_policy
from contracts.primitives.json_strict import dumps_strict

guard = load_guard_policy()
model = load_model_policy()
load_review_policy()
print(dumps_strict({"turn_sec": model.timeouts["turn_sec"],
                    "release_rule_files": guard.host_confirmation.release_rule_files}))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", script], cwd=runtime, capture_output=True, text=True,
    )
    if result.returncode:
        raise ValueError(f"Target policy validation failed: {result.stderr.strip()}")
    data = check_keys(loads_strict(result.stdout), {"turn_sec", "release_rule_files"}, "target policy")
    turn_sec = data["turn_sec"]
    if type(turn_sec) not in (int, float) or not 0 < turn_sec <= sys.float_info.max:
        raise ValueError("Invalid target policy turn_sec")
    return _TargetPolicy(float(turn_sec), str_tuple(data["release_rule_files"], "release_rule_files"))


def validate_release_snapshot(release_dir: Path, *, rollback: bool = False, from_git: bool = False) -> None:
    root = Path(release_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a real release directory: {root}")
    for relative in RETIRED_POSTHOC_SNAPSHOT_PATHS:
        if os.path.lexists(root / relative):
            raise ValueError(f"Retired post-hoc release entry: {relative}")
    # Only rollback accepts the historical sidecar and its runtime contract.
    entries = tuple(entry.name for entry in root.iterdir())
    legacy = rollback and "bbx-observer" in entries
    bundles = (*BUNDLES, "bbx-observer") if legacy else BUNDLES
    for bundle in bundles:
        bdir = root / bundle
        if bdir.is_symlink() or not bdir.is_dir():
            raise ValueError(f"Missing release bundle directory: {bundle}")

    for name in entries:
        if name not in bundles:
            raise ValueError(f"Unexpected release entry: {name}")

    for dirpath, dirnames, filenames in os.walk(root):
        for entry in (Path(dirpath), *(Path(dirpath) / n for n in dirnames + filenames)):
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"Symlink forbidden inside release snapshot: {entry}")
            if mode & 0o222:
                raise ValueError(f"Writable entry forbidden inside immutable snapshot: {entry}")

    runtime = root / "bbx-runtime"
    guard_path = runtime / GUARD_POLICY_PATH.name
    if not guard_path.is_file():
        raise ValueError(f"Missing release file: {guard_path.relative_to(root)}")
    guard_contract = runtime / "contracts/ports/guard_contract.py"
    if not guard_contract.is_file():
        # Flat contracts have no standalone policy loader. Report incompatible
        # guard settings before rejecting the unsupported layout.
        if (runtime / "contracts/guard_contract.py").is_file():
            load_guard_policy(guard_path)
        raise ValueError(f"Missing release file: {guard_contract.relative_to(root)}")
    for relative in (
        "contracts/policies/guard_policy.py",
        "contracts/policies/model_policy.py", MODEL_POLICY_PATH.name,
        "contracts/ports/review_contract.py", "contracts/policies/review_policy.py", REVIEW_POLICY_PATH.name,
    ):
        if not (runtime / relative).is_file():
            raise ValueError(f"Missing release file: bbx-runtime/{relative}")

    for bundle in bundles[1:]:
        if any((root / bundle).rglob("*.py")):
            raise ValueError(f"{bundle} snapshot must contain zero Python files")
    observer_contract = "bbx-runtime/contracts/ports/observer_contract.py"
    if not legacy and os.path.lexists(root / observer_contract):
        raise ValueError(f"Unexpected release file: {observer_contract}")
    legacy_files = (
        observer_contract, "bbx-observer/plugin.json",
        *(f"bbx-observer/sidecars/bbx_observer/{name}" for name in (
            "sidecar.json", "core.mjs", "main.mjs", "app.js", "styles.css", "index.html",
            "observer_projection.generated.mjs",
        )),
    ) if legacy else ()
    for relative in (
        *legacy_files,
        "bbx-runtime/mcp_config.json", "bbx-runtime/vocab/protocol.py",
        *(f"bbx-runtime/contracts/primitives/{mod}" for mod in (
            "__init__.py", "atomic_io.py", "json_strict.py", "path_rules.py", "schema.py", "runtime_env.py",
            "source_metrics.py",
        )),
        *(f"bbx-runtime/contracts/{mod}" for mod in (
            "__init__.py", "policies/__init__.py", "ports/__init__.py", "cli/__init__.py",
            "ports/lead_contract.py", "ports/ledger_contract.py", "ports/runner_contract.py",
            "ports/worktree_contract.py", "cli/cli_contract.py", "cli/_cli_grammar.py",
            "cli/_cli_options.py", "cli/_cli_mcp.py", "cli/receipt_contract.py",
        )),
        *(f"bbx-runtime/assembly/{mod}" for mod in RUNTIME_MODULES),
        *(f"bbx-runtime/boxes/{box}/__init__.py" for box in RUNTIME_BOXES),
        "bbx-runtime/boxes/review_engine/engine.py",
        "bbx-conductor/agents/bbx-relay.md", "bbx-conductor/prompts/CODEX.md",
    ):
        if not (root / relative).is_file():
            raise ValueError(f"Missing release file: {relative}")

    expected_execs = (
        "bbx-runtime/bin/bbx-codex-mode",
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

    if rollback or from_git:
        expected_rules = set(_target_policy(runtime).release_rule_files)
    else:
        expected_rules = set(load_guard_policy(guard_path).host_confirmation.release_rule_files)
        load_model_policy(runtime / MODEL_POLICY_PATH.name)
        load_review_policy(runtime / REVIEW_POLICY_PATH.name)
    rules_dir = root / "bbx-conductor/rules"
    rules = list(rules_dir.iterdir()) if rules_dir.is_dir() else []
    if {p.name for p in rules} != expected_rules or not all(p.is_file() for p in rules):
        raise ValueError(f"bbx-conductor/rules must contain exactly {sorted(expected_rules)}")
