#!/usr/bin/env python3
"""Reject private protocol values, policy defaults and unsafe observer diagnostics."""

import ast
from dataclasses import fields
import operator
from pathlib import Path
import re
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from contracts.policies.guard_policy import get_guard_policy
from contracts.policies.model_policy import PoolConcurrencyPolicy, WorkerContextPolicy
from contracts.policies.review_policy import GateExecutionPolicy
from scripts.checks._common import Finding, run_repository_gate
from scripts.checks.plugin_sources import javascript_tokens, scan_sources
from vocab import protocol


PROTOCOL_OWNER = "vocab/protocol.py"
_PROTOCOL_NAMES = {name for name in vars(protocol) if name.isupper()}
_DIRECTORIES = {value for name, value in vars(protocol).items() if name.endswith(("_SUBDIR", "_DIR"))}
_FILES = {protocol.APPROVAL_POLICY_FILENAME, protocol.POLICY_LOCK_FILE}
_EXITS = {protocol.TURN_TIMEOUT_EXIT_CODE, protocol.TEMP_FAILURE_EXIT_CODE}
_MAX_BLOB_BYTES = get_guard_policy().limits.max_blob_bytes
_HOTSPOT_BUDGETS = {"max_file_lines", "max_function_cc", "max_items"}
_CONTEXT_BUDGETS = {field.name for field in fields(WorkerContextPolicy)}
_POOL_BUDGETS = {field.name for field in fields(PoolConcurrencyPolicy)}
_GATE_BUDGETS = {field.name for field in fields(GateExecutionPolicy)}
_KEYWORD_BUDGETS = _HOTSPOT_BUDGETS | _CONTEXT_BUDGETS | _POOL_BUDGETS | _GATE_BUDGETS | {"max_parallel_verifies"}
_BUDGETS = _KEYWORD_BUDGETS | {
    "detach_sec", "stalled_detach_sec", "detach_timeout_sec", "stalled_detach_timeout_sec",
    "turn_sec", "model_catalog_sec", "max_blob_bytes", "nested_shell_max_depth",
    "idle_sec", "overtime_idle_sec", "lead_wall_timeout_sec", "soft_sec", "max_sec", "max_turn_sec",
    "idle_timeout_sec", "overtime_idle_timeout_sec", "max_turn_timeout_sec",
    "window_rounds", "branch_max_rounds", "auto_multi_agent_min_files", "auto_multi_agent_min_children",
    "timeout_sec", "default_turn_timeout_sec", "model_catalog_timeout_sec",
}
_POLICY_FIELDS = _BUDGETS | {
    "pool", "worker_context", "effort_turn_timeouts", "non_coordinator_denied_subpaths",
    "timeouts", "repair_budget", "limits", "worker_max_effort", "service_tier_preference",
    "reasoning_efforts", "service_tiers", "full_suite_gate_commands", "forbid_redundant_tests_when_full_suite",
    "blocking_severities", "required_fields", "hotspot_advisory", "gate_execution",
}
_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.LShift: operator.lshift, ast.RShift: operator.rshift, ast.BitOr: operator.or_, ast.BitAnd: operator.and_,
}


