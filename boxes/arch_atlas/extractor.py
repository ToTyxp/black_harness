"""Extract public interfaces and cross-module dependencies from a committed snapshot."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import tokenize
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

from contracts.atlas_contract import DependencyEdge, ExportedSymbol, ModuleSurface, StructuralSnapshot, TopologyViolation
from vocab import parse_commit_oid

_JS = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}
_OTHER_SOURCE = set("""
    .c .cc .cpp .cxx .h .hh .hpp .cs .css .dart .ex .exs .fs .fsx .go .groovy
    .hcl .html .java .jl .kt .kts .less .lua .m .mm .ml .mli .nim .php .pl .pm
    .proto .r .rb .rs .scala .scss .sh .sql .svelte .swift .tf .vue .zig
""".split())
_SOURCE_SUFFIXES = _JS | _OTHER_SOURCE | {".py"}
_IGNORED_DIRS = {
    "__pycache__", "__tests__", "coverage", "dist", "doc", "docs", "examples",
    "node_modules", "test", "tests", "vendor",
}
_WORKSPACES = {"src", "packages", "apps"}
_BBX_LAYERS = ("vocab", "contracts", "boxes", "assembly")
_JS_TOKEN = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|"""
    r"""`(?:\\[\s\S]|[^`\\])*`|[A-Za-z_$][\w$]*|=>|\.\.\.|[^\s]"""
)
_JS_NAME = re.compile(r"[A-Za-z_$][\w$]*")
_JS_REGEX = re.compile(r"/(?:\\[^\r\n]|\[(?:\\[^\r\n]|[^\]\\\r\n])*\]|[^/\\[\r\n])+/[dgimsuvy]*")
_REGEX_PREFIX = {"(", "[", "{", "=", ":", ",", "=>", ";", "!", "?", "&", "|", "return", "throw", "case"}
_JS_DECLARATIONS = {"async", "class", "const", "enum", "function", "interface", "let", "type", "var"}
_BOUNDARY = re.compile(r"^(.+):(\d+): \[box-boundary\] (.*?)(?: -> Fix: .*)?$")


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source_files(root: Path) -> list[str]:
    paths = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(
            name for name in dirs
            if name not in _IGNORED_DIRS and not name.startswith(".")
            and not (Path(directory) / name).is_symlink()
        )
        for name in files:
            path = Path(directory) / name
            if (
                path.suffix.lower() in _SOURCE_SUFFIXES
                and not name.startswith((".", "test_"))
                and not name.endswith(("_test.py", "_test.go"))
                and not {".test", ".spec"}.intersection(path.suffixes[:-1])
                and not path.is_symlink() and path.is_file()
            ):
                paths.append(path.relative_to(root).as_posix())
    return sorted(paths)


def _module_root(path: str, bbx: bool) -> str | None:
    parts = path.split("/")
    if bbx:
        if parts[0] == "boxes":
            return "/".join(parts[:2]) if len(parts) >= 3 else None
        return parts[0] if parts[0] in _BBX_LAYERS and len(parts) > 1 else None
    if len(parts) == 1:
        return "."
    if parts[0] in _WORKSPACES and len(parts) >= 3:
        return "/".join(parts[:2])
    return parts[0]


def _module_id(root: str) -> str:
    if root == ".":
        return root
    return ".".join(part.replace("%", "%25").replace(".", "%2E") for part in root.split("/"))


def _module_paths(root: Path, paths: list[str], bbx: bool) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = defaultdict(list)
    if bbx:
        for layer in ("vocab", "contracts", "assembly"):
            groups[layer] = []
        for box in (root / "boxes").iterdir():
            if box.is_dir() and not box.is_symlink() and not box.name.startswith(".") and box.name not in _IGNORED_DIRS:
                groups[f"boxes/{box.name}"] = []
    for path in paths:
        group = _module_root(path, bbx)
        if group is not None:
            groups[group].append(path)
    return dict(sorted(groups.items())) or {".": []}


def _python_module(path: str) -> str:
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _assignment(node: ast.AST) -> Iterator[tuple[str, ast.AST | None]]:
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                yield target.id, node.value
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
        yield node.target.id, node.value


