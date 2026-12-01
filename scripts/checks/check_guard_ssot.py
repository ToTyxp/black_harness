#!/usr/bin/env python3
"""Keep shared guard constants in their owning guard modules."""

import ast
import re

if __package__:
    from .plugin_sources import run_gate
    from .ratchet import Finding, python_fingerprint
else:
    from plugin_sources import run_gate
    from ratchet import Finding, python_fingerprint


_OWNERS = {
    "CREDENTIAL_ROOTS": "plugin/guards/policy.py",
    "RELEASE_RULE_FILES": "plugin/guards/defaults.py",
}
_ASSIGNMENT = re.compile(r"^\s*(?:(?:export|readonly|local|const|let|var)\s+)*(\w+)\s*(?::[^=\n]+)?=(?!=)\s*(.+)")


def _finding(file, line, name, digest=""):
    return Finding(file, line, f"{name} is defined outside guards",
                   f"import {name} from {_OWNERS[name]} and remove the duplicate definition", digest)


def _bound_names(target):
    if isinstance(target, ast.Name):
        yield target
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_names(element)


def _python_findings(file, source):
    for node in ast.walk(ast.parse(source, filename=file)):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            for name in _bound_names(target):
                if name.id in _OWNERS:
                    yield _finding(file, name.lineno, name.id, python_fingerprint(ast.unparse(node)))


def findings(file, source):
    if file.startswith("plugin/guards/"):
        return
    if file.endswith(".py"):
        yield from _python_findings(file, source)
        return
    for line, text in enumerate(source.splitlines(), 1):
        if (match := _ASSIGNMENT.match(text)) and match[1] in _OWNERS:
            yield _finding(file, line, match[1])


if __name__ == "__main__":
    raise SystemExit(run_gate("guard-ssot", findings))
