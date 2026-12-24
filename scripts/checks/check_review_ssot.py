#!/usr/bin/env python3
"""Keep review routing, templates and envelope construction in review_engine."""

import ast
from pathlib import Path
import re
import sys
from typing import get_args

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from contracts.primitives.json_strict import load_json_strict
from scripts.checks._common import Finding, run_repository_gate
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
_BUDGET_GUIDES = {
    "rules/GEMINI.md": (("每次派发至多", "每次至多"), ("单分支累计硬上限", "用尽"), "自主续批至多"),
    "agents/bbx-squad-lead.md": (("每次获派最多补派",), ("同一分支至多",), None),
    "prompts/CODEX.md": (("每次至多",), ("累计",), "最多再批"),
}


def _budget_findings(root, budget):
    # The first window is included in the branch cap. Only subsequent windows need renewal.
    renewals = (budget.branch_max_rounds - 1) // budget.window_rounds
    digits = str.maketrans("一二两三四五六七八九", "1223456789")
    for guide, (windows, totals, renewal) in _BUDGET_GUIDES.items():
        file = "boxes/conductor/" + guide
        try:
            text = (root / file).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            yield Finding(file, 1, str(exc), _POLICY_FIX)
            continue
        for prefixes, unit, field, expected in (
            (windows, "轮", "window_rounds", budget.window_rounds),
            (totals, "轮", "branch_max_rounds", budget.branch_max_rounds),
            ((renewal,) if renewal else (), "(?:次|个窗口)", "renewals", renewals),
        ):
            for prefix in prefixes:
                pattern = rf"{prefix}\s*(\d+|[一二两三四五六七八九])\s*{unit}"
                matches = list(re.finditer(pattern, text))
                if not matches:
                    yield Finding(file, 1, f"missing repair_budget.{field} declaration ({prefix})", _POLICY_FIX)
                for match in matches:
                    if match[1].translate(digits) != str(expected):
                        yield Finding(file, text.count("\n", 0, match.start()) + 1,
                                      f"repair_budget.{field} requires {expected}, found {match[0]}", _POLICY_FIX)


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
    from contracts.policies.review_policy import REVIEW_MODES

    tree = ast.parse(source, filename=file)
    nodes = tuple(ast.walk(tree))
    builders = _BUILDERS | {alias.asname for node in nodes if isinstance(node, ast.ImportFrom)
                            for alias in node.names if alias.asname and alias.name in _BUILDERS}
    for node in nodes:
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


def _skip_findings(nodes):
    # History comparisons may mention a skip. Selecting one requires a previous
    # semantic chain and a proven sync on the same positive branch.
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    required = {"reusable", "review.zero_overlap_sync_proven"}
    # Policy routing must require both facts on every skip path, including
    # paths with no merged children.
    if any((isinstance(node, ast.arg) and node.arg == "full_suite_verified")
           or _name(node) in {"ReviewPolicy", "full_suite_verified", "merge_base_sha"} for node in nodes):
        required.update({"full_suite_verified", "review.merge_base_sha == review.main_base_sha"})

    def conditions(test):
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            return set().union(*(conditions(item) for item in test.values))
        return {ast.unparse(test)}

    for literal in nodes:
        if _string(literal) != "gate_only_skip":
            continue
        child = literal
        guards = set()
        route = None
        while parent := parents.get(child):
            if isinstance(parent, ast.Compare):
                break
            if isinstance(parent, ast.Call) and _name(parent.func) == "Route":
                route = parent
            if ((isinstance(parent, ast.If) and child in parent.body)
                    or (isinstance(parent, ast.IfExp) and child is parent.body)):
                guards.update(conditions(parent.test))
            if isinstance(parent, (ast.FunctionDef, ast.Module)):
                prior = None
                if route:
                    prior = (route.args[2] if len(route.args) > 2 else
                             next((kw.value for kw in route.keywords if kw.arg == "prior_sha"), None))
                missing = required - guards
                if prior is None or isinstance(prior, ast.Constant):
                    missing.add("prior_sha")
                if missing:
                    yield Finding(_ROUTER, literal.lineno, f"gate_only_skip missing {sorted(missing)}",
                                  "require prior coverage, zero-overlap sync, a full suite and main ancestry")
                break
            child = parent


def _contract_findings(root):
    file = "contracts/ports/review_contract.py"
    try:
        tree = ast.parse((root / file).read_bytes(), file)
    except (OSError, SyntaxError, ValueError) as exc:
        yield Finding(file, getattr(exc, "lineno", 1), f"cannot scan ReviewEnvelope: {exc}", _POLICY_FIX)
        return
    envelope = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ReviewEnvelope"), None)
    if not envelope:
        yield Finding(file, 1, "missing ReviewEnvelope", _POLICY_FIX)
        return
    fields = {_name(n.target) for n in envelope.body if isinstance(n, ast.AnnAssign)}
    for fn in envelope.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != "to_dict":
            continue
        for stmt in ast.walk(fn):
            if not isinstance(stmt, ast.Return) or not isinstance(stmt.value, ast.Dict):
                continue
            items = list(zip(stmt.value.keys, stmt.value.values))
            if not any(k is None and isinstance(v, ast.Call) and _name(v.func) in ("vars", "asdict")
                       and v.args and _name(v.args[0]) == "self" for k, v in items):
                fields &= _mapping_keys(stmt.value)
            fields -= {_string(k) for k, v in items if isinstance(v, ast.Constant)}
    if missing := {"multi_agent", "objective", "scope"} - fields:
        yield Finding(file, getattr(envelope, "lineno", 1), f"ReviewEnvelope missing {sorted(missing)}", _POLICY_FIX)


