#!/usr/bin/env python3
"""Check cache roots and repository state directories against the lifecycle register."""

import ast
import re

if __package__:
    from ._common import Finding, call_aliases, call_name, run_repository_gate
    from .markdown_sources import rows
    from .plugin_sources import scan_sources
else:
    from _common import Finding, call_aliases, call_name, run_repository_gate
    from markdown_sources import rows
    from plugin_sources import scan_sources


REGISTER = "docs/lifecycle.md"
PROTOCOL = "vocab/protocol.py"


def _resources(file, tree):
    if file == PROTOCOL:
        for node in tree.body:
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id.endswith("_SUBDIR"):
                    yield target.lineno, target.id, node.value

    nodes = list(ast.walk(tree))
    aliases = call_aliases(nodes, ("resolve_cache_dir",))
    for node in nodes:
        if isinstance(node, ast.Call) and call_name(node.func, aliases) == "resolve_cache_dir":
            value = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "subdir"), None,
            )
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                yield node.lineno, "resolve_cache_dir", value


def scan_repository(root):
    try:
        document = (root / REGISTER).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return [Finding(REGISTER, 1, str(exc), "restore the lifecycle register")]
    # Match whole path components so e.g. jj-locks cannot stand in for locks.
    registered = {
        part for row in rows(document) for path in re.findall(r"`([^`]+)`", row.text) for part in path.split("/")
    }

    def check(file, source):
        if not file.endswith(".py"):
            return
        for line, origin, value in _resources(file, ast.parse(source, filename=file)):
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str) or not value.value:
                yield Finding(file, line, f"unresolved {origin}", "declare a literal directory name")
            elif value.value not in registered:
                yield Finding(file, line, f"unregistered {origin} directory {value.value!r}",
                              f"document its ownership and retirement in {REGISTER} using a code span")

    return scan_sources(root, check)


def main(argv=None):
    return run_repository_gate("lifecycle-coverage", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