def _module_statements(tree: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(tree):
        if isinstance(child, ast.stmt):
            yield child
        if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)) and not isinstance(
            child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            yield from _module_statements(child)


@dataclass(frozen=True)
class _Import:
    name: str
    line: int
    kind: str
    members: tuple[str, ...] = ()


@dataclass
class _PythonFile:
    declarations: dict[str, list[ExportedSymbol]]
    aliases: dict[str, tuple[str, str]]
    exports: tuple[str, ...] | None
    imports: list[_Import]


def _qualified_from(path: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = _python_module(path).split(".")
    if not path.endswith("/__init__.py"):
        package.pop()
    prefix = package[: max(0, len(package) - node.level + 1)]
    return ".".join(prefix + (node.module.split(".") if node.module else []))


def _ast_symbol(name: str, kind: str, signature: str, path: str, node: ast.AST) -> ExportedSymbol:
    return ExportedSymbol(name, kind, signature, path, node.lineno, node.end_lineno)


def _python_function(name: str, path: str, node: ast.FunctionDef | ast.AsyncFunctionDef, kind: str) -> ExportedSymbol:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    suffix = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    params = getattr(node, "type_params", ())
    generics = "[" + ", ".join(map(ast.unparse, params)) + "]" if params else ""
    decorators = [
        f"@{ast.unparse(decorator)} " for decorator in node.decorator_list
        if ast.unparse(decorator).rsplit(".", 1)[-1] in {"classmethod", "staticmethod", "property", "overload", "setter", "deleter"}
    ]
    return _ast_symbol(
        name, kind, f"{''.join(decorators)}{prefix} {name}{generics}({ast.unparse(node.args)}){suffix}", path, node,
    )


def _python_declaration(path: str, node: ast.AST) -> Iterator[ExportedSymbol]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        yield _python_function(node.name, path, node, "function")
    elif isinstance(node, ast.ClassDef):
        bases = ", ".join(map(ast.unparse, [*node.bases, *node.keywords]))
        params = getattr(node, "type_params", ())
        generics = "[" + ", ".join(map(ast.unparse, params)) + "]" if params else ""
        header = f"class {node.name}{generics}" + (f"({bases})" if bases else "")
        yield _ast_symbol(node.name, "class", header, path, node)
        for method in node.body:
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and not method.name.startswith("_"):
                yield _python_function(f"{node.name}.{method.name}", path, method, "method")
    elif isinstance(node, (ast.Assign, ast.AnnAssign)):
        for name, value in _assignment(node):
            annotation = f": {ast.unparse(node.annotation)}" if isinstance(node, ast.AnnAssign) else ""
            if isinstance(value, ast.Constant) and name.isupper():
                annotation += f" = {ast.unparse(value)}"
            yield _ast_symbol(name, "variable", name + annotation, path, node)
            if name == "BBX_SUBCOMMANDS" and isinstance(value, ast.Dict):
                for key, spec in zip(value.keys, value.values):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        yield _ast_symbol(key.value, "cli_subcommand", ast.unparse(spec), path, key)
    elif isinstance(node, getattr(ast, "TypeAlias", ())):
        yield _ast_symbol(node.name.id, "type", ast.unparse(node), path, node)


def _python_file(root: Path, path: str) -> _PythonFile:
    with tokenize.open(root / path) as stream:
        tree = ast.parse(stream.read(), filename=path)
    declarations: dict[str, list[ExportedSymbol]] = defaultdict(list)
    aliases: dict[str, tuple[str, str]] = {}
    imports = []
    exports = None
    for node in _module_statements(tree):
        for name, value in _assignment(node):
            if name == "__all__" and isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                names = tuple(item.value for item in value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str))
                exports = (*exports, *names) if exports is not None and isinstance(node, ast.AugAssign) else names
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                imports.append(_Import(alias.name, node.lineno, "python_import", ("",)))
                aliases[bound] = (alias.name, "")
        elif isinstance(node, ast.ImportFrom):
            base = _qualified_from(path, node)
            imports.append(_Import(base, node.lineno, "python_import", tuple(alias.name for alias in node.names)))
            for alias in node.names:
                aliases[alias.asname or alias.name] = (base, alias.name)
        for symbol in _python_declaration(path, node):
            declarations[symbol.name.split(".", 1)[0]].append(symbol)
    return _PythonFile(declarations, aliases, exports, imports)


def _python_exports(
    path: str, name: str, files: dict[str, _PythonFile], by_name: dict[str, str], seen: set[tuple[str, str]],
) -> Iterator[ExportedSymbol]:
    if (path, name) in seen:
        return
    seen.add((path, name))
    parsed = files[path]
    if name in parsed.declarations:
        yield from parsed.declarations[name]
    elif name in parsed.aliases:
        base, original = parsed.aliases[name]
        if base in by_name and original:
            resolved = list(_python_exports(by_name[base], original, files, by_name, seen))
            for symbol in resolved:
                yield ExportedSymbol(
                    name + symbol.name.removeprefix(original), symbol.kind,
                    symbol.signature, symbol.rel_path, symbol.line, symbol.end_line,
                )
            if resolved:
                return
        # An explicit export can name a module or an external declaration.
        dependency = next((entry for entry in parsed.imports if entry.name == base and original in entry.members), None)
        if dependency is not None:
            qualified = ".".join(filter(None, (base, original)))
            yield ExportedSymbol(name, "reexport", f"{name} = {qualified}", path, dependency.line, dependency.line)


def _tokens(source: str) -> list[tuple[str, int]]:
    tokens = []
    offset = 0
    line = 1
    while match := _JS_TOKEN.search(source, offset):
        line += source.count("\n", offset, match.start())
        value = match.group()
        if value == "/" and (not tokens or tokens[-1][0] in _REGEX_PREFIX):
            if regex := _JS_REGEX.match(source, match.start()):
                match, value = regex, regex.group()
        if not value.startswith(("//", "/*")):
            tokens.append((value, line))
        line += value.count("\n")
        offset = match.end()
    return tokens


def _string(token: str) -> str | None:
    return token[1:-1] if token.startswith(("'", '"')) else None


def _top_level(values: list[str], start: int = 0) -> Iterator[int]:
    stack = []
    closing = {"(": ")", "[": "]", "{": "}"}
    for i in range(start, len(values)):
        value = values[i]
        if not stack:
            yield i
        if value in closing:
            stack.append(closing[value])
        elif stack and value == stack[-1]:
            stack.pop()


def _js_declaration(values: list[str], start: int) -> tuple[str, str, int] | None:
    first = values[start:start + 3]
    if first[:2] == ["async", "function"]:
        name_index, kind = start + 2, "function"
    elif first and first[0] in _JS_DECLARATIONS - {"async"}:
        name_index, kind = start + 1, first[0]
    else:
        return None
    if values[name_index:name_index + 1] == ["*"]:
        name_index += 1
    named = name_index < len(values) and _JS_NAME.fullmatch(values[name_index])
    name = values[name_index] if named else "default"
    scan = name_index + bool(named)
    end = len(values)
    for i in _top_level(values, scan):
        value = values[i]
        body = value == "{" and (kind == "class" or kind == "function" and values[i - 1] not in {":", "|", "&"})
        if value in {";", "export", "import"} or body:
            end = i
            break
        if kind in {"const", "let", "var"} and value == "=":
            for j in _top_level(values, i + 1):
                if values[j] == "=>":
                    return name, kind, j + 1
                if values[j] in {";", "export", "import", "=", ","}:
                    break
            end = i
            break
        if value == "," and kind in {"const", "let", "var"}:
            end = i
            break
        if kind in {"interface", "enum"} and value == "{":
            indices = _top_level(values, i)
            next(indices)
            end = next(indices, len(values))
            break
    return name, kind, max(start + 1, end)


def _js_export_list(values: list[str], start: int) -> tuple[list[tuple[str, str]], str]:
    if values[start] == "*":
        alias = values[start + 2] if values[start + 1:start + 2] == ["as"] and start + 2 < len(values) else "*"
        end = start + (1 if alias == "*" else 3)
        names = [("*", alias)]
    else:
        end = next((j for j in range(start + 1, len(values)) if values[j] == "}"), start) + 1
        entries = " ".join(values[start + 1:end - 1]).split(",")
        names = [(parts[-3] if len(parts) > 2 and parts[-2] == "as" else parts[-1], parts[-1])
                 for entry in entries if (parts := entry.split())]
    origin = _string(values[end + 1]) if values[end:end + 1] == ["from"] and end + 1 < len(values) else None
    return names, origin or ""


def _js_file(root: Path, path: str) -> tuple[list[ExportedSymbol], list[_Import]]:
    tokens = _tokens((root / path).read_text(encoding="utf-8-sig", errors="replace"))
    values = [value for value, _ in tokens]
    symbols: list[ExportedSymbol] = []
    imports = []
    top = list(_top_level(values))
    local = {}
    for i in top:
        if values[i] in _JS_DECLARATIONS and (declaration := _js_declaration(values, i)):
            name, kind, end = declaration
            local[name] = ExportedSymbol(name, kind, " ".join(values[i:end]), path, tokens[i][1], tokens[end - 1][1])
    for i in top:
        value, line = tokens[i]
        following = values[i + 1:i + 6]
        if value in {"import", "export"}:
            if value == "import" and following and _string(following[0]) is not None:
                imports.append(_Import(_string(following[0]), line, "js_import"))
            elif value == "import" or following[:1] in (["*"], ["{"]) or following[:2] == ["type", "{"]:
                for j in _top_level(values, i + 1):
                    if values[j] == "from" and j + 1 < len(values) and (name := _string(values[j + 1])) is not None:
                        imports.append(_Import(name, line, "js_import"))
                        break
                    if values[j] in {";", "import", "export", "const", "let", "var"}:
                        break
        if (value in {"require", "import"} and values[i - 1:i] != ["."] and len(following) >= 3
                and following[0] == "(" and following[2] == ")"):
            if (name := _string(following[1])) is not None:
                imports.append(_Import(name, line, "js_require" if value == "require" else "js_import"))
        if value == "app" and len(following) >= 4 and following[:1] == ["."] and following[2] == "(":
            route = _string(following[3])
            if route and route.startswith("/") and following[1] in {"page", "api"}:
                method = "GET"
                commas = 0
                for j in _top_level(values, i + 4):
                    if values[j] == ")":
                        break
                    if values[j] == ",":
                        commas += 1
                        if commas == 2 and j + 1 < len(values):
                            method = _string(values[j + 1]) or method
                            break
                name = f"{method} {route}"
                symbols.append(ExportedSymbol(name, "route", f"{name} ({following[1]})", path, line, line))
        # CommonJS packages commonly assign named exports directly.
        if value == "exports" and len(following) >= 4 and following[0] == "." and following[2] == "=":
            name = following[1]
            symbol = local.get(following[3])
            if symbol:
                symbols.append(replace(symbol, name=name))
            else:
                symbols.append(ExportedSymbol(name, "export", f"exports.{name}", path, line, line))
        elif value == "exports" and values[i - 2:i] == ["module", "."] and following[:1] == ["="]:
            if following[1:2] == ["{"]:
                for j in _top_level(values, i + 3):
                    if values[j] == "}":
                        break
                    if values[j - 1] not in {"{", ","}:
                        continue
                    name = _string(values[j]) or values[j]
                    if not _JS_NAME.fullmatch(name):
                        continue
                    binding = values[j + 2] if values[j + 1:j + 2] == [":"] and j + 2 < len(values) else name
                    symbol = local.get(binding)
                    symbols.append(replace(symbol, name=name) if symbol else ExportedSymbol(name, "export", f"exports.{name}", path, tokens[j][1], tokens[j][1]))
            else:
                binding = local.get(following[1]) if len(following) > 1 else None
                symbols.append(replace(binding, name="default") if binding else ExportedSymbol("default", "export", "module.exports", path, line, line))
        if value != "export" or not following:
            continue
        default = following[0] == "default"
        start = i + 1 + default
        if values[start:start + 1] == ["declare"]:
            start += 1
        declaration = _js_declaration(values, start) if start < len(values) else None
        if declaration and not (following[:2] == ["type", "{"]):
            name, kind, end = declaration
            symbols.append(ExportedSymbol(
                "default" if default else name, kind, " ".join(values[start:end]), path, line, tokens[end - 1][1],
            ))
        elif default:
            symbol = local.get(values[start]) if start < len(values) else None
            if symbol:
                symbols.append(replace(symbol, name="default"))
            else:
                symbols.append(ExportedSymbol("default", "export", "export default", path, line, line))
        elif following[0] in {"{", "*"} or following[:2] == ["type", "{"]:
            start += following[0] == "type"
            names, origin = _js_export_list(values, start)
            for original, name in names:
                symbol = local.get(original) if not origin else None
                if symbol:
                    symbols.append(replace(symbol, name=name))
                else:
                    signature = f"export {name}" if not origin else f"export {original} as {name} from {origin}"
                    symbols.append(ExportedSymbol(name, "export", signature, path, line, line))
    return symbols, imports


def _resolve(name: str, separator: str, names: dict[str, str]) -> str | None:
    while name:
        if name in names:
            return names[name]
        name, _, _ = name.rpartition(separator)
    return None


def _dependencies(
    groups: dict[str, list[str]], python: dict[str, _PythonFile], javascript: dict[str, tuple[list[ExportedSymbol], list[_Import]]],
    root: Path,
) -> tuple[tuple[DependencyEdge, ...], list[TopologyViolation]]:
    python_names = {}
    js_names = {}
    for group, paths in groups.items():
        module = _module_id(group)
        python_names[group.replace("/", ".")] = module
        js_names[group] = module
        if group.startswith("src/"):
            python_names.setdefault(group.removeprefix("src/").replace("/", "."), module)
        package = root / group / "package.json"
        if package.is_file() and not package.is_symlink():
            try:
                name = json.loads(package.read_text(encoding="utf-8")).get("name")
                if isinstance(name, str) and name:
                    js_names.setdefault(name, module)
            except (ValueError, AttributeError):
                pass
        for path in paths:
            if path in python:
                python_names[_python_module(path)] = module
                if path.startswith("src/"):
                    python_names.setdefault(_python_module(path.removeprefix("src/")), module)
            if path in javascript:
                js_names[path] = module
                js_names[posixpath.splitext(path)[0]] = module
    edges: dict[tuple[str, str, str], DependencyEdge] = {}
    edge_symbols: dict[tuple[str, str, str], set[str]] = {}
    violations = []
    for group, paths in groups.items():
        source = _module_id(group)
        for path in paths:
            imports = python[path].imports if path in python else javascript.get(path, ([], []))[1]
            for entry in imports:
                targets: dict[str, tuple[list[str], list[str]]] = defaultdict(lambda: ([], []))
                if entry.kind == "python_import":
                    for member in entry.members or ("",):
                        qualified = ".".join(filter(None, (entry.name, member)))
                        target = _resolve(qualified, ".", python_names)
                        if target is not None:
                            priv, syms = targets[target]
                            priv.extend(part for part in qualified.split(".") if part.startswith("_"))
                            sym = member or entry.name.rsplit(".", 1)[-1]
                            if sym and sym != "*" and not sym.startswith("_"):
                                syms.append(sym)
                else:
                    name = entry.name
                    if name.startswith(("./", "../")):
                        name = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
                    target = _resolve(name, "/", js_names)
                    if target is not None:
                        _, syms = targets[target]
                        syms.extend(m for m in entry.members if m and m != "*")
                for target, (private, syms) in targets.items():
                    if target == source:
                        continue
                    key = (source, target, entry.kind)
                    if private:
                        names = ", ".join(sorted(set(private)))
                        violations.append(TopologyViolation(
                            "private_leak", "warning", source, target, f"Cross-module private import: {names}", path, entry.line,
                        ))
                    prev_edge = edges.get(key)
                    prev_syms = edge_symbols.setdefault(key, set())
                    prev_syms.update(syms)
                    if prev_edge is None or (private and not prev_edge.violation_rule):
                        edges[key] = DependencyEdge(
                            f"edge-{digest(key)}", source, target,
                            "require" if entry.kind == "js_require" else "import", entry.kind,
                            entry.line, "private_leak" if private else "",
                        )
    final_edges = []
    for key in sorted(edges):
        edge = edges[key]
        names = sorted(edge_symbols.get(key, ()))
        if names:
            short = ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")
            if len(short) > 36:
                short = short[:33].rstrip(", ") + "…"
            edge = DependencyEdge(
                edge.edge_id, edge.source_id, edge.target_id, short, edge.kind, edge.line, edge.violation_rule,
            )
        final_edges.append(edge)
    return tuple(final_edges), violations


def _cycles(outgoing: dict[str, set[str]]) -> Iterator[list[str]]:
    """Find strongly connected components with an iterative Tarjan traversal."""
    indices: dict[str, int] = {}
    low = {}
    active: set[str] = set()
    stack: list[str] = []
    for start in outgoing:
        if start in indices:
            continue
        frames = [(start, iter(sorted(outgoing[start])))]
        while frames:
            node, children = frames[-1]
            if node not in indices:
                indices[node] = low[node] = len(indices)
                stack.append(node)
                active.add(node)
            for child in children:
                if child not in indices:
                    frames.append((child, iter(sorted(outgoing[child]))))
                    break
                if child in active:
                    low[node] = min(low[node], indices[child])
            else:
                frames.pop()
                if frames:
                    parent = frames[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == indices[node]:
                    component = []
                    while True:
                        member = stack.pop()
                        active.remove(member)
                        component.append(member)
                        if member == node:
                            break
                    if len(component) > 1:
                        yield sorted(component)


def _boundary_violations(root: Path, bbx: bool) -> Iterator[TopologyViolation]:
    script = root / "scripts/checks/check_box_boundaries.py"
    if not script.is_file() or script.resolve() != script:
        return
    result = subprocess.run(
        ["python3", "-B", str(script), "--root", str(root)], cwd=root,
        capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=60,
    )
    matches = [match for line in result.stdout.splitlines() if (match := _BOUNDARY.fullmatch(line))]
    if result.returncode not in {0, 1} or (result.returncode and not matches):
        raise RuntimeError(f"Box boundary checker failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    for match in matches:
        path, line, message = match.groups()
        subject = _module_id(_module_root(path, bbx) or path)
        imported = re.search(r"import '([^']+)'", message)
        target = ""
        if imported:
            prefix = imported[1].split(".")
            target = ".".join(prefix[:2] if prefix[0] == "boxes" else prefix[:1])
        yield TopologyViolation("box_boundary", "error", subject, target, message, path, int(line))


def _repository_origin(repo_root: Path) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=10, env=env,
    )
    if result.returncode:
        return ""
    url = result.stdout.strip()
    if url.lower().startswith(("https://", "http://")):
        parts = urlsplit(url)
        return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment=""))
    return url


