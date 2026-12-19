#!/usr/bin/env python3
"""Audit Port bindings, private storage and bounded receipts without importing runtime modules."""

import argparse
import ast
import gc
from inspect import Parameter, Signature
import os
from pathlib import Path
import re

if __package__:
    from ._common import Finding
    from .plugin_sources import _IGNORED_DIRS, _SOURCE_SUFFIXES
else:
    from _common import Finding
    from plugin_sources import _IGNORED_DIRS, _SOURCE_SUFFIXES


ROOT = Path(__file__).resolve().parents[2]
_MCP = "assembly/bbx_mcp.py"
_OBSERVER = "boxes/observer_ui/"
_FIX = "align assembly and the box implementation with the public Port"
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_RESULT_EVIDENCE = {
    "verdict", "intent_aligned", "reviewed_sha", "verified_sha", "out_path", "out",
    "state", "landed_oid", "request_id", "instance_id", "contract_version", "round", "tickets",
}
_COMMAND_EVIDENCE = {
    "delegate": {"ok", "delegation_id", "generation", "state", "child_branch", "lock_header",
                 "frozen_draft_sha", "merged_oid", "takeover_oid"},
    "review": {"review_mode", "repo_head_sha", "head_drifted"},
    "exec": {"repo_head_sha", "head_drifted"},
    "submit": {"lease_index_warning", "job_host_diag_warning", "replayed"},
    "merge-main": {"main_after"},
    "merge-branch": {"main_after"},
}
# Separate literal prefixes so the regex engine can skip unrelated text.
_STORAGE = (
    ("worktree_occ", (".git",), re.compile(r"""\.git(?:/|["']\s*\)?\s*[/,+]\s*["'])bbx\b""")),
    ("worktree_occ", ("git_dir",), re.compile(r"""git_dir\s*[/,]\s*["']bbx["']""")),
    ("worktree_occ", ("common",), re.compile(r"""common(?:_dir)?\s*[/,]\s*["']bbx["']""")),
    ("fact_ledger", ("events/", 'events"', "events'"), re.compile(
        r"""events/|/\s*["']events["']|["']events["']\s*(?:/|\)\.glob)|(?:join|Path)\([^)]*["']events["']""")),
    ("codex_runner", ("pool-state.json", "codex-home", "turn-starts", "turn-stops"),
     re.compile(r"pool-state\.json|codex-home|turn-starts|turn-stops")),
)


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _signature(fn, bound=True):
    """Build binding rules without evaluating annotations or defaults."""
    args = fn.args
    positional = args.posonlyargs + args.args
    required = len(positional) - len(args.defaults)
    params = []
    bound = bound and not any(_name(d) == "staticmethod" for d in fn.decorator_list)
    for index, arg in enumerate(positional):
        if index == 0 and bound:
            continue
        kind = Parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else Parameter.POSITIONAL_OR_KEYWORD
        params.append(Parameter(arg.arg, kind, default=Parameter.empty if index < required else None))
    if args.vararg:
        params.append(Parameter(args.vararg.arg, Parameter.VAR_POSITIONAL))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        params.append(Parameter(arg.arg, Parameter.KEYWORD_ONLY, default=Parameter.empty if default is None else None))
    if args.kwarg:
        params.append(Parameter(args.kwarg.arg, Parameter.VAR_KEYWORD))
    return Signature(params)


def _check_signature(public, actual):
    if public.parameters == actual.parameters:
        return
    # Bind required-only and complete calls at every positional/keyword boundary.
    params = list(public.parameters.values())
    positional = [p for p in params if p.kind <= Parameter.POSITIONAL_OR_KEYWORD]
    for p in params:
        if p.kind in (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD) and not any(
                a.kind == p.kind for a in actual.parameters.values()):
            raise TypeError(f"missing {p}")
    minimum = sum(p.kind == Parameter.POSITIONAL_ONLY and p.default is Parameter.empty for p in positional)
    for count in range(minimum, len(positional) + 1):
        keywords = [p for p in params[count:] if p.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY)]
        args = [None] * count
        required = {p.name: None for p in keywords if p.default is Parameter.empty}
        actual.bind(*args, **required)
        if len(required) != len(keywords):
            actual.bind(*args, **{p.name: None for p in keywords})


