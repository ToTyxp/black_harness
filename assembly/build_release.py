"""Export and verify immutable chmod a-w two-plugin V10 release snapshots."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile

from assembly._defaults import HOOK_TIMEOUT_SEC
from boxes.review_engine.engine import REVIEW_PROMPT_ASSETS
from contracts.cli.cli_contract import derive_mcp_timeouts
from contracts.policies.guard_policy import GUARD_POLICY_PATH, load_guard_policy
from contracts.policies.model_policy import MODEL_POLICY_PATH, load_model_policy
from contracts.policies.review_policy import REVIEW_POLICY_PATH, load_review_policy
from contracts.primitives.json_strict import dumps_strict, loads_strict
from contracts.primitives.runtime_env import clean_git_env, expand_host_path, resolve_canonical_path
from contracts.primitives.schema import check_keys, str_tuple
from vocab import BbxError, parse_commit_oid

BUNDLES = ("bbx-runtime", "bbx-conductor")
RUNTIME_BOXES = ("security_guard", "worktree_occ", "codex_runner", "fact_ledger", "review_engine", "agy_relay")
RUNTIME_MODULES = (
    "__init__.py", "container.py", "bbx_cli.py", "bbx_mcp.py", "bbx_job_host.py", "runtime_hook.py",
    "_defaults.py", "confirmation.py", "codex_project.py", "codex_hook.py", "egress.py",
)
RUNTIME_EXECUTABLES = (
    "bin/bbx-codex-mode", "bin/bbx", "bin/bbx-mcp", "runtime/runtime_hook.py",
    *(f"{directory}/{hook}" for directory in ("hooks", "boxes/worktree_occ/hooks")
      for hook in ("pre-commit", "commit-msg")),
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
_HOOK_IMPORT = """try:
    from assembly.runtime_hook import main
