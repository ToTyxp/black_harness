#!/usr/bin/env python3
"""Audit Port bindings, private storage and typed receipts without importing runtime modules."""

import ast
import gc
from inspect import Parameter, Signature
import os
from pathlib import Path
import re

if __package__:
    from ._common import Finding, run_repository_gate
    from .plugin_sources import _IGNORED_DIRS, _SOURCE_SUFFIXES
else:
    from _common import Finding, run_repository_gate
    from plugin_sources import _IGNORED_DIRS, _SOURCE_SUFFIXES


ROOT = Path(__file__).resolve().parents[2]
_OBSERVER = "bbx-observer/"
_FIX = "align assembly and the box implementation with the public Port"
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
# Separate literal prefixes so the regex engine can skip unrelated text.
_STORAGE = (
    ("worktree_occ", (".git",), re.compile(r"""\.git(?:/|["']\s*\)?\s*[/,+]\s*["'])bbx\b""")),
    ("worktree_occ", ("git_dir",), re.compile(r"""git_dir\s*[/,]\s*["']bbx["']""")),
    ("worktree_occ", ("common",), re.compile(r"""common(?:_dir)?\s*[/,]\s*["']bbx["']""")),
    ("fact_ledger", ("events/", 'events"', "events'"), re.compile(
        r"""events/|/\s*["']events["']|["']events["']\s*(?:/|\)\.glob)|(?:join|Path)\([^)]*["']events["']""")),
    ("codex_runner", ("pool-state.json", "pool-observer.json", "pool.lock", ".pool-launch.lock",
                      "app-hold.lock", "app-server.json", "codex-home", "turn-starts", "turn-stops"),
     re.compile(r"pool-(?:state|observer)\.json|pool\.lock|\.pool-launch\.lock|app-hold\.lock|app-server\.json|codex-home|turn-starts|turn-stops")),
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


# Classes without bases cannot declare a Protocol. Only their decorators
# and names matter for receipt discovery.
_PLAIN_CLASS = re.compile(r"^(class \w+:)[ \t]*\n((?:[ \t][^\n]*\n|\n)+)", re.M)


def _contract_ports(source, file, receipts, returns):
    headers = _PLAIN_CLASS.sub(lambda m: m[1] + " ...\n" + "\n" * m[2].count("\n"), source)
    tree = _declarations(source, file, headers)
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


# Signature checks only need declarations. Preserve line numbers,
# decorators, bases and aliases when eliding indented function bodies.
_BODY = re.compile(r"^((?P<indent>    |)(?:async )?def \w+\([^\n]*?(?:\n(?P=indent)[ \t)][^\n]*?)*?:)"
                   r"[ \t]*(?:#[^\n]*)?\n((?:(?P=indent)[ \t][^\n]*\n|\n)+)", re.M)
_RUNTIME_NAME = re.compile(r"\b(?:rt|runtime|container)\b")
_RUNTIME_ACCESS = re.compile(r"(?:rt|runtime|container)\s*\.")
_IMPORT_ALIAS = re.compile(r"\b(\w+)\s+as\s+(\w+)")
_ASSIGNMENT_BLOCK = r"\w+[ \t]*[:=][^\n]*(?:\n[ \t#)}\]][^\n]*|(?=\n\n)\n)*"
_BINDING = re.compile(r"(?:^|[;:])[ \t]*" + _ASSIGNMENT_BLOCK, re.M)


def _stub(match):
    return match[1] + " ...\n" + "\n" * match[3].count("\n")


def _parse_projection(source, file, projection):
    try:
        return ast.parse(projection, file)
    except SyntaxError:
        # A column-zero comment or literal can interrupt an elided body.
        # Only the unmodified module can establish a source syntax error.
        return ast.parse(source, file)


def _declarations(source, file, headers=None):
    if headers is None:
        headers = source
    return _parse_projection(source, file, _BODY.sub(_stub, headers + "\n"))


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
    return _parse_projection(source, file, "".join(gaps))


_CLASS_HEAD = re.compile(r"^class[ \t]", re.M)


def _exported_function(source, file, name):
    # A staticmethod export needs just its top-level function signature.
    prefix = f"def {name}("
    start = max(source.rfind("\n" + prefix), source.rfind("\nasync " + prefix)) + 1
    match = _BODY.match(source, start)
    if match and match[1].startswith((prefix, "async " + prefix)):
        header = "\n" * source.count("\n", 0, start) + match[1] + " ..."
        tree = _parse_projection(source, file, header)
    else:
        tree = _declarations(source, file)
    return next((fn for fn in tree.body if isinstance(fn, _FUNCTION) and fn.name == name), None)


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
            headers = source
            if first := _CLASS_HEAD.search(source):
                headers = "\n" * source.count("\n", 0, first.start()) + source[first.start():]
            tree = _declarations(source, file, headers)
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
        implements.update(types.get(name, ()))
        if not implements:
            continue
        types[name] = implements
        found.update(implements)
        available = methods(box, cls, set())
        declared_by = {}
        for port in sorted(implements):
            for method, public in ports[port].items():
                previous = declared_by.setdefault(method, port)
                other = ports[previous][method]
                if other != public:
                    issues.append(Finding(file, cls.lineno, f"{name} has conflicting Port signatures: "
                                          f"{previous}.{method}{other} and {port}.{method}{public}", _FIX))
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
    # Receiver sets must remain hashable through aliases, annotations and receipt checks.
    types = {name: frozenset(owners) for name, owners in types.items()}
    runtime = frozenset({"RuntimeContainer"})
    types.update(RuntimeContainer=runtime, build_runtime=runtime)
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
    runtime_names = dict.fromkeys(("rt", "runtime", "container"), runtime)

    def resolve(node, bindings):
        if type(node) is ast.Name:
            return bindings.get(node.id)
        if isinstance(node, ast.Call):
            if kind := aliases.get(_name(node.func)):
                return kind
            target = resolve(node.func, bindings)
            if isinstance(target, tuple):
                owners, method = target
                for port in sorted(owners):
                    if kind := results.get((port, method)):
                        return kind
        if isinstance(node, ast.Attribute):
            owner = resolve(node.value, bindings)
            if owner == runtime and node.attr in fields:
                return fields[node.attr]
            if isinstance(owner, tuple) and owner[0] == runtime:
                return owner
            if isinstance(owner, frozenset):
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

    def check_call(node, owners, method):
        declared = sorted(port for port in owners if method in ports[port])
        try:
            if not declared:
                raise TypeError("undeclared method")
            if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
                raise TypeError("use explicit Port arguments")
            keywords = {k.arg: k.value for k in node.keywords}
            for port in declared:
                ports[port][method].bind(*node.args, **keywords)
        except TypeError as exc:
            names = ", ".join(f"{port}.{method}" for port in declared or sorted(owners))
            issues.append(Finding(file, node.lineno, f"{names}: {exc}", _FIX))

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
                bindings["self"] = runtime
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
                check_call(node, *target)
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


_LAUNCH = re.compile(
    r"""\b(?:execFile|spawn|fork|(?<!\.)exec)(?:Sync|Async)?\s*(?:\?\.\s*)?\("""
    r"""|["'\x60](?:node:)?child_process["'\x60]"""
)


def _observer_boundaries(file, source):
    if not file.startswith(_OBSERVER + "tests/"):
        for line, text in enumerate(source.splitlines(), 1):
            if "pool-state.json" in text:
                yield Finding(file, line, "observer must not reference pool-state.json",
                              "use pool-observer.json for read-only status")
    for match in _LAUNCH.finditer(source):
        yield Finding(file, source.count("\n", 0, match.start()) + 1,
                      "observer must not launch subprocesses", "read local facts directly")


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


def _sources(directory, prefix, issues, production=True):
    # Observer Python files are forbidden even under hidden or fixture directories.
    observer = prefix.startswith(_OBSERVER)
    children = []
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda item: item.name):
            name = entry.name
            file = prefix + name
            if observer and name.endswith(".py"):
                issues.append(Finding(file, 1, "bbx-observer must contain zero Python files",
                                      "use read-only Node.js"))
            if entry.is_dir(follow_symlinks=False):
                include = production and name not in _IGNORED_DIRS and not name.startswith(".")
                if include or observer:
                    children.append((entry.path, file + "/", include))
            elif (production or observer) and entry.is_file(follow_symlinks=False):
                suffix = os.path.splitext(name)[1]
                if suffix in _SOURCE_SUFFIXES or (not suffix and (observer or prefix.endswith("/hooks/"))):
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
    for name in ("boxes", "assembly", _OBSERVER.rstrip("/")):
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
            if file.startswith(_OBSERVER):
                issues.extend(_observer_boundaries(file, source))
                continue
            if file.startswith(("assembly/", "boxes/")):
                issues.extend(_boundaries(file, source))
            if suffix == ".py":
                if file.startswith("boxes/"):
                    # Keep standalone functions for staticmethod exports and
                    # classes for transitive mixins, even without a Port name.
                    declarations = re.findall(r"\n(class|(?:async[ \t]+)?def)[ \t]+(\w+)", "\n" + source)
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
    types = {port: {port} for port in ports}
    for port in ports:
        for suffix in ("", "Engine", "Impl"):
            types.setdefault(port.removesuffix("Port") + suffix, set()).add(port)
    _implementations(boxes, ports, types, issues)
    trees = {}
    markers = (*types, *receipts, "RuntimeContainer", "build_runtime")
    for file, source in assembly.items():
        try:
            present = {name for name in markers if name in source}
            if present or any(m.start() == 0 or source[m.start() - 1] not in "'\""
                              for m in _RUNTIME_ACCESS.finditer(source)):
                trees[file] = _assembly_tree(source, file, present)
        except SyntaxError as exc:
            issues.append(Finding(file, exc.lineno, f"cannot scan source: {exc}", _FIX))
    _assembly(trees, ports, types, issues, receipts, returns)
    return sorted(issues, key=lambda issue: (issue.file, issue.line, issue.invariant))


def main(argv=None):
    return run_repository_gate("handoff-contracts", __doc__, scan_repository, argv)


if __name__ == "__main__":
    raise SystemExit(main())