def _top_level_tree(source, file, pattern):
    # Patterns start with a literal newline for fast search, including line one.
    if file == _MCP and ";" in source:
        # A later statement on a line can replace a metadata set.
        return _declarations(source, file)
    chunks, end = [], 0
    for match in pattern.finditer("\n" + source):
        start = match.start()
        if file == _MCP and (source.count('"""', end, start) % 2 or source.count("'''", end, start) % 2):
            # An apparent assignment inside a multiline string is data.
            return ast.parse(source, file)
        chunks.extend(("\n" * source.count("\n", end, start), match[0][1:]))
        end = match.end() - 1
    try:
        return ast.parse("".join(chunks), file)
    except SyntaxError:
        # A continuation or multiline literal can extend to column zero.
        return _declarations(source, file)


# Classes without bases cannot declare a Protocol. Only their decorators
# and names matter for receipt discovery.
_PLAIN_CLASS = re.compile(r"^(class \w+:)[ \t]*\n((?:[ \t][^\n]*\n|\n)+)", re.M)


def _contract_ports(source, file, receipts, returns):
    try:
        headers = _PLAIN_CLASS.sub(lambda m: m[1] + " ...\n" + "\n" * m[2].count("\n"), source)
        tree = _declarations(headers, file)
    except SyntaxError:
        # A column-zero comment or literal can interrupt an indented body.
        tree = ast.parse(source, file)
    ports = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        if any(_name(d.func if isinstance(d, ast.Call) else d) == "dataclass" for d in cls.decorator_list):
            receipts.add(cls.name)
        if cls.name.endswith("Port") and any(_name(base) == "Protocol" for base in cls.bases):
            ports[cls.name] = {}
            for fn in cls.body:
                if isinstance(fn, _FUNCTION):
                    ports[cls.name][fn.name] = _signature(fn)
                    returns[cls.name, fn.name] = fn.returns
    return ports


# Signature and metadata checks only need declarations. Preserve line numbers,
# decorators, bases and aliases when eliding indented function bodies.
_BODY = re.compile(r"^((?P<indent>    |)(?:async )?def \w+\([^\n]*?(?:\n(?P=indent)[ \t)][^\n]*?)*?:)"
                   r"[ \t]*(?:#[^\n]*)?\n((?:(?P=indent)[ \t][^\n]*\n|\n)+)", re.M)
_RUNTIME_NAME = re.compile(r"\b(?:rt|runtime|container)\b")
_RUNTIME_ACCESS = re.compile(r"(?:rt|runtime|container)\s*\.")
_IMPORT_ALIAS = re.compile(r"\b(\w+)\s+as\s+(\w+)")
_ASSIGNMENT_BLOCK = r"\w+[ \t]*[:=][^\n]*(?:\n[ \t#)}\]][^\n]*|(?=\n\n)\n)*"
_ASSIGNMENT = re.compile(r"\n" + _ASSIGNMENT_BLOCK)
_BINDING = re.compile(r"(?:^|[;:])[ \t]*" + _ASSIGNMENT_BLOCK, re.M)


def _stub(match):
    return match[1] + " ...\n" + "\n" * match[3].count("\n")


def _declarations(source, file):
    return ast.parse(_BODY.sub(_stub, source + "\n"), file)


