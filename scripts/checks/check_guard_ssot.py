#!/usr/bin/env python3
"""Check guard policy, production sandbox settings and conductor confirmation lists."""

import argparse
import ast
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.checks._common import Finding
from scripts.checks.plugin_sources import sources


_POLICY_FIX = "align conductor confirmation rules with guard-policy.json host_confirmation"
_TURN = "boxes/codex_runner/turn.py"
_OWNERS = {
    "ASK_BBX": "boxes/security_guard/command_policy.py",
    "FORCE_ASK_BBX": "boxes/security_guard/command_policy.py",
    "CREDENTIAL_ROOTS": "boxes/security_guard/policy.py",
    "CODEX_SENSITIVE_PATHS": "boxes/security_guard/policy.py",
    "RELEASE_RULE_FILES": "boxes/security_guard/defaults.py",
}
_ASSIGNMENT = re.compile(r"^\s*(?:(?:export|readonly|local|const|let|var)\s+)*(\w+)\s*(?::[^=\n]+)?=(?!=)\s*(.+)")


def _finding(file, line, name):
    return Finding(
        file,
        line,
        f"{name} is defined outside boxes/security_guard",
        f"consume security_guard via contracts/assembly instead of duplicating {name} (owned by {_OWNERS[name]})",
    )


def _bound_names(target):
    if isinstance(target, ast.Name):
        yield target.id, target.lineno
    elif isinstance(target, ast.Attribute):
        yield target.attr, target.lineno
    elif isinstance(target, ast.Starred):
        yield from _bound_names(target.value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_names(element)


def _rejection_literals(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        if not any(isinstance(stmt, ast.Raise) or (
            isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Constant) and stmt.value.value is False
        ) for stmt in node.body):
            continue
        for test in ast.walk(node.test):
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
                yield test.left
                yield test.comparators[0]


def _python_findings(file, source):
    tree = ast.parse(source, filename=file)
    rejections = set(_rejection_literals(tree)) if file == _TURN else set()
    aliases = {
        (alias.asname or alias.name): alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("boxes.security_guard")
        for alias in node.names
        if alias.name in _OWNERS
    }
    for node in ast.walk(tree):
        if file.startswith(("boxes/", "assembly/")) and isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "danger-full-access" in node.value or ("dangerFullAccess" in node.value and node not in rejections):
                yield Finding(file, node.lineno, f"forbidden sandbox {node.value!r}",
                              "use the frozen TurnSandboxPolicy")
        if file.startswith("boxes/security_guard/"):
            continue
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            for name, line in _bound_names(target):
                if name not in _OWNERS:
                    continue
                if not isinstance(node, ast.AugAssign) and isinstance(target, ast.Name) and (
                    isinstance(node.value, ast.Attribute) and node.value.attr == name
                    or isinstance(node.value, ast.Name) and aliases.get(node.value.id) == name
                ):
                    continue
                yield _finding(file, line, name)


def findings(file, source):
    if file.endswith(".py"):
        yield from _python_findings(file, source)
        return
    if file.startswith("boxes/security_guard/"):
        return
    for line, text in enumerate(source.splitlines(), 1):
        if (match := _ASSIGNMENT.match(text)) and match[1] in _OWNERS:
            yield _finding(file, line, match[1])


def _confirmation_lists(text):
    # A workflow bullet can name its MCP command in the heading and its level in the body.
    for line, content in enumerate(text.splitlines(), 1):
        for sentence in content.split("。"):
            levels = re.findall(r"`(ask|force_ask)`", sentence)
            if not levels:
                continue
            clauses = re.split(r"[;；]", sentence) if len(levels) > 1 else [sentence]
            for clause in clauses:
                match = re.search(r"`(ask|force_ask)`", clause)
                if not match:
                    continue
                # Prefer the local list over unrelated CLI examples earlier in a workflow bullet.
                local = clause[clause.rfind("，", 0, match.start()) + 1:]
                if re.search(r"`(?!ask`|force_ask`)[a-z]", local):
                    clause = local
                for token in re.findall(r"`([^`]+)`", clause):
                    if token in ("ask", "force_ask"):
                        continue
                    command = (token[4:].replace("_", "-") if token.startswith("bbx_")
                               else token.removeprefix("bbx "))
                    if re.fullmatch(r"[a-z][a-z0-9.-]*(?: [a-z0-9-]+)*", command):
                        yield line, match[1], command


def _confirmation_findings(file, text, policy):
    required = {
        "ask": set(policy.ask_bbx),
        "force_ask": set(policy.force_ask_bbx) | {
            f"{cmd} {flag}" for cmd, flags in policy.force_ask_bbx_flags.items() for flag in flags
        },
    }
    # The rules give examples of non-bbx commands. Push and amend have dedicated Git checks.
    examples = {
        *policy.release_scripts, *policy.host_programs, "git push", "git commit --amend",
        *(f"git {cmd}" for cmd in policy.git_force_ask_subcommands),
    }
    listed = {level: set() for level in required}
    for line, level, command in _confirmation_lists(text):
        if command in required[level]:
            listed[level].add(command)
        elif level != "force_ask" or command not in examples:
            yield Finding(file, line, f"unexpected {level} command {command!r}", _POLICY_FIX)
    for level, commands in required.items():
        if missing := commands - listed[level]:
            yield Finding(file, 1, f"missing {level} commands: {sorted(missing)}", _POLICY_FIX)


def scan_repository(root: Path) -> list[Finding]:
    # The contract also validates the default policy on import.
    try:
        from contracts.policies.guard_policy import load_guard_policy

        policy = load_guard_policy(root / "guard-policy.json")
    except (ValueError, TypeError) as exc:
        return [Finding("guard-policy.json", 1, str(exc), "repair guard-policy.json against the guard contract")]

    issues = []
    for name in ("GEMINI.md", "WORKFLOWS.md"):
        file = f"boxes/conductor/rules/{name}"
        try:
            text = (root / file).read_text(encoding="utf-8")
            issues.extend(_confirmation_findings(file, text, policy.host_confirmation))
        except (OSError, ValueError) as exc:
            issues.append(Finding(file, 1, str(exc), _POLICY_FIX))

    discovered = list(sources(root))
    if not discovered:
        issues.append(Finding(".", 1, "zero production source files discovered", "restore production sources"))
    for path in discovered:
        file = path.relative_to(root).as_posix()
        try:
            issues.extend(findings(file, path.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, ValueError) as exc:
            issues.append(Finding(file, getattr(exc, "lineno", None) or 1, f"cannot scan source: {exc}",
                                  "repair the source and rerun"))
    return sorted(issues, key=lambda item: (item.file, item.line, item.invariant))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    issues = scan_repository(parser.parse_args(argv).root)
    for item in issues:
        print(item.format("guard-ssot"))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
