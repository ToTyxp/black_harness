#!/usr/bin/env python3
"""Keep test controls out of production plugin code."""

import ast
import io
import re
import tokenize

if __package__:
    from ._common import Finding
    from .plugin_sources import is_javascript, javascript_tokens, run_gate
else:
    from _common import Finding
    from plugin_sources import is_javascript, javascript_tokens, run_gate


_MARKERS = re.compile(r"\b(?:is_testing|PYTEST_CURRENT_TEST|BBX_SELFTEST|unittest\s*\.\s*mock)\b")
_PRESCRIPTION = "inject test doubles in the test suite and remove the production test control"


def _without_python_comments(source):
    lines = source.splitlines(keepends=True)
    try:
        for item in tokenize.generate_tokens(io.StringIO(source).readline):
            if item.type == tokenize.COMMENT:
                line, column = item.start
                lines[line - 1] = lines[line - 1][:column] + "\n"
    except tokenize.TokenError as exc:
        raise SyntaxError(exc.args[0], (None, exc.args[1][0], exc.args[1][1], None)) from exc
    return "".join(lines)


def findings(file, source):
    is_py = file.endswith(".py")
    if is_py:
        for node in ast.walk(ast.parse(source, filename=file)):
            if (isinstance(node, ast.ImportFrom) and not node.level and node.module == "unittest"
                    and any(alias.name == "mock" for alias in node.names)):
                yield Finding(file, node.lineno, "production code uses unittest.mock",
                              _PRESCRIPTION)
        source = _without_python_comments(source)
    elif is_javascript(file, source):
        # Quoted environment keys remain visible to the marker check.
        source = "".join(token for _, token in javascript_tokens(source))
    else:
        source = re.sub(r"/\*.*?\*/|(?m:^[ \t]*(?://|#)[^\n]*)", lambda m: "\n" * m[0].count("\n"),
                        source, flags=re.S)
    for match in _MARKERS.finditer(source):
        marker = re.sub(r"\s+", "", match[0])
        line = source.count("\n", 0, match.start()) + 1
        yield Finding(file, line, f"production code uses {marker}", _PRESCRIPTION)


def main(argv=None):
    return run_gate("no-test-backdoors", findings, argv)


if __name__ == "__main__":
    raise SystemExit(main())