def _assembly_tree(source, file, markers):
    def relevant(block):
        return any(marker in block for marker in markers) or _RUNTIME_NAME.search(block)

    # Collect module bindings before filtering functions, including import
    # aliases declared after their callers. Always keep methods for self calls.
    source += "\n"
    blocks, gaps, end = [], [], 0
    for match in _BODY.finditer(source):
        gaps.append(source[end:match.start()])
        blocks.append(match)
        end = match.end()
    gaps.append(source[end:])
    module = "\n".join(gaps)
    for name, alias in _IMPORT_ALIAS.findall(module):
        if name in markers:
            markers.add(alias)
    # A module alias can make any function relevant. Keep the entire module
    # for binding resolution, including continuations at column zero.
    for binding in _BINDING.finditer(module):
        block = binding[0]
        if relevant(block) or block.rstrip().endswith("\\") or block.count("(") > block.count(")"):
            return ast.parse(source, file)
    for index, match in enumerate(blocks):
        if match["indent"] or relevant(match[0]):
            gaps[index] += match[0]
        elif "@" in gaps[index]:
            gaps[index] += _stub(match)
        else:
            gaps[index] += "\n" * match[0].count("\n")
    try:
        return ast.parse("".join(gaps), file)
    except SyntaxError:
        # A column-zero comment or literal can interrupt an indented body.
        return ast.parse(source, file)


_CLASS_HEAD = re.compile(r"^class[ \t]", re.M)


def _exported_function(source, file, name):
    # A staticmethod export needs just its top-level function signature.
    start = source.rfind("\ndef " + name + "(") + 1
    match = _BODY.match(source, start)
    if match and match[1].startswith("def " + name + "("):
        return ast.parse("\n" * source.count("\n", 0, start) + match[1] + " ...", file).body[0]
    return next((fn for fn in _declarations(source, file).body
                 if isinstance(fn, _FUNCTION) and fn.name == name), None)


def _implementations(boxes, ports, types, issues):
    classes, functions = {}, {}
    # Select facades and their mixins by declaration, including static function exports.
    locations, pending = {}, set()
    for file, (source, declarations) in boxes.items():
        box = file.split("/")[1]
        for kind, name in declarations:
            locations[box, name] = file
            if kind == "class" and (name in types or "Port" in source):
                pending.add(file)
    parsed = set()
    while pending:
        file = pending.pop()
        parsed.add(file)
        box = file.split("/")[1]
        try:
            source = boxes[file][0]
            # Bases and static exports resolve through the declaration index.
            if first := _CLASS_HEAD.search(source):
                source = "\n" * source.count("\n", 0, first.start()) + source[first.start():]
            tree = _declarations(source, file)
        except SyntaxError as exc:
            issues.append(Finding(file, exc.lineno, f"cannot scan source: {exc}", _FIX))
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes[box, node.name] = (file, node)
                exports = [n.value.args[0] for n in node.body if isinstance(n, ast.Assign)
                           and isinstance(n.value, ast.Call) and _name(n.value.func) == "staticmethod" and n.value.args]
                for base in node.bases:
                    parent = locations.get((box, _name(base)))
                    if parent and parent not in parsed:
                        pending.add(parent)
                for export in exports:
                    key = box, _name(export)
                    path = locations.get(key)
                    if path and key not in functions:
                        try:
                            fn = _exported_function(boxes[path][0], path, key[1])
                        except SyntaxError as exc:
                            issues.append(Finding(path, exc.lineno, f"cannot scan source: {exc}", _FIX))
                            continue
                        if fn:
                            functions[key] = path, fn
            elif isinstance(node, _FUNCTION):
                functions[box, node.name] = (file, node)

    def methods(box, cls, seen):
        if cls.name in seen:
            return {}
        seen.add(cls.name)
        result = {}
        for base in reversed(cls.bases):
            if parent := classes.get((box, _name(base))):
                result.update(methods(box, parent[1], seen))
        for node in cls.body:
            if isinstance(node, _FUNCTION):
                result[node.name] = (classes[box, cls.name][0], node, True)
            elif (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                  and _name(node.value.func) == "staticmethod" and node.value.args):
                target = functions.get((box, _name(node.value.args[0])))
                if target:
                    result[_name(node.targets[0])] = (*target, False)
        return result

    found = set()
    for (box, name), (file, cls) in classes.items():
        implements = {_name(base) for base in cls.bases} & ports.keys()
        if name in types:
            implements.add(types[name])
        if not implements:
            continue
        available = methods(box, cls, set())
        for port in implements:
            types[name] = port
            found.add(port)
            for method, public in ports[port].items():
                if method not in available:
                    issues.append(Finding(file, cls.lineno, f"{name} missing {port}.{method}", _FIX))
                    continue
                path, fn, bound = available[method]
                try:
                    _check_signature(public, _signature(fn, bound))
                except TypeError as exc:
                    issues.append(Finding(path, fn.lineno, f"{name} incompatible with {port}.{method}: {exc}", _FIX))
    for port in ports.keys() - found:
        issues.append(Finding("boxes/", 1, f"missing implementation of {port}", _FIX))


