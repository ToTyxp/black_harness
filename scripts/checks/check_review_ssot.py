#!/usr/bin/env python3
"""Keep review routing, templates and envelope construction in review_engine."""

import argparse
import ast
from pathlib import Path
import re
import sys
from typing import get_args

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from contracts.json_strict import load_json_strict
from scripts.checks._common import Finding
from scripts.checks.plugin_sources import sources
from vocab import BbxError


_ENGINE = "boxes/review_engine/"
_ROUTER = _ENGINE + "modes.py"
_PROMPT = "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md"
_SCHEMA = "boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json"
_TEMPLATES = {Path(_PROMPT).name, Path(_SCHEMA).name}
_BUILDERS = {"ReviewEnvelope", "build_envelope", "build_review_envelope"}
_OWNER_FIX = "delegate branch review to boxes/review_engine via ReviewPort"
_POLICY_FIX = "align the review contract, engine and conductor with review-policy.json"


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _mapping_keys(node):
    if isinstance(node, ast.Dict):
        return {_string(key) for key in node.keys}
    if isinstance(node, ast.Call) and _name(node.func) in {"dict", "update"}:
        return {kw.arg for kw in node.keywords}
    return set()


def _envelope_keys(keys):
    # review_mode alone is also persisted in branch review evidence.
    markers = keys & {"review_mode", "preflight_checks"}
    return len(markers) == 2 or bool(markers and keys & {"objective", "scope"})


def _envelope_writes(statements):
    # Group item stores by destination within a statement block, never across functions.
    writes = {}
    for statement in statements:
        if not isinstance(statement, ast.Assign):
            continue
        for target in statement.targets:
            if isinstance(target, (ast.Name, ast.Attribute)):
                writes[ast.unparse(target)] = _mapping_keys(statement.value)
            elif isinstance(target, ast.Subscript) and (key := _string(target.slice)):
                keys = writes.setdefault(ast.unparse(target.value), set())
                if not _envelope_keys(keys) and _envelope_keys(keys | {key}):
                    yield target.lineno
                keys.add(key)


def findings(file, source):
    if (not file.endswith(".py") or not file.startswith(("assembly/", "boxes/"))
            or file.startswith(_ENGINE)):
        return
    from contracts.review_contract import REVIEW_MODES

    tree = ast.parse(source, filename=file)
    builders = _BUILDERS | {alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                            for alias in node.names if alias.asname and alias.name in _BUILDERS}
    for node in ast.walk(tree):
        if isinstance(getattr(node, "body", None), list):
            for block in (node.body, getattr(node, "orelse", ()), getattr(node, "finalbody", ())):
                for line in _envelope_writes(block):
                    yield Finding(file, line, "review envelope construction", _OWNER_FIX)
        value = _string(node)
        if value in REVIEW_MODES:
            yield Finding(file, node.lineno, f"hardcoded review mode {value!r}", _OWNER_FIX)
        elif value and value.rsplit("/", 1)[-1] in _TEMPLATES:
            yield Finding(file, node.lineno, f"review template reference {value!r}", _OWNER_FIX)
        elif isinstance(node, (ast.Dict, ast.Call)):
            builder_call = isinstance(node, ast.Call) and _name(node.func) in builders
            if builder_call or _envelope_keys(_mapping_keys(node)):
                yield Finding(file, node.lineno, "review envelope construction", _OWNER_FIX)


def _mode_literals(node):
    if isinstance(node, ast.IfExp):
        yield from _mode_literals(node.body)
        yield from _mode_literals(node.orelse)
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        for item in node.elts:
            yield from _mode_literals(item)
    elif _string(node) is not None:
        yield node


def _engine_findings(file, source, modes, routed):
    for node in ast.walk(ast.parse(source, filename=file)):
        if isinstance(node, ast.Subscript) and _name(node.value) == "modes":
            key = node.slice
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "get" and _name(node.func.value) == "modes" and node.args):
            key = node.args[0]
        else:
            key = None
        if key is not None:
            literals = list(_mode_literals(key))
            if file == _ROUTER:
                routed.update(item.value for item in literals)
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if not any(isinstance(op, ast.Attribute) and op.attr == "name" and _name(op.value) == "mode"
                       for op in operands):
                continue
            literals = [item for op in operands for item in _mode_literals(op)]
        else:
            continue
        for item in literals:
            if item.value not in modes:
                yield Finding(file, item.lineno, f"unknown review mode {item.value!r}", _POLICY_FIX)


def _check_schema(text, spec):
    schema = load_json_strict(text, phase="review")
    fields = schema["required"]
    properties = schema["properties"]
    if (not isinstance(fields, list) or sorted(fields) != sorted(spec.required_fields)
            or set(properties) != set(spec.required_fields)):
        raise ValueError(f"report_schema.required_fields must match {spec.required_fields}")
    issue = properties["issues"]["items"]
    levels = issue["properties"]["severity"]["enum"]
    if (not isinstance(issue["required"], list) or "severity" not in issue["required"] or not isinstance(levels, list)
            or sorted(levels) != sorted(spec.blocking_severities)):
        raise ValueError(f"report_schema.blocking_severities must match {spec.blocking_severities}")


def scan_repository(root: Path) -> list[Finding]:
    # Import inside the guard because the contract also validates its default policy on import.
    try:
        from contracts.review_contract import ReviewMode, load_review_policy

        policy = load_review_policy(root / "review-policy.json")
    except (ValueError, TypeError) as exc:
        return [Finding("review-policy.json", 1, str(exc), _POLICY_FIX)]

    issues = []
    modes = set(policy.modes)
    if set(get_args(ReviewMode)) != modes:
        issues.append(Finding("contracts/review_contract.py", 1, "ReviewMode differs from policy modes", _POLICY_FIX))
    try:
        prompt = (root / _PROMPT).read_text(encoding="utf-8")
        entries = re.findall(r"^\s*[-*]\s+`([^`\n]+)`\s*[:：]", prompt, re.MULTILINE)
        if sorted(entries) != sorted(modes):
            raise ValueError(f"expected review modes {sorted(modes)}, found {entries}")
    except (OSError, ValueError) as exc:
        issues.append(Finding(_PROMPT, 1, str(exc), _POLICY_FIX))
    try:
        _check_schema((root / _SCHEMA).read_text(encoding="utf-8"), policy.report_schema)
    except (OSError, BbxError, KeyError, TypeError, ValueError) as exc:
        issues.append(Finding(_SCHEMA, 1, f"invalid review report schema: {exc}", _POLICY_FIX))

    routed = set()
    for path in sources(root):
        file = path.relative_to(root).as_posix()
        if path.suffix != ".py" or not file.startswith(("assembly/", "boxes/")):
            continue
        try:
            source = path.read_bytes()
            if file.startswith(_ENGINE):
                issues.extend(_engine_findings(file, source, modes, routed))
            else:
                issues.extend(findings(file, source))
        except (OSError, SyntaxError, ValueError) as exc:
            issues.append(Finding(file, getattr(exc, "lineno", None) or 1, f"cannot scan source: {exc}",
                                  "repair the source and rerun"))
    if missing := modes - routed:
        issues.append(Finding(_ROUTER, 1, f"missing review mode routes: {sorted(missing)}", _POLICY_FIX))
    return sorted(issues, key=lambda item: (item.file, item.line, item.invariant))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    issues = scan_repository(parser.parse_args(argv).root)
    for item in issues:
        print(item.format("review-ssot"))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