def _builder_findings(tree):
    file = _ENGINE + "envelope.py"
    builders = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "build_envelope"]
    if not builders:
        yield Finding(file, 1, "missing build_envelope", _POLICY_FIX)
        return
    writes = {}
    calls = []
    # An incremental-only override cannot supply the frozen range for a full review.
    unconditional = set(builders[0].body)
    for node in ast.walk(builders[0]):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name) and node in unconditional:
                    writes.setdefault(target.id, set()).update(_mapping_keys(node.value))
                elif isinstance(target, ast.Subscript) and (node in unconditional or _string(target.slice) == "branch_goal"):
                    writes.setdefault(_name(target.value), set()).add(_string(target.slice))
        elif isinstance(node, ast.Call):
            if _name(node.func) == "ReviewEnvelope":
                calls.append(node)
        elif (node in unconditional and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
              and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "update"):
            writes.setdefault(_name(node.value.func.value), set()).update(_mapping_keys(node.value))
    if not calls:
        yield Finding(file, builders[0].lineno, "missing ReviewEnvelope construction", _POLICY_FIX)
    for call in calls:
        args = {kw.arg: kw.value for kw in call.keywords}
        if "multi_agent" not in args or isinstance(args["multi_agent"], ast.Constant):
            yield Finding(file, call.lineno, "ReviewEnvelope must forward multi_agent", _POLICY_FIX)
        for field, key in (("objective", "branch_goal"), ("scope", "diff_range")):
            value = args.get(field)
            if key not in (_mapping_keys(value) | writes.get(_name(value), set())):
                yield Finding(file, call.lineno, f"ReviewEnvelope missing {field}.{key}", _POLICY_FIX)


def _prompt_findings(prompt):
    if re.search(r"\b(?:max_file_lines|max_function_cc|hotspot_advisory\.max_items)\b"
                 r"|(?:行数|\bCC|圈复杂度)\s*(?:>=?|≥|超过)\s*\d+|(?:>=?|≥|超过)\s*\d+\s*行", prompt):
        yield Finding(_PROMPT, 1, "duplicate hotspot_advisory threshold", _POLICY_FIX)
    for field, clause in (
        ("multi_agent", r"multi_agent\s*==\s*true[^\n]*Map-Reduce"),
        ("diff_range", r"git diff <scope\.diff_range> --"),
        ("incremental", r"`incremental`[^\n]*上游变更[^。\n]*分支改动[^。\n]*跨文件语义交互"),
        ("branch_goal", r"`trunk_final`[^\n]*无\s*`plan`[^。\n]*`branch_goal`[^。\n]*主验收判据"),
    ):
        if not re.search(clause, prompt):
            yield Finding(_PROMPT, 1, f"missing explicit {field} instruction", _POLICY_FIX)
    if re.search(r"auto_multi_agent_min_|(?:file_count|len\(.*?children\))\s*(?:>=|≥|>)\s*\d+"
                 r"|(?:至少|达到|超过|>=|≥)\s*\d+\s*个?(?:未审)?(?:文件|子支|子分支)", prompt):
        yield Finding(_PROMPT, 1, "duplicate multi_agent threshold", _POLICY_FIX)


def _engine_findings(file, source, modes, routed):
    tree = ast.parse(source, filename=file)
    nodes = tuple(ast.walk(tree))
    if file == _ROUTER:
        yield from _skip_findings(nodes)
    elif file == _ENGINE + "envelope.py":
        yield from _builder_findings(tree)
    for node in nodes:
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
    # Import inside the guard because the loader also validates its default policy on import.
    try:
        from contracts.policies.review_policy import ReviewMode, load_review_policy

        policy = load_review_policy(root / "review-policy.json")
    except (ValueError, TypeError) as exc:
        return [Finding("review-policy.json", 1, str(exc), _POLICY_FIX)]

    issues = list(_contract_findings(root))
    issues.extend(_budget_findings(root, policy.repair_budget))
    if not (root / _ENGINE / "envelope.py").is_file():
        issues.append(Finding(_ENGINE + "envelope.py", 1, "missing ReviewEnvelope builder", _POLICY_FIX))
    modes = set(policy.modes)
    if set(get_args(ReviewMode)) != modes:
        issues.append(Finding("contracts/policies/review_policy.py", 1, "ReviewMode differs from policy modes", _POLICY_FIX))
    try:
        prompt = (root / _PROMPT).read_text(encoding="utf-8")
        issues.extend(_prompt_findings(prompt))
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
    return run_repository_gate("review-ssot", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
