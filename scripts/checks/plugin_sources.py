"""Source discovery shared by V10 four-layer production guard gates."""

from pathlib import Path
import os
import re

if __package__:
    from ._common import Finding, LAYERS, run_repository_gate
else:
    from _common import Finding, LAYERS, run_repository_gate


_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx"}
_SOURCE_SUFFIXES = _JS_SUFFIXES | {".py", ".sh", ".bash", ".zsh"}
_IGNORED_DIRS = {"__pycache__", "node_modules", "test", "tests", "fixtures", "__tests__"}


_JS_TOKEN = re.compile(r"""
    (?P<comment>\A\#![^\r\n]*|//[^\r\n\u2028\u2029]*|/\*.*?(?:\*/|\Z))
    | (?P<space>\s+)
    | (?P<string>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")
    | (?P<word>[\w$]+)
    | (?P<symbol>\?\.|.)
""", re.S | re.X)
_JS_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\r\n])*\]|[^/\\\[\r\n])+/[a-z]*")
_JS_TEMPLATE = re.compile(r"(?:\\.|[^`\\$]|\$(?!\{))*(?P<end>`|\$\{|\Z)", re.S)
_JS_PREFIX_WORDS = {
    "await", "case", "default", "delete", "else", "extends", "in", "instanceof", "new", "of",
    "return", "throw", "typeof", "void", "yield",
}


def is_javascript(file, source):
    suffix = Path(file).suffix
    return suffix in _JS_SUFFIXES or (
        not suffix and "/hooks/" in file and bool(re.match(r"^#![^\n]*\b(?:node(?:js)?|deno|bun)\b", source))
    )


def javascript_tokens(source):
    """Yield JS tokens with comments replaced by whitespace, preserving source lines."""
    offset = depth = 0
    templates = []
    after_value = False
    while offset < len(source):
        match = _JS_TOKEN.match(source, offset)
        kind, token = match.lastgroup, match[0]
        offset = match.end()
        if kind == "comment":
            yield "space", " " + "\n" * token.count("\n")
            continue
        if kind == "space":
            yield kind, token
            continue
        if token == "/" and not after_value and (literal := _JS_REGEX.match(source, match.start())):
            kind, token, offset = "regex", literal[0], literal.end()
        elif token == "`" or (token == "}" and templates and templates[-1] == depth):
            # Resume ordinary code inside each ${...} interpolation.
            if token == "}":
                templates.pop()
            segment = _JS_TEMPLATE.match(source, offset)
            if segment is not None:
                token += segment[0]
                offset = segment.end()
                if segment["end"] == "${":
                    templates.append(depth)
                    kind = "template"
                else:
                    kind = "string"
        elif token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
        elif token == "[" and after_value:
            kind = "index"
        after_value = (kind in {"string", "regex"} or kind == "word" and token not in _JS_PREFIX_WORDS
                       or token in {")", "]", "}", "?."})
        yield kind, token


def sources(root):
    for top in LAYERS:
        base = root / top
        if base.is_symlink() or not base.is_dir():
            continue
        for directory, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS and not d.startswith("."))
            for name in sorted(names):
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    continue
                if path.suffix in _SOURCE_SUFFIXES or (path.parent.name == "hooks" and not path.suffix):
                    yield path


def scan_sources(root, scan):
    discovered = list(sources(root))
    if not discovered:
        return [Finding(".", 1, "zero production source files discovered under vocab/, contracts/, boxes/, assembly/",
                        "restore the V10 four-layer directories before running gates")]
    findings = []
    for path in discovered:
        file = path.relative_to(root).as_posix()
        try:
            findings.extend(scan(file, path.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", None) or 1
            findings.append(Finding(file, line, f"cannot scan source ({exc})", "repair the source and rerun"))
    return sorted(findings, key=lambda item: (item.file, item.line, item.invariant))


def run_gate(gate_name, scan, argv=None):
    return run_repository_gate(gate_name, f"Check V10 production sources for {gate_name} violations.",
                               lambda root: scan_sources(root, scan), argv)