def _return_names(node):
    """Collect type references without treating literal values as types."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if node.value.isidentifier():
            yield node.value
        else:
            try:
                expression = ast.parse(node.value, mode="eval")
            except SyntaxError:
                return
            yield from _return_names(expression.body)
    elif isinstance(node, ast.Subscript):
        wrapper = _name(node.value)
        if wrapper == "Literal":
            return
        if wrapper == "Annotated" and isinstance(node.slice, ast.Tuple) and node.slice.elts:
            yield from _return_names(node.slice.elts[0])
        else:
            yield from _return_names(node.slice)
    elif isinstance(node, (ast.Name, ast.Attribute)):
        yield _name(node)
    elif isinstance(node, (ast.Tuple, ast.List, ast.BinOp)):
        for child in ast.iter_child_nodes(node):
            yield from _return_names(child)


def _annotation(node, types, receipts):
    if isinstance(node, ast.Constant):
        return types.get(node.value)
    if isinstance(node, ast.Subscript):
        kind = _annotation(node.slice, types, receipts)
        # A collection of receipts is not itself a receipt.
        return None if kind in receipts and _name(node.value) != "Optional" else kind
    if isinstance(node, ast.BinOp):
        return _annotation(node.left, types, receipts) or _annotation(node.right, types, receipts)
    return types.get(_name(node))


def _assembly(files, ports, types, issues, receipts, returns):
    types.update(RuntimeContainer="RuntimeContainer", build_runtime="RuntimeContainer")
    types.update({name: name for name in receipts})
    results = {key: _annotation(annotation, types, receipts) for key, annotation in returns.items()}
    fields, container_methods, imports = {}, {}, {}
    for file, tree in files.items():
        aliases = types.copy()
        imports[file] = aliases
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    name = alias.asname or alias.name
                    if alias.name in receipts and not (stmt.module or "").startswith("contracts.ports"):
                        aliases.pop(name, None)
                    elif alias.name in types:
                        aliases[name] = types[alias.name]
                    elif name in receipts:
                        aliases.pop(name, None)
            elif isinstance(stmt, ast.ClassDef) and stmt.name in receipts:
                aliases.pop(stmt.name, None)
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == "RuntimeContainer":
                fields.update({_name(n.target): _annotation(n.annotation, aliases, receipts)
                               for n in cls.body if isinstance(n, ast.AnnAssign)})
                container_methods.update({fn.name: fn for fn in cls.body if isinstance(fn, _FUNCTION)})
    ports["RuntimeContainer"] = {name: _signature(fn) for name, fn in container_methods.items()}
    runtime_names = dict.fromkeys(("rt", "runtime", "container"), "RuntimeContainer")

    def resolve(node, bindings):
        if type(node) is ast.Name:
            return bindings.get(node.id)
        if isinstance(node, ast.Call):
            return aliases.get(_name(node.func)) or results.get(resolve(node.func, bindings))
        if isinstance(node, ast.Attribute):
            owner = resolve(node.value, bindings)
            if owner == "RuntimeContainer" and node.attr in fields:
                return fields[node.attr]
            if isinstance(owner, tuple) and owner[0] == "RuntimeContainer":
                return owner
            if owner in ports:
                return (owner, node.attr)
        if isinstance(node, ast.IfExp):
            return resolve(node.body, bindings) or resolve(node.orelse, bindings)
        if isinstance(node, ast.BoolOp):
            return resolve(node.values[-1], bindings)
        return None

    leaves = {type(None), str, int, ast.Name, ast.Constant, ast.arg, ast.Load, ast.Store, ast.Del,
              ast.Import, ast.ImportFrom}
    scopes = _FUNCTION + (ast.Lambda,)

    def check_mapping(node, value, bindings):
        if type(value) in leaves and type(value) is not ast.Name:
            return
        kind = resolve(value, bindings)
        if kind in receipts:
            issues.append(Finding(file, node.lineno, f"dictionary revalidation of typed receipt {kind}",
                                  "use dataclass attributes and leave validation to the contract"))

    def scan(node, bindings):
        # Attribute chains have no checks of their own, but their base may call a Port.
        while type(node) is ast.Attribute:
            node = node.value
        node_type = type(node)
        if node_type in leaves:
            return
        if node_type in scopes:
            bindings = bindings.copy()
            for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                bindings[arg.arg] = (_annotation(arg.annotation, aliases, receipts) if arg.annotation
                                     else runtime_names.get(arg.arg))
            if node in container_methods.values():
                bindings["self"] = "RuntimeContainer"
            # Annotations supply bindings. Only walk executable expressions here.
            for default in node.args.kw_defaults + node.args.defaults:
                scan(default, bindings)
            if node_type is ast.Lambda:
                scan(node.body, bindings)
            else:
                for stmt in node.body:
                    scan(stmt, bindings)
                for decorator in node.decorator_list:
                    scan(decorator, bindings)
            return
        elif node_type in (ast.Assign, ast.AnnAssign):
            targets = node.targets if node_type is ast.Assign else [node.target]
            kind = _annotation(node.annotation, aliases, receipts) if node_type is ast.AnnAssign else None
            kind = kind or resolve(node.value, bindings)
            if node.value is not None:
                scan(node.value, bindings)
            for target in targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = kind
                else:
                    scan(target, bindings)
            return
        elif node_type is ast.Subscript:
            check_mapping(node, node.value, bindings)
        elif node_type is ast.Compare:
            for op, value in zip(node.ops, node.comparators):
                if isinstance(op, (ast.In, ast.NotIn)):
                    check_mapping(node, value, bindings)
        elif node_type is ast.Call:
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "keys", "items", "values"}:
                check_mapping(node, node.func.value, bindings)
            elif isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
                check_mapping(node, node.args[0], bindings)
            elif _name(node.func) == "isinstance" and len(node.args) == 2:
                classes = node.args[1]
                choices = classes.elts if isinstance(classes, ast.Tuple) else [classes]
                if any(_name(choice) in {"dict", "Mapping", "MutableMapping"} for choice in choices):
                    check_mapping(node, node.args[0], bindings)
            target = resolve(node.func, bindings)
            if isinstance(target, tuple):
                port, method = target
                try:
                    if method not in ports[port]:
                        raise TypeError("undeclared method")
                    if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
                        raise TypeError("use explicit Port arguments")
                    ports[port][method].bind(*node.args, **{k.arg: k.value for k in node.keywords})
                except TypeError as exc:
                    issues.append(Finding(file, node.lineno, f"{port}.{method}: {exc}", _FIX))
        # Follow parser fields in order without building iterators for each node.
        for field in node._fields:
            value = getattr(node, field)
            if type(value) is list:
                for child in value:
                    if type(child) not in leaves and isinstance(child, ast.AST):
                        scan(child, bindings)
            elif type(value) not in leaves and isinstance(value, ast.AST):
                scan(value, bindings)

    for file, tree in files.items():
        aliases = imports[file]
        scan(tree, runtime_names.copy())


def _mcp_findings(tree):
    sets, commands = {}, {}

    def keys(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.Name):
            return sets.get(node.id, set())
        if isinstance(node, ast.Call) and _name(node.func) in ("set", "frozenset") and node.args:
            return keys(node.args[0])
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return keys(node.left) | keys(node.right)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return set().union(*(keys(item) for item in node.elts))
        if isinstance(node, ast.Starred):
            return keys(node.value)
        return set()

    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            name = _name(stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target)
            if name == "_COMMAND_METADATA":
                commands.clear()
                if isinstance(stmt.value, ast.Dict):
                    for key, value in zip(stmt.value.keys, stmt.value.values):
                        if isinstance(key, ast.Constant) and isinstance(key.value, str):
                            commands[key.value] = (value.lineno, keys(value))
            elif name:
                sets[name] = keys(stmt.value)

    fix = "retain verdict and handoff evidence in the bounded receipt projection"
    if missing := _RESULT_EVIDENCE - sets.get("_RESULT_METADATA", set()):
        yield Finding(_MCP, 1, f"MCP _RESULT_METADATA missing handoff keys: {sorted(missing)}", fix)
    for command, required in _COMMAND_EVIDENCE.items():
        line, retained = commands.get(command, (1, set()))
        if missing := required - retained:
            yield Finding(_MCP, line, f"MCP _COMMAND_METADATA[{command!r}] missing handoff keys: {sorted(missing)}", fix)


_LITERALS = re.compile(r"""\b(?:const|let|var)\s+(\w+)\s*=\s*(["'][^"'\n]+["'])\s*;""")
_LAUNCH = re.compile(r"\b(exec(?:File)?|spawn|fork|queryJSON)(?:Sync|Async)?\s*\(\s*([^,\n]+)")
_BBX_PATH = re.compile(r"""["'`](?:[^"'`]*/)?bbx["'`]""")
_BBX_NAME = re.compile(r"(?:bin|(?:resolve)?(?:bbx|runtime)(?:Bin|Path)?(?:\(\))?|process\.env\.BBX_RUNTIME_BIN)", re.I)


def _observer_launches(file, source):
    literals = dict(_LITERALS.findall(source))
    for match in _LAUNCH.finditer(source):
        command = match[2].strip()
        if match[1] == "queryJSON" and (command.startswith("[") or source[:match.start()].endswith("function ")):
            continue
        command = literals.get(command, command)
        if _BBX_PATH.fullmatch(command) or _BBX_NAME.fullmatch(command):
            continue
        yield Finding(file, source.count("\n", 0, match.start()) + 1,
                      f"observer launches {command}", "invoke bbx status only")


def _boundaries(file, source):
    lines = None
    for owner, markers, pattern in _STORAGE:
        if owner == "fact_ledger" and "events" not in source:
            continue
        if file.startswith(f"boxes/{owner}/"):
            continue
        if not any(marker in source for marker in markers):
            continue
        for match in pattern.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            if lines is None:
                lines = source.splitlines()
            text = lines[line - 1]
            if text.lstrip().startswith(("#", "//")):
                continue
            # The guard computes a sandbox exclusion without reading the runner directory.
            if (file == "boxes/security_guard/policy.py"
                    and text.strip() == 'denied.discard(os.path.abspath(config_dir / "codex-home"))'):
                continue
            yield Finding(file, line, f"private storage owned by boxes/{owner}", "use its public Port")
    if file.startswith(_OBSERVER):
        yield from _observer_launches(file, source)


def _sources(directory, prefix, issues, production=True):
    # Observer Python files are forbidden even under hidden or fixture directories.
    observer = prefix.startswith(_OBSERVER)
    children = []
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda item: item.name):
            name = entry.name
            file = prefix + name
            if observer and name.endswith(".py"):
                issues.append(Finding(file, 1, "observer_ui must contain zero Python files",
                                      "use bbx status --observer"))
            if entry.is_dir(follow_symlinks=False):
                include = production and name not in _IGNORED_DIRS and not name.startswith(".")
                if include or observer:
                    children.append((entry.path, file + "/", include))
            elif production and entry.is_file(follow_symlinks=False):
                suffix = os.path.splitext(name)[1]
                if suffix in _SOURCE_SUFFIXES or (not suffix and prefix.endswith("/hooks/")):
                    yield file, entry.path, suffix
    for path, child, include in children:
        yield from _sources(path, child, issues, include)


def _layer_sources(root, issues):
    contracts = root / "contracts"
    ports = contracts / "ports"
    if not contracts.is_symlink() and not ports.is_symlink() and ports.is_dir():
        for file, path, suffix in _sources(ports, "contracts/ports/", issues):
            if file.endswith("_contract.py"):
                yield file, path, suffix
    for name in ("boxes", "assembly"):
        layer = root / name
        if not layer.is_symlink() and layer.is_dir():
            yield from _sources(layer, name + "/", issues)


def scan_repository(root: Path) -> list[Finding]:
    # Avoid collecting short-lived syntax trees during the scan.
    enabled = gc.isenabled()
    if enabled:
        gc.disable()
    try:
        return _scan_repository(root)
    finally:
        if enabled:
            gc.enable()


def _scan_repository(root: Path) -> list[Finding]:
    issues, ports, assembly, boxes = [], {}, {}, {}
    receipts, returns = set(), {}
    for file, path, suffix in _layer_sources(root, issues):
        try:
            with open(path, "rb", buffering=0) as stream:
                source = stream.read().decode("utf-8")
            if "\r" in source:
                source = source.replace("\r\n", "\n").replace("\r", "\n")
            if file.startswith(("assembly/", "boxes/")):
                issues.extend(_boundaries(file, source))
            if suffix == ".py":
                if file.startswith("boxes/"):
                    # Keep standalone functions for staticmethod exports and
                    # classes for transitive mixins, even without a Port name.
                    declarations = re.findall(r"\n(class|def)\s+(\w+)", "\n" + source)
                    if declarations:
                        boxes[file] = source, declarations
                elif file.startswith("assembly/"):
                    assembly[file] = source
                elif file.startswith("contracts/"):
                    ports.update(_contract_ports(source, file, receipts, returns))
        except (OSError, ValueError, SyntaxError) as exc:
            issues.append(Finding(file, getattr(exc, "lineno", 1), f"cannot scan source: {exc}", _FIX))

    # Resolve across all contract files, including nested and forward references.
    receipts.intersection_update(name for annotation in returns.values() for name in _return_names(annotation))
    types = {port: port for port in ports}
    for port in ports:
        for suffix in ("", "Engine", "Impl"):
            types[port.removesuffix("Port") + suffix] = port
    _implementations(boxes, ports, types, issues)
    trees = {}
    markers = (*types, *receipts, "RuntimeContainer", "build_runtime")
    for file, source in assembly.items():
        try:
            present = {name for name in markers if name in source}
            if present or any(m.start() == 0 or source[m.start() - 1] not in "'\""
                              for m in _RUNTIME_ACCESS.finditer(source)):
                trees[file] = _assembly_tree(source, file, present)
            if file == _MCP:
                metadata = trees.get(file) or _top_level_tree(source, file, _ASSIGNMENT)
                issues.extend(_mcp_findings(metadata))
        except SyntaxError as exc:
            issues.append(Finding(file, exc.lineno, f"cannot scan source: {exc}", _FIX))
    _assembly(trees, ports, types, issues, receipts, returns)
    return sorted(issues, key=lambda issue: (issue.file, issue.line, issue.invariant))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    issues = scan_repository(parser.parse_args(argv).root)
    for issue in issues:
        print(issue.format("handoff-contracts"))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