except Exception:
    if sys.argv[1:] not in (["--event", "PreToolUse"], ["--event=PreToolUse"]):
        raise
    deny = '{"decision":"deny","reason":"HOOK_FAIL_CLOSED: runtime import failed"}'
    {emit}
    raise SystemExit(0)"""
HOOK_WRAPPER = CLI_WRAPPER.replace("from assembly.bbx_cli import main", _HOOK_IMPORT.replace(
    "{emit}", "from assembly.egress import emit_hook_json\n    emit_hook_json(deny, ensure_ascii=True)",
))
# Only targets predating egress need a standalone bootstrap denial.
_LEGACY_HOOK_WRAPPER = CLI_WRAPPER.replace("from assembly.bbx_cli import main", _HOOK_IMPORT.replace(
    "{emit}", 'import os\n    os.write(1, (deny + "\\n").encode("ascii"))',
))


def _runtime_modules(root: Path, *, use_target: bool) -> tuple[str, ...]:
    if not use_target or os.path.lexists(root / "assembly/egress.py"):
        return RUNTIME_MODULES
    # A damaged current snapshot must not qualify as a pre-egress tree on reuse.
    for entry in (root / "assembly/bbx_cli.py", root / "runtime/runtime_hook.py"):
        if entry.is_file() and b"egress" in entry.read_bytes():
            return RUNTIME_MODULES
    return tuple(mod for mod in RUNTIME_MODULES if mod != "egress.py")


def _runtime_mcp_config(host_timeout: int) -> dict:
    return {
        "mcpServers": {
            "bbx": {
                "command": "python3",
                # Inherit the host workspace. Only the executable lives in the plugin.
                "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
                "timeoutSeconds": host_timeout,
            },
        },
    }


def _ignore_release_entries(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in {"__pycache__", ".DS_Store", ".gitkeep"} or n.endswith((".pyc", ".pyo"))}


def _copy_clean_tree(src: Path, dst: Path) -> None:
    if not src.is_dir():
        raise BbxError("release", "MISSING_SOURCE_DIR", f"Missing required release source directory: {src}")
    shutil.copytree(src, dst, symlinks=False, ignore=_ignore_release_entries, dirs_exist_ok=True)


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


@contextmanager
def _pipeline_process(argv: list[str], **options):
    with subprocess.Popen(argv, **options) as child:
        try:
            yield child
        except BaseException:
            child.kill()
            raise


def _extract_archive(repo_root: Path, oid: str, dest: Path, env: dict[str, str]) -> None:
    # Neither producer nor consumer may block on diagnostics while the tar stream is live.
    with TemporaryFile() as git_errors, TemporaryFile() as tar_errors:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer, _pipeline_process(
            ["git", "-C", str(repo_root), "archive", "--format=tar", oid],
            stdout=writer, stderr=git_errors, env=env,
        ) as archive:
            writer.close()
            with _pipeline_process(
                ["tar", "-xf", "-", "-C", str(dest)], stdin=reader,
                stdout=subprocess.DEVNULL, stderr=tar_errors,
            ) as untar:
                # An early tar exit must leave no reader in the parent.
                reader.close()
                tar_status = untar.wait()
                git_status = archive.wait()
        if git_status or tar_status:
            git_errors.seek(0)
            tar_errors.seek(0)
            raise BbxError(
                "release", "GIT_ARCHIVE_FAILED",
                f"git archive rc={git_status}, tar rc={tar_status}\n"
                f"git archive stderr: {git_errors.read().decode('utf-8', 'replace')}\n"
                f"tar stderr: {tar_errors.read().decode('utf-8', 'replace')}",
            )


def _extract_git_commit_tree(repo_root: Path, oid: str, dest: Path) -> Path:
    env = clean_git_env()
    try:
        resolved = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{oid}^{{commit}}"],
            stderr=subprocess.DEVNULL, env=env, text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise BbxError("release", "COMMIT_NOT_FOUND", f"Commit {oid} does not exist in {repo_root}") from exc
    if resolved.strip().lower() != oid.lower():
        raise BbxError("release", "COMMIT_NOT_FOUND", f"Commit {oid} does not exist in {repo_root}")
    _extract_archive(repo_root, oid, dest, env)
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
    rollback: bool = False,
) -> Path:
    oid = str(parse_commit_oid(target_sha, phase="release"))
    repo_root = resolve_canonical_path(repo_root)
    releases_dir = expand_host_path(releases_dir).resolve()
    releases_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    final_dir = releases_dir / oid
    lock_file = releases_dir / f".build-{oid}.lock"

    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # ISSUE-4: Never unfreeze or delete an existing snapshot directory; validate & reuse idempotently!
        if os.path.lexists(final_dir):
            validate_release_snapshot(final_dir, rollback=rollback, from_git=from_git)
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
                policy = _release_policy(src_root, use_target=from_git or rollback)
                (rt_dir / "mcp_config.json").write_text(
                    dumps_strict(_runtime_mcp_config(policy.host_timeout), indent=2) + "\n", encoding="utf-8"
                )
                _copy_clean_tree(src_root / "vocab", rt_dir / "vocab")
                _copy_clean_tree(src_root / "contracts", rt_dir / "contracts")
                (rt_dir / "boxes" / "__init__.py").write_text('"""Exported runtime boxes."""\n', encoding="utf-8")
                for box in RUNTIME_BOXES:
                    _copy_clean_tree(src_root / "boxes" / box, rt_dir / "boxes" / box)
                (rt_dir / "assembly").mkdir(parents=True, exist_ok=True)
                modules = _runtime_modules(src_root, use_target=from_git or rollback)
                for mod in modules:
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
                hook_entry = rt_dir / "runtime" / "runtime_hook.py"
                wrapper = HOOK_WRAPPER if "egress.py" in modules else _LEGACY_HOOK_WRAPPER
                hook_entry.write_text(wrapper, encoding="utf-8")
                executables = {(rt_dir / relative).resolve() for relative in RUNTIME_EXECUTABLES}

                cd_dir = staging_dir / "bbx-conductor"
                _copy_clean_tree(src_root / "boxes" / "conductor", cd_dir)

                _freeze_readonly_recursive(staging_dir, executables)
                validate_release_snapshot(staging_dir, rollback=rollback, from_git=from_git)
                os.rename(staging_dir, final_dir)
                validate_release_snapshot(final_dir, rollback=rollback, from_git=from_git)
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
    host_timeout: int
    release_rule_files: tuple[str, ...]
    has_worker_context: bool


def _release_policy(root: Path, *, use_target: bool) -> _TargetPolicy:
    if use_target:
        return _target_policy(root)
    guard = load_guard_policy(root / GUARD_POLICY_PATH.name)
    model = load_model_policy(root / MODEL_POLICY_PATH.name)
    review = load_review_policy(root / REVIEW_POLICY_PATH.name)
    _, timeout = derive_mcp_timeouts(
        model.max_turn_sec, worker_turn_sec=model.max_worker_turn_sec, worker_context=model.worker_context,
        gate_policy=review.preflight.gate_execution,
        catalog_sec=model.timeouts["model_catalog_sec"], detach_sec=model.timeouts["detach_sec"],
    )
    return _TargetPolicy(timeout, guard.host_confirmation.release_rule_files, True)


def _probe_runtime(runtime: Path, script: str) -> str:
    prelude = """
