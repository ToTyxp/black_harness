#!/usr/bin/env python3
"""Keep shared security guard constants in boxes/security_guard/."""

import ast
import re

if __package__:
    from .plugin_sources import run_gate
    from .ratchet import Finding, python_fingerprint
else:
    from plugin_sources import run_gate
    from ratchet import Finding, python_fingerprint


_OWNERS = {
    "CREDENTIAL_ROOTS": "boxes/security_guard/policy.py",
    "CODEX_SENSITIVE_PATHS": "boxes/security_guard/policy.py",
    "RELEASE_RULE_FILES": "boxes/security_guard/defaults.py",
}
_ASSIGNMENT = re.compile(r"^\s*(?:(?:export|readonly|local|const|let|var)\s+)*(\w+)\s*(?::[^=\n]+)?=(?!=)\s*(.+)")


def _finding(file, line, name, digest=""):
    return Finding(
        file,
        line,
        f"{name} is defined outside boxes/security_guard",
        f"consume security_guard via contracts/assembly instead of duplicating {name} (owned by {_OWNERS[name]})",
        digest,
    )


def _bound_names(target):
    if isinstance(target, ast.Name):
        yield target.id, target.lineno
    elif isinstance(target, ast.Attribute):
        yield target.attr, target.lineno
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_names(element)


def _python_findings(file, source):
    tree = ast.parse(source, filename=file)
    aliases = {
        (alias.asname or alias.name): alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("boxes.security_guard")
        for alias in node.names
        if alias.name in _OWNERS
    }
    for node in ast.walk(tree):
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
                yield _finding(file, line, name, python_fingerprint(ast.unparse(node)))


def findings(file, source):
    if file.startswith("boxes/security_guard/"):
        return
    if file.endswith(".py"):
        yield from _python_findings(file, source)
        return
    for line, text in enumerate(source.splitlines(), 1):
        if (match := _ASSIGNMENT.match(text)) and match[1] in _OWNERS:
            yield _finding(file, line, match[1])


if __name__ == "__main__":
    raise SystemExit(run_gate("guard-ssot", findings))
