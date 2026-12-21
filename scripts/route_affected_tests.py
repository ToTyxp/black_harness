#!/usr/bin/env python3
"""Select and run the test tier for the current Git changes."""

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .checks._common import COMMIT_SHA_RE
else:
    from checks._common import COMMIT_SHA_RE


ROOT = Path(__file__).resolve().parents[1]
TEST_DIRECTORIES = ("tests/contracts", "tests/assembly")
RELEASE_SMOKE_MODULES = (
    "tests.assembly.test_assembly_release",
    "tests.assembly.test_assembly_publish_from_git",
    "tests.assembly.test_assembly_mcp_snapshot",
    "tests.assembly.test_v10_assembly_smoke",
)
CORE_EXCLUDE_MODULES = RELEASE_SMOKE_MODULES
RELEASE_INPUTS = {
    "model-policy.json",
    "contracts/policies/model_policy.py",
    "guard-policy.json",
    "contracts/ports/guard_contract.py", "contracts/policies/guard_policy.py",
    "review-policy.json",
    "contracts/ports/review_contract.py", "contracts/policies/review_policy.py",
    "vocab/protocol.py", "contracts/primitives/runtime_env.py",
    "contracts/cli/receipt_contract.py",
    "assembly/build_release.py",
    "assembly/bbx_mcp.py",
    "assembly/runtime_hook.py",
    "assembly/bbx_cli.py",
    "assembly/bbx_job_host.py",
    "boxes/conductor/plugin.json",
    "boxes/security_guard/defaults.py",
    "scripts/publish-release.sh",
    "repo-layout.json",
}
SHARED_FIXTURES = {
    "tests/assembly/__init__.py",
    "tests/assembly/_assembly_test_base.py",
    "tests/assembly/fixtures.py",
    "tests/assembly/fake_codex_server.py",
    "tests/contracts/__init__.py",
    "tests/contracts/_occ_test_base.py",
    "tests/contracts/_codex_runner_test_base.py",
}
DOC_FILES = {"AGENTS.md", "README.md", "CLAUDE.md", "TODO.md", "IDEAS.md", "LEARNINGS.md"}
DOC_PREFIXES = (".agents/notes/", "docs/")
ARCHIVED_NOTES = ".agents/notes/archived"
HISTORY_FILES = {ARCHIVED_NOTES, "scripts/checks/docs_history.py"}
CORE_FILES = {"Makefile", "doc-budgets.json"}
CORE_PREFIXES = ("vocab/", "contracts/", "assembly/", "scripts/", "tests/")
# The handoff scenarios exercise both execution boxes and their ledger consumers.
HANDOFF_ASSEMBLY = ("test_handoff_integrity_scenarios",)
OBSERVER_TEST = "tests/assembly/test_observer_subproject.py"
CORE_ASSEMBLY = (
    *HANDOFF_ASSEMBLY,
    "test_assembly_batch_smoke", "test_assembly_blocked_recovery", "test_assembly_branch_delivery",
    "test_assembly_branch_protection", "test_assembly_branch_review", "test_assembly_handoff",
    "test_assembly_hooks_and_observer", "test_assembly_observer_ledger", "test_bbx_mcp",
    "test_codex_confirmation", "test_lead", "test_codex_hook", "test_codex_mode_install",
    "test_phase2_deputy_scenarios", "test_primitives_ssot",
    "test_wave1a_budget_ledger_scenarios", "test_wave1a_occ_scenarios",
    "test_wave1b_async_scenarios", "test_wave1c_guard_scenarios", "test_wave_a_plan_tree_review2",
)
# Each entry lists contract and assembly consumers, including indirect consumers.
BOX_TESTS = {
    "agy_relay": (("test_agy_relay", "test_cleanroom_fences"), CORE_ASSEMBLY),
    "review_engine": (("test_review_engine", "test_cleanroom_fences", "test_port_conformance"), CORE_ASSEMBLY),
    "worktree_occ": (
        (
            "test_worktree_occ", "test_occ_branch_binding", "test_occ_branch_reviews",
            "test_occ_branch_snapshot", "test_occ_budget", "test_occ_candidates",
            "test_occ_coordinator", "test_occ_delivery_merge", "test_occ_handoff",
            "test_occ_merge_cleanup", "test_occ_parallel_rounds", "test_occ_plan_tree", "test_occ_rebase_recast",
            "test_occ_rebase_target", "test_occ_recovery", "test_occ_reverify", "test_occ_stage_recovery",
            "test_occ_verifier", "test_codex_runner", "test_job_host", "test_cleanroom_fences", "test_port_conformance",
            "test_vocab_protocol", "test_runtime_env", "test_receipt_contract",
        ),
        CORE_ASSEMBLY,
    ),
    "codex_runner": (
        ("test_codex_runner", "test_codex_runner_catalog", "test_codex_runner_deadlines", "test_codex_runner_turns",
         "test_job_host", "test_codex_protocol_schema", "test_port_conformance", "test_cleanroom_fences",
         "test_runtime_env", "test_vocab_protocol"),
        CORE_ASSEMBLY,
    ),
    "security_guard": (
        ("test_security_guard", "test_codex_guard", "test_agy_relay", "test_cleanroom_fences",
         "test_occ_rebase_recast", "test_occ_rebase_target", "test_runtime_env", "test_vocab_protocol"),
        CORE_ASSEMBLY,
    ),
    "fact_ledger": (
        ("test_fact_ledger", "test_agy_meter", "test_cleanroom_fences", "test_runtime_env"),
        (
            *HANDOFF_ASSEMBLY,
            "test_assembly_batch_smoke", "test_assembly_blocked_recovery", "test_assembly_handoff",
            "test_assembly_hooks_and_observer", "test_assembly_observer_ledger", "test_wave1a_budget_ledger_scenarios",
        ),
    ),
    "conductor": (
        ("test_conductor_and_observer", "test_agy_relay", "test_review_engine", "test_cleanroom_fences"),
        ("test_assembly_branch_review", "test_assembly_hooks_and_observer", "test_codex_hook", "test_lead",
         "test_wave_a_plan_tree_review2", *HANDOFF_ASSEMBLY),
    ),
}
DIFF_OPTIONS = (
    "--name-status", "-z", "-M", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
)