import sys
sys.path.insert(0, ".")
from vocab.protocol import ARCHIVE_SUBDIR, WORKSPACE_ID_FILE
"""
    with TemporaryFile() as output, TemporaryFile() as errors:
        fd = output.fileno()
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", prelude + script, str(fd)], cwd=runtime,
            pass_fds=(fd,), stdout=subprocess.DEVNULL, stderr=errors,
        )
        if result.returncode:
            errors.seek(0)
            detail = errors.read().decode("utf-8", "replace").strip()
            raise ValueError(f"Target policy validation failed: {detail}")
        output.seek(0)
        return output.read().decode("utf-8")


def _target_policy(runtime: Path) -> _TargetPolicy:
    # Resolve policy modules and their default paths exclusively from the target runtime.
    script = """
from contracts.policies.guard_policy import load_guard_policy
from contracts.policies.model_policy import load_model_policy
from contracts.policies.review_policy import load_review_policy
from contracts.primitives.json_strict import dumps_strict

guard = load_guard_policy()
model = load_model_policy()
load_review_policy()
if hasattr(model, "max_turn_sec"):
    from contracts.cli.cli_contract import MCP_HOST_TIMEOUT_SEC
    timeout = {"host_timeout": MCP_HOST_TIMEOUT_SEC}
else:
    timeout = {"turn_sec": model.timeouts["turn_sec"]}
with open(int(sys.argv[1]), "w", encoding="utf-8") as output:
    output.write(dumps_strict({**timeout, "has_worker_context": hasattr(model, "worker_context"),
                               "release_rule_files": guard.host_confirmation.release_rule_files}))