def _surface(
    group: str, paths: list[str], python: dict[str, _PythonFile], python_names: dict[str, str],
    javascript: dict[str, tuple[list[ExportedSymbol], list[_Import]]], flags: set[str],
    incidents: list[tuple[str, str]], fallback: bool,
) -> ModuleSurface:
    facade = f"{group}/__init__.py" if group != "." else "__init__.py"
    py_paths = [path for path in paths if path in python]
    if py_paths and (facade not in python or python[facade].exports is None):
        flags.add("missing_all")

    symbols = []
    for path in [facade] if facade in python else py_paths:
        parsed = python[path]
        names = parsed.exports
        if names is None:
            bindings = parsed.declarations.keys() | parsed.aliases.keys() if path == facade else parsed.declarations.keys()
            names = tuple(sorted(name for name in bindings if not name.startswith("_")))
        for name in names:
            symbols.extend(_python_exports(path, name, python, python_names, set()))
    for path in paths:
        if path in python:
            for declarations in python[path].declarations.values():
                symbols.extend(symbol for symbol in declarations if symbol.kind == "cli_subcommand")
        elif path in javascript:
            symbols.extend(javascript[path][0])

    # Keep distinct declarations in the inventory without hashing their line anchors.
    symbols = sorted(set(symbols), key=lambda item: (item.name, item.kind, item.signature, item.rel_path, item.line, item.end_line))
    surface = sorted({(item.name, item.kind, item.signature) for item in symbols})
    if len(surface) > 20:
        flags.add("wide_surface")
    module_fingerprint = digest([surface, sorted(flags), incidents, digest(paths) if fallback else ""])
    source = facade if facade in python else paths[0] if paths else ""
    anchor = min((item for item in symbols if item.rel_path == source), key=lambda item: item.line, default=None)
    module = _module_id(group)
    layer, _, label = group.partition("/")
    if not label:
        label = group
    return ModuleSurface(
        module, label, layer, group, tuple(symbols), source, anchor.line if anchor else 0, anchor.end_line if anchor else 0,
        len(surface), module_fingerprint, tuple(sorted(flags)),
    )