@dataclass(frozen=True)
class Route:
    tier: str
    base_sha: str
    paths: tuple[str, ...]
    history: bool
    reason: str
    modules: tuple[str, ...] = ()


def _git(root, *args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(root), *args],
        capture_output=True,
        env={**os.environ, "GIT_GRAFT_FILE": "", "LC_ALL": "C"},
    )
    if result.returncode:
        raise ValueError(os.fsdecode(result.stderr).strip() or f"git {args[0]} failed")
    return result.stdout


def _oid(output):
    sha = os.fsdecode(output).strip()
    if not COMMIT_SHA_RE.fullmatch(sha):
        raise ValueError("Git did not return a full commit SHA")
    return sha.lower()


def _commit(root, rev):
    return _oid(_git(root, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}"))


def _comparison_base(root, head):
    main_error = None
    try:
        base = _oid(_git(root, "merge-base", head, "refs/heads/main"))
        if base != head:
            return base, False, None
    except ValueError as exc:
        main_error = f"could not determine merge base with main: {exc}"
    try:
        upstream_base = _oid(_git(root, "merge-base", head, "refs/remotes/origin/main"))
        if upstream_base != head:
            return upstream_base, False, main_error
    except ValueError as exc:
        if main_error is not None:
            raise ValueError(
                f"{main_error}. Could not determine merge base with origin/main: {exc}. Please pass a valid --base-sha"
            ) from exc
    try:
        return _commit(root, f"{head}^1"), True, main_error
    except ValueError as exc:
        if main_error is None:
            return head, False, "no usable comparison base on main for cross-commit history verification"
        raise ValueError(f"could not determine HEAD's first parent: {exc}. Please pass a valid --base-sha") from exc


def _nul_fields(output):
    if not output:
        return []
    fields = os.fsdecode(output).split("\0")
    if fields[-1] or not all(fields[:-1]):
        raise ValueError("malformed NUL-delimited Git output")
    return fields[:-1]


def _diff_paths(output):
    fields = iter(_nul_fields(output))
    for status in fields:
        if not re.fullmatch(r"(?:[ADT]|M[0-9]{0,3}|[RC][0-9]{1,3})", status):
            raise ValueError(f"unexpected Git diff status {status!r}")
        source = next(fields, None)
        dest = next(fields, None) if status[0] in "RC" else source
        if source is None or dest is None:
            raise ValueError("Git diff status has missing paths")
        if status.startswith("R"):
            yield "D", source
        yield status[0], dest


def _test_module(path):
    return path.removesuffix(".py").replace("/", ".")


def _observer_path(path):
    return path.startswith("bbx-observer/") or path == OBSERVER_TEST


def _select_route(root, base, paths, removed):
    history = any(path in HISTORY_FILES or path.startswith(ARCHIVED_NOTES + "/") for path in paths)

    for path in paths:
        if (path in RELEASE_INPUTS or path in SHARED_FIXTURES or path.startswith("boxes/conductor/rules/")
                or _test_module(path) in RELEASE_SMOKE_MODULES):
            return Route("release-full", base, paths, history, f"release or shared test input {path!r}")
        if path.startswith("tests/") and (path in removed or not (root / path).is_file()):
            return Route("release-full", base, paths, history, f"deleted or missing test path {path!r}")

    observer = False
    boxes = set()
    core_reason = ""
    for path in paths:
        if path in DOC_FILES or (path.startswith(DOC_PREFIXES) and path.lower().endswith(".md")):
            continue
        if _observer_path(path):
            observer = True
        elif path.startswith("boxes/"):
            parts = path.split("/", 2)
            if len(parts) == 3 and parts[1] in BOX_TESTS:
                boxes.add(parts[1])
            else:
                core_reason = f"unmapped box path {path!r}"
        elif path in CORE_FILES or path.startswith((*CORE_PREFIXES, *DOC_PREFIXES)):
            core_reason = f"core path {path!r}"
        else:
            return Route("release-full", base, paths, history, f"unmapped path {path!r}")

    if observer and not boxes and not core_reason:
        return Route("box-local", base, paths, history, "observer subproject", (_test_module(OBSERVER_TEST),))
    if core_reason or len(boxes) > 1 or observer:
        return Route("core-full", base, paths, history, core_reason or "changes span multiple boxes")
    if boxes:
        box = boxes.pop()
        targets = [
            f"{directory}/{name}.py"
            for directory, names in zip(TEST_DIRECTORIES, BOX_TESTS[box])
            for name in names
        ]
        for target in targets:
            if not (root / target).is_file():
                return Route("release-full", base, paths, history, f"configured test path missing {target!r}")
        modules = tuple(sorted(_test_module(target) for target in targets))
        return Route("box-local", base, paths, history, f"test consumers of boxes/{box}", modules)
    return Route("docs-only", base, paths, history, "documentation changes only" if paths else "no changes")


def route_changes(root, base_sha=None):
    """Collect committed, staged, unstaged and untracked changes before selecting a tier."""
    base = None
    if base_sha is not None:
        try:
            base = _commit(root, base_sha)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid --base-sha {base_sha!r}: {exc}") from exc

    head = None
    first_parent = False
    full_reason = None
    paths = set()
    removed = set()

    def record(changes):
        for status, path in changes:
            paths.add(path)
            if status == "D":
                removed.add(path)

    try:
        if base is None and not os.path.lexists(root / ".git"):
            try:
                _git(root, "rev-parse", "--git-dir")
            except ValueError as exc:
                if not str(exc).startswith("fatal: not a git repository"):
                    raise
                return Route("release-full", "", (), False, "no Git metadata for history verification")

        head = _commit(root, "HEAD")
        if base is None:
            base, first_parent, full_reason = _comparison_base(root, head)
        paths.update(_nul_fields(_git(root, "ls-files", "--others", "--exclude-standard", "-z")))
        record(_diff_paths(_git(root, "diff", *DIFF_OPTIONS, "--")))
        record(_diff_paths(_git(root, "diff", "--cached", *DIFF_OPTIONS, head, "--")))
        if first_parent:
            output = _git(root, "diff-tree", "--first-parent", "--no-commit-id", "-r", *DIFF_OPTIONS,
                          base, head, "--")
        else:
            output = _git(root, "diff", *DIFF_OPTIONS, f"{base}..{head}", "--")
        record(_diff_paths(output))
    except (OSError, ValueError) as exc:
        if base is None or base == head:
            raise ValueError(f"history verification failed: no usable historical base: {exc}") from exc
        return Route("release-full", base, tuple(sorted(paths)), True, f"change collection failed: {exc}")

    if full_reason is not None:
        return Route("release-full", base, tuple(sorted(paths)), True, full_reason)
    return _select_route(root, base, tuple(sorted(paths)), removed)


def run_route(root, route):
    """Run the history fence and selected tests after the caller's static checks."""
    python = [sys.executable, "-B"]
    if route.history:
        result = subprocess.run(
            [*python, "scripts/checks/check_docs_and_notes.py", "--mode", "history",
             "--base-sha", route.base_sha],
            cwd=root,
        )
        if result.returncode:
            return result.returncode

    if route.tier == "docs-only":
        return 0
    if any(map(_observer_path, route.paths)):
        if not (root / OBSERVER_TEST).is_file():
            print(f"Missing observer contract test: {OBSERVER_TEST}", file=sys.stderr)
            return 1
        tests = sorted((root / "bbx-observer/tests").glob("*.test.mjs"))
        if not tests:
            print("No bbx-observer Node tests found", file=sys.stderr)
            return 1
        result = subprocess.run(["node", "--test", *map(str, tests)], cwd=root)
        if result.returncode:
            return result.returncode
    args = list(route.modules or TEST_DIRECTORIES)
    if route.tier == "core-full":
        args.extend(("--exclude-modules", ",".join(CORE_EXCLUDE_MODULES)))
    elif route.tier == "box-local":
        args.extend(("--max-workers", "4"))
    return subprocess.run([*python, "scripts/run_tests_parallel.py", *args], cwd=root).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-sha", help="commit to compare with HEAD")
    parser.add_argument("--dry-run", action="store_true", help="print the route as JSON without running checks")
    args = parser.parse_args(argv)
    try:
        route = route_changes(ROOT, args.base_sha)
    except ValueError as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(json.dumps(asdict(route), indent=2), flush=True)
    return 0 if args.dry_run else run_route(ROOT, route)


if __name__ == "__main__":
    raise SystemExit(main())