"""
    data = loads_strict(_probe_runtime(runtime, script))
    key = "host_timeout" if "host_timeout" in data else "turn_sec"
    check_keys(data, {key, "release_rule_files", "has_worker_context"}, "target policy")
    if type(data["has_worker_context"]) is not bool:
        raise ValueError("Invalid target worker context capability")
    timeout = data[key]
    if key == "turn_sec":
        _, timeout = derive_mcp_timeouts(timeout, worker_context=None, gate_policy=None)
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("Invalid target host timeout")
    return _TargetPolicy(timeout, str_tuple(data["release_rule_files"], "release_rule_files"),
                         data["has_worker_context"])


def _release_json_object(path: Path) -> dict:
    relative = f"{path.parent.name}/{path.name}"
    if not path.is_file():
        raise ValueError(f"Missing release file: {relative}")
    try:
        data = loads_strict(path.read_bytes())
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid {relative}: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError(f"Invalid {relative}: expected a non-empty JSON object")
    return data


def _validate_mcp_config(runtime: Path, timeout: int) -> None:
    config = _release_json_object(runtime / "mcp_config.json")
    # JSON numeric equality alone also accepts an integral float.
    if config != _runtime_mcp_config(timeout) or type(config["mcpServers"]["bbx"]["timeoutSeconds"]) is not int:
        raise ValueError(f"Invalid bbx-runtime/mcp_config.json: expected bbx launch command, args and timeoutSeconds={timeout}")


def _conductor_assets(*, require_scout: bool) -> set[str]:
    assets = {
        "plugin.json", "agents/bbx-relay.md", "agents/bbx-squad-lead.md", "agents/bbx-deputy-lead.md",
        "skills/bbx-plan-max/SKILL.md", "prompts/CODEX.md", "prompts/PLAN_AUDIT_PROMPT.md",
    }
    if require_scout:
        assets.add("agents/bbx-scout.md")
    assets.update(f"prompts/{name}" for name in REVIEW_PROMPT_ASSETS)
    return assets


def _validate_conductor(root: Path, policy: _TargetPolicy, *, rollback: bool) -> None:
    conductor = root / "bbx-conductor"
    require_scout = not rollback or policy.has_worker_context
    assets = _conductor_assets(require_scout=require_scout)
    for relative in sorted(assets):
        if not (conductor / relative).is_file():
            raise ValueError(f"Missing release file: bbx-conductor/{relative}")
    expected_rules = set(policy.release_rule_files)
    rules_dir = conductor / "rules"
    rules = list(rules_dir.iterdir()) if rules_dir.is_dir() else []
    if {p.name for p in rules} != expected_rules or not all(p.is_file() for p in rules):
        raise ValueError(f"bbx-conductor/rules must contain exactly {sorted(expected_rules)}")
    if len(expected_rules) < 3:
        raise ValueError("Incomplete bbx-conductor/rules: expected at least 3 policy rules")


def validate_release_snapshot(release_dir: Path, *, rollback: bool = False, from_git: bool = False) -> None:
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

    for name in os.listdir(root):
        if name not in BUNDLES:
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
    for relative in (
        "contracts/ports/guard_contract.py", "contracts/policies/guard_policy.py",
        "contracts/policies/model_policy.py", MODEL_POLICY_PATH.name,
        "contracts/ports/review_contract.py", "contracts/policies/review_policy.py", REVIEW_POLICY_PATH.name,
    ):
        if not (runtime / relative).is_file():
            raise ValueError(f"Missing release file: bbx-runtime/{relative}")

    for bundle in BUNDLES[1:]:
        if any((root / bundle).rglob("*.py")):
            raise ValueError(f"{bundle} snapshot must contain zero Python files")
    observer_contract = "bbx-runtime/contracts/ports/observer_contract.py"
    if os.path.lexists(root / observer_contract):
        raise ValueError(f"Unexpected release file: {observer_contract}")
    for relative in (
        "bbx-runtime/mcp_config.json",
        "bbx-runtime/vocab/__init__.py", "bbx-runtime/vocab/protocol.py", "bbx-runtime/boxes/__init__.py",
        *(f"bbx-runtime/contracts/primitives/{mod}" for mod in (
            "__init__.py", "atomic_io.py", "json_strict.py", "path_rules.py", "schema.py", "runtime_env.py",
            "source_metrics.py", "text_budget.py",
            *(("batch_edits.py",) if not rollback else ()),
        )),
        *(f"bbx-runtime/contracts/{mod}" for mod in (
            "__init__.py", "policies/__init__.py", "ports/__init__.py", "cli/__init__.py",
            "ports/lead_contract.py", "ports/ledger_contract.py", "ports/runner_contract.py",
            "ports/worktree_contract.py", "cli/cli_contract.py", "cli/_cli_grammar.py",
            "cli/_cli_options.py", "cli/_cli_mcp.py", "cli/receipt_contract.py",
        )),
        *(f"bbx-runtime/assembly/{mod}" for mod in _runtime_modules(runtime, use_target=rollback or from_git)),
        *(f"bbx-runtime/boxes/{box}/__init__.py" for box in RUNTIME_BOXES),
        "bbx-runtime/boxes/review_engine/engine.py",
    ):
        if not (root / relative).is_file():
            raise ValueError(f"Missing release file: {relative}")

    for bundle in BUNDLES:
        _release_json_object(root / bundle / "plugin.json")
        hooks = root / bundle / "hooks.json"
        if bundle == "bbx-runtime" or hooks.exists():
            _release_json_object(hooks)

    for relative in RUNTIME_EXECUTABLES:
        target = runtime / relative
        if not target.is_file() or not (target.stat().st_mode & 0o111):
            raise ValueError(f"Missing or non-executable release entry: bbx-runtime/{relative}")

    if not (rollback or from_git):
        _probe_runtime(runtime, "")
    policy = _release_policy(runtime, use_target=rollback or from_git)
    _validate_mcp_config(runtime, policy.host_timeout)
    _validate_conductor(root, policy, rollback=rollback)