def extract_structural_snapshot(snapshot_dir: Path, *, repo_root: Path, head_oid: str) -> StructuralSnapshot:
    root = snapshot_dir.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    head = parse_commit_oid(head_oid, phase="atlas")
    bbx = all((root / name).is_dir() and not (root / name).is_symlink() for name in _BBX_LAYERS)
    groups = _module_paths(root, _source_files(root), bbx)
    paths = sorted(path for paths in groups.values() for path in paths)
    python = {path: _python_file(root, path) for path in paths if Path(path).suffix == ".py"}
    python_names = {_python_module(path): path for path in python}
    python_names.update({_python_module(path.removeprefix("src/")): path for path in python if path.startswith("src/")})
    javascript = {path: _js_file(root, path) for path in paths if Path(path).suffix.lower() in _JS}
    layout = "bbx" if bbx else "generic"
    language = "mixed" if python and javascript else "python" if python else "typescript" if javascript else "fallback_paths"
    path_hash = digest(paths) if language == "fallback_paths" else ""

    edges, violations = _dependencies(groups, python, javascript, root)
    outgoing: dict[str, set[str]] = {_module_id(group): set() for group in groups}
    incoming: dict[str, set[str]] = {_module_id(group): set() for group in groups}
    flags: dict[str, set[str]] = defaultdict(set)
    incidents: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for edge in edges:
        outgoing[edge.source_id].add(edge.target_id)
        incoming[edge.target_id].add(edge.source_id)
        for endpoint in (edge.source_id, edge.target_id):
            incidents[endpoint].append((edge.edge_id, edge.violation_rule))
        if edge.violation_rule:
            flags[edge.source_id].add(edge.violation_rule)
    for cycle in _cycles(outgoing):
        for member in cycle:
            flags[member].add("cycle_dependency")
        violations.append(TopologyViolation("cycle_dependency", "error", cycle[0], "", "Dependency cycle among " + ", ".join(cycle)))
    for module, targets in outgoing.items():
        if len(targets) > 7:
            flags[module].add("high_fan_out")
        if not targets and not incoming[module]:
            flags[module].add("orphan_module")

    modules = tuple(
        _surface(group, paths, python, python_names, javascript, flags[_module_id(group)],
                 incidents[_module_id(group)], language == "fallback_paths")
        for group, paths in groups.items()
    )
    violations.extend(_boundary_violations(root, bbx))
    fingerprint = digest([
        layout, language, path_hash,
        [(module.module_id, module.module_fingerprint) for module in modules],
        [(edge.edge_id, edge.violation_rule) for edge in edges],
    ])
    repo_url = _repository_origin(repo_root)
    return StructuralSnapshot(
        head, repo_root.resolve().name, repo_url, bool(repo_url), layout, language, fingerprint, path_hash,
        modules, edges, tuple(sorted(set(violations), key=lambda v: (v.rule_id, v.subject_id, v.target_id, v.source_path, v.line, v.message))),
    )
