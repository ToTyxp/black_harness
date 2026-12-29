"""Shared values, source scanners and Git helpers for repository checks."""

import argparse
import ast
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.util import resolve_name
import os
from pathlib import Path
import re
import subprocess
import tokenize


LAYERS = ("vocab", "contracts", "boxes", "assembly")
LOCAL_NOTES = frozenset({"TODO.md", "IDEAS.md", "LEARNINGS.md"})
NOTES_DIR = ".agents/notes"
ARCHIVED_NOTES_DIR = NOTES_DIR + "/archived"
BASE_IGNORED_DIRS = frozenset({".git", ".task-tmp", "__pycache__", "node_modules", ".venv"})
SKIPPED_SOURCE_DIRS = BASE_IGNORED_DIRS | {"build", "dist", ".worktrees"}
SHELL_SHEBANG = re.compile(rb"^#![ \t]*(?:\S*/)?(?:env[ \t]+(?:-S[ \t]+)?)?[a-z]*sh(?:\s|$)")
HEREDOC_OP = re.compile(r"<<(?P<strip_tabs>-?)[ \t]*(?P<quote>['\"]?)(?P<delimiter>[\w.-]+)(?P=quote)(?=[ \t;&|()<>]|$)")
PYTHON_CMD_SEGMENT = re.compile(
    r"""
    ^[ \t]*
    (?:(?:[A-Za-z_]\w*=(?:'[^']*'|"[^"\\]*(?:\\.[^"\\]*)*"|[^\s]*)[ \t]+)|exec[ \t]+)*
    (?:[^\s'"<>;&|()#]+/)?python3?(?=[ \t<]|$)
    """,
    re.VERBOSE,
)
COMMIT_SHA_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    invariant: str
    prescription: str

    def format(self, gate_name):
        return f"{self.file}:{self.line}: [{gate_name}] {self.invariant} -> Fix: {self.prescription}"


def run_repository_gate(name, description, scan, argv=None):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    issues = scan(parser.parse_args(argv).root)
    for issue in issues:
        print(issue.format(name))
    return int(bool(issues))


def run_git(root, *args, options=(), env=None, data=None, allowed=(0,)):
    result = subprocess.run(
        ["git", "--no-optional-locks", *options, "-C", str(root), *args],
        input=data, capture_output=True, env=env,
    )
    if result.returncode not in allowed:
        raise ValueError(os.fsdecode(result.stderr).strip() or f"git {' '.join(args)} failed")
    return result.stdout


def nul_records(output):
    return (record for record in output.split(b"\0") if record)


def nul_paths(output):
    return [os.fsdecode(record) for record in nul_records(output)]


def module_index(root: Path) -> dict[str, Path]:
    return {path.stem: path for path in root.glob("*.py") if path.is_file()}


def iter_repo_files(root: Path) -> Iterator[Path]:
    if (root / ".git").exists():
        try:
            tracked_and_untracked = run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        except (OSError, ValueError):
            pass
        else:
            paths = set(nul_paths(tracked_and_untracked))
            for name in sorted(paths):
                rel = Path(name)
                path = root / rel
                if (not BASE_IGNORED_DIRS.intersection(rel.parts)
                        and not path.is_symlink()
                        and path.is_file()
                        and not any((root / parent).is_symlink() for parent in rel.parents)):
                    yield path
            return

    walked_files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIPPED_SOURCE_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if name not in SKIPPED_SOURCE_DIRS and not path.is_symlink() and path.is_file():
                walked_files.append(path)
    yield from sorted(walked_files, key=Path.as_posix)