def _fold(node, constants):
    """Fold bounded literal arithmetic only. Never execute source expressions."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.Tuple) and len(node.elts) == 2:
        pair = tuple(_fold(item, constants) for item in node.elts)
        return pair if all(type(n) is int for n in pair) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _fold(node.operand, constants)
        if type(value) in (int, float):
            return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and (op := _OPERATORS.get(type(node.op))):
        a, b = _fold(node.left, constants), _fold(node.right, constants)
        if isinstance(a, str) and isinstance(b, str) and op is operator.add and len(a) + len(b) <= 256:
            return a + b
        if type(a) not in (int, float) or type(b) not in (int, float):
            return None
        if isinstance(node.op, (ast.Pow, ast.LShift, ast.RShift)) and not 0 <= b <= 63:
            return None
        try:
            result = op(a, b)
            if abs(result) <= 2**64:
                return result
        except (ArithmeticError, ValueError, TypeError):
            pass
    return None


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _targets(node):
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, ast.AnnAssign):
        return [node.target]
    return ()


def _layout(value, parent):
    parts = value.split("/")
    if parts[-1] in _FILES:
        return True
    # Receipt fields such as data["slices"] share their spelling with directory names.
    if not _DIRECTORIES.intersection(parts):
        return False
    return ("bbx" in parts or isinstance(parent, ast.BinOp) and isinstance(parent.op, (ast.Div, ast.Add))
            or isinstance(parent, ast.Call) and _name(parent.func) in
            {"Path", "PurePath", "PurePosixPath", "open", "join", "joinpath", "glob", "rglob",
             "subdir", "records", "iter_records_with_mtime"}
            or any(_name(t).isupper() or _name(t).endswith(("_dir", "_path", "_subdir"))
                   for t in _targets(parent)))


def _truth_test(node, parents):
    parent = parents.get(node)
    while isinstance(parent, ast.BoolOp):
        node, parent = parent, parents.get(parent)
    if isinstance(parent, (ast.If, ast.While, ast.IfExp, ast.Assert)):
        return parent.test is node
    if isinstance(parent, ast.comprehension):
        return node in parent.ifs
    if isinstance(parent, ast.match_case):
        return parent.guard is node
    if isinstance(parent, ast.UnaryOp):
        return isinstance(parent.op, ast.Not)
    return (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
            and parent.func.id == "bool" and parent.args == [node])


def _policy_default(node, constants, parents):
    if isinstance(node, ast.Call):
        name = _name(node.func)
        args = node.args[1:] if name == "getattr" else node.args
        if name in {"get", "setdefault", "getattr"} and args and (
            len(args) >= 2 or any(kw.arg == "default" for kw in node.keywords)
        ):
            key = _fold(args[0], constants)
            if key in _POLICY_FIELDS:
                return key
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        # Truth tests combine predicates, but a literal fallback still supplies a policy value.
        if _truth_test(node, parents) and not any(
            isinstance(item, (ast.Constant, ast.Dict, ast.List, ast.Set, ast.Tuple))
            or _fold(item, constants) is not None for item in node.values[1:]
        ):
            return
        for item in node.values[:-1]:
            key = _name(item)
            if isinstance(item, ast.Subscript):
                key = _fold(item.slice, constants)
            if isinstance(item, ast.Call) and _name(item.func) == "get" and item.args:
                key = _fold(item.args[0], constants)
            if key in _POLICY_FIELDS:
                return key


def _python_findings(file, source):
    tree = ast.parse(source, filename=file)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    constants = {}
    for stmt in tree.body:
        for target in _targets(stmt):
            if isinstance(target, ast.Name):
                constants[target.id] = _fold(stmt.value, constants)
    for node, parent in parents.items():
        if key := _policy_default(node, constants, parents):
            yield Finding(file, node.lineno, f"hardcoded policy default for {key}", "use the validated policy field")
        if not isinstance(node, (ast.Constant, ast.Tuple, ast.BinOp, ast.UnaryOp)):
            continue
        value = _fold(node, constants)
        if value is None:
            continue
        targets = {_name(target).lstrip("_") for target in _targets(parent)}
        if isinstance(parent, ast.JoinedStr):
            parent = parents[parent]
        if isinstance(parent, ast.keyword) and parent.arg == "name":
            parent = parents[parent]
        if isinstance(parent, ast.keyword) and parent.arg in _KEYWORD_BUDGETS:
            targets.add(parent.arg)
        fields = {key.lower() for key in targets} & _BUDGETS
        if value == _MAX_BLOB_BYTES or fields and type(value) in (int, float):
            field = "max_blob_bytes" if value == _MAX_BLOB_BYTES else min(fields)
            yield Finding(file, node.lineno, f"hardcoded {field}", "use the validated policy field")
        elif file != PROTOCOL_OWNER and (
            targets & _PROTOCOL_NAMES or value in _EXITS
            or isinstance(value, tuple) and any(key.lower().split("_")[-1] == "version" for key in targets)
            or isinstance(value, str) and _layout(value, parent)
        ):
            yield Finding(file, node.lineno, f"hardcoded protocol value {value!r}", f"use {PROTOCOL_OWNER}")


_EMPTY_CATCH = re.compile(r"\bcatch\s*(?:\([^)]*\)\s*|\(\s*(?:\([^)]*\)|\w+)\s*=>\s*)?\{[\s;]*\}")
_RAW_DIAGNOSTIC = re.compile(r"(?:\.\s*message|\bstderr)\b(?!\s*(?:===?|!==?))")


def _observer_code(source):
    # Only a complete quoted key after a receiver denotes a diagnostic member.
    parts = []
    opening = field = None
    for kind, token in javascript_tokens(source):
        if kind == "space":
            parts.append(token)
            continue
        if kind in {"string", "template", "regex"}:
            if (kind == "string" and opening is not None and field is None
                    and token[1:-1] in {"message", "stderr"}):
                field = token[1:-1]
            else:
                opening = field = None
            token = "''" + "\n" * token.count("\n")
        else:
            if token == "]" and field is not None:
                newlines = sum(part.count("\n") for part in parts[opening:])
                del parts[opening:]
                token = "." + field + "\n" * newlines
            opening = len(parts) if kind == "index" else None
            field = None
        parts.append(token)
    return "".join(parts)


def _observer_script(file):
    return file.startswith("bbx-observer/") and (file.endswith((".js", ".mjs", ".cjs")) or "/bin/" in file)


def findings(file, source):
    if file.endswith(".py") or ("/hooks/" in file and source.startswith("#!") and "python" in source.splitlines()[0]):
        yield from _python_findings(file, source)
    elif _observer_script(file):
        code = _observer_code(source)
        for pattern, message in ((_EMPTY_CATCH, "empty observer catch"), (_RAW_DIAGNOSTIC, "raw observer diagnostic")):
            for match in pattern.finditer(code):
                yield Finding(file, code.count("\n", 0, match.start()) + 1, message, "return a stable public error code")


def scan_repository(root):
    issues = scan_sources(root, findings)
    observer = root / "bbx-observer"
    if observer.is_dir() and not observer.is_symlink():
        for path in sorted(observer.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            file = path.relative_to(root).as_posix()
            if not _observer_script(file):
                continue
            try:
                issues.extend(findings(file, path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                issues.append(Finding(file, 1, f"cannot scan source ({exc})", "repair the source and rerun"))
    return issues


def main(argv=None):
    return run_repository_gate("hardcoding-ssot", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