def _heredocs_on_line(line: str) -> list[tuple[str, bool, bool]]:
    heredocs: list[tuple[str, bool, bool]] = []
    quote = ""
    escaped = False
    cmd_start = 0
    index = 0
    length = len(line)
    while index < length:
        ch = line[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if quote == "'":
            if ch == "'":
                quote = ""
            index += 1
            continue
        if ch == "\\":
            escaped = True
            index += 1
            continue
        if quote == '"':
            if ch == '"':
                quote = ""
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            index += 1
            continue
        if ch == "#" and (index == 0 or line[index - 1] in " \t;|&("):
            break
        if ch in ";|&(":
            cmd_start = index + 1
            index += 1
            continue
        if ch == "<" and line.startswith("<<", index):
            if line.startswith("<<<", index):
                index += 3
                continue
            match = HEREDOC_OP.match(line, index)
            if match:
                segment = line[cmd_start:index]
                heredocs.append((match["delimiter"], bool(match["strip_tabs"]), bool(PYTHON_CMD_SEGMENT.match(segment))))
                index = match.end()
                continue
        index += 1
    return heredocs


def _has_line_continuation(line: str) -> bool:
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def python_heredocs(source: str) -> Iterator[tuple[str, int]]:
    lines = iter(enumerate(source.split("\n"), start=1))
    for lineno, line in lines:
        parts = [line]
        last_lineno = lineno
        while _has_line_continuation(parts[-1]):
            parts[-1] = parts[-1][:-1]
            try:
                last_lineno, next_line = next(lines)
            except StopIteration:
                break
            parts.append(next_line)
        logical = "".join(parts)
        heredocs = _heredocs_on_line(logical)
        if not heredocs:
            continue
        cursor = last_lineno
        for delimiter, strip_tabs, is_python in heredocs:
            body_offset = cursor
            body: list[str] = []
            for body_lineno, body_line in lines:
                cursor = body_lineno
                if strip_tabs:
                    body_line = body_line.lstrip("\t")
                if body_line == delimiter:
                    break
                body.append(body_line)
            if is_python:
                yield "\n".join(body), body_offset


def read_source(path, check_text):
    is_python = path.suffix == ".py"
    is_shell = path.suffix == ".sh"
    if not path.suffix:
        with path.open("rb") as stream:
            shebang = stream.readline(256)
        is_shell = bool(SHELL_SHEBANG.match(shebang))
        is_python = not is_shell and shebang.startswith(b"#!") and b"python" in shebang
    if is_python:
        with tokenize.open(path) as stream:
            return stream.read(), is_python, is_shell
    if is_shell or check_text:
        return path.read_text(encoding="utf-8"), is_python, is_shell
    return None


def python_snippets(source: str, is_python: bool, is_shell: bool) -> Iterator[tuple[str, int]]:
    if is_python:
        yield source, 0
    elif is_shell:
        yield from python_heredocs(source)


INVALID_RELATIVE_IMPORT = "<invalid-relative-import>"


def resolve_base_import(rel_parts: tuple[str, ...], node: ast.ImportFrom) -> str:
    base: tuple[str, ...] = ()
    if node.level:
        package_depth = len(rel_parts) - node.level
        # One dot keeps the current package. At least one package component must remain.
        if package_depth <= 0:
            return INVALID_RELATIVE_IMPORT
        base = rel_parts[:package_depth]
    if node.module:
        base += tuple(node.module.split("."))
    return ".".join(base)


def resolve_import_module(rel_parts: tuple[str, ...], node: ast.AST, extra_modules=()) -> list[tuple[str, int]]:
    if isinstance(node, ast.Import):
        return [(alias.name, node.lineno) for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []

    module = resolve_base_import(rel_parts, node)
    if module == INVALID_RELATIVE_IMPORT:
        return [(module, node.lineno)]
    names = [alias.name for alias in node.names]
    return [(target, node.lineno) for target in _from_modules(rel_parts, module, names, extra_modules)]


def _from_modules(rel_parts, module, names, extra_modules):
    # Within a layered package, check each requested child against its owner's boundary.
    if names and len(rel_parts) > 2 and module == rel_parts[0] and module in {"contracts", "boxes"}:
        for name in names:
            yield module if name == "*" else f"{module}.{name}"
        return
    yield module
    for name in names:
        candidate = f"{module}.{name}"
        if name != "*" and (module in {"boxes", "scripts.checks", "checks"} or candidate in extra_modules):
            yield candidate


UNRESOLVED_IMPORT = "<unresolved dynamic import>"


def call_name(expr, aliases):
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "getattr"
            and len(expr.args) >= 2 and isinstance(expr.args[1], ast.Constant)
            and isinstance(expr.args[1].value, str)):
        return expr.args[1].value
    return None


def call_aliases(nodes, extra_names=()):
    names = {"__import__", "import_module", *extra_names}
    aliases = {
        name.asname: name.name for node in nodes if isinstance(node, ast.ImportFrom)
        for name in node.names if name.asname and name.name in names
    }
    for node in nodes:
        if isinstance(node, ast.Assign) and (name := call_name(node.value, aliases)) in names:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = name
    return aliases


def dynamic_import(call, name):
    if name not in ("__import__", "import_module"):
        return None
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return UNRESOLVED_IMPORT


def _relative_module(rel_parts, call, module):
    arg = call.args[1] if len(call.args) > 1 else next(
        (k.value for k in call.keywords if k.arg == "package"), None
    )
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        package = arg.value
    elif (isinstance(arg, ast.Name) and arg.id == "__package__") or (
        isinstance(arg, ast.Attribute) and arg.attr == "parent"
        and isinstance(arg.value, ast.Name) and arg.value.id == "__spec__"
    ):
        package = ".".join(rel_parts[:-1])
    else:
        return UNRESOLVED_IMPORT
    try:
        return resolve_name(module, package)
    except ImportError:
        return UNRESOLVED_IMPORT


def dynamic_modules(rel_parts, call, name, extra_modules=()):
    module = dynamic_import(call, name)
    if module is None:
        return
    if name == "import_module" and module.startswith("."):
        resolved = _relative_module(rel_parts, call, module)
        yield resolved
        if resolved == UNRESOLVED_IMPORT:
            yield module
        return
    if name != "__import__" or module == UNRESOLVED_IMPORT:
        yield module
        return
    if any(isinstance(arg, ast.Starred) for arg in call.args[:4]) or any(k.arg is None for k in call.keywords):
        yield UNRESOLVED_IMPORT
        return
    fromlist = call.args[3] if len(call.args) > 3 else next(
        (k.value for k in call.keywords if k.arg == "fromlist"), None
    )
    if fromlist is None or (isinstance(fromlist, ast.Constant) and fromlist.value is None):
        yield module
        return
    if not isinstance(fromlist, (ast.List, ast.Tuple)):
        yield UNRESOLVED_IMPORT
        return
    names = []
    for item in fromlist.elts:
        if isinstance(item, ast.Constant) and isinstance(item.value, str) and item.value != "*":
            names.append(item.value)
        else:
            yield UNRESOLVED_IMPORT
    yield from _from_modules(rel_parts, module, names, extra_modules)
