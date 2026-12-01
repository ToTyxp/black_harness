"""Identify Python deletion candidates using AST definitions and references."""

import ast
from collections import defaultdict
from dataclasses import dataclass
import tokenize

from .patrol_evidence import entry_symbols, is_test

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class Module:
    name: str
    tree: ast.Module
    functions: dict
    exports: set
    package: str
    test: bool


def _read_module(root, path):
    parts = path.relative_to(root).with_suffix("").parts
    if len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    package = ".".join(parts[:-1])
    name = package if parts[-1] == "__init__" else ".".join(parts)
    with tokenize.open(path) as stream:
        tree = ast.parse(stream.read(), filename=str(path.relative_to(root)))
    functions = {node.name: node for node in tree.body if isinstance(node, _FUNCTIONS)}
    exports = {name for name in functions if not name.startswith("_")}
    for statement in tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
            if isinstance(statement.value, (ast.List, ast.Tuple, ast.Set)):
                exports = {value.value for value in statement.value.elts
                           if isinstance(value, ast.Constant) and isinstance(value.value, str)}
    return Module(name, tree, functions, exports, package, is_test(path.relative_to(root)))


def _is_main(module):
    for statement in module.tree.body:
        if isinstance(statement, ast.If) and isinstance(statement.test, ast.Compare):
            parts = [statement.test.left, *statement.test.comparators]
            if (any(isinstance(node, ast.Name) and node.id == "__name__" for node in parts)
                    and any(isinstance(node, ast.Constant) and node.value == "__main__" for node in parts)):
                return True
    return False


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (parent := _dotted(node.value)):
        return parent + "." + node.attr
    return ""


class References:
    def __init__(self, modules):
        self.modules = modules
        self.by_name = defaultdict(set)
        self.by_leaf = defaultdict(set)
        self.incoming = defaultdict(set)
        self.calls = defaultdict(set)
        for path, module in modules.items():
            self.by_name[module.name].add(path)
            if "." in module.name:
                top, rest = module.name.split(".", 1)
                if top in {"plugin", "lib", "app"}:
                    self.by_name[rest].add(path)
            self.by_leaf[module.name.rsplit(".", 1)[-1]].add(path)

    def resolve(self, source, name, relative=False):
        if paths := self.by_name.get(name):
            return paths
        if relative or "." in name:
            return set()
        siblings = {path for path in self.by_leaf.get(name, ()) if path.parent == source.parent}
        return siblings or self.by_leaf.get(name, set())

    def mark_module(self, source, name, relative=False):
        exact = self.resolve(source, name, relative)
        paths = set(exact)
        while "." in name:
            name = name.rsplit(".", 1)[0]
            paths.update(self.resolve(source, name, relative))
        for path in paths - {source}:
            self.incoming[path].add(source)
        return exact

    def mark_call(self, source, paths, name, owner=None):
        for path in paths:
            if (path != source or name != owner) and name in self.modules[path].functions:
                self.calls[path, name].add(source)

    def _imports(self, path, module):
        aliases = defaultdict(set)
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Import):
                for name in node.names:
                    paths = self.mark_module(path, name.name)
                    aliases[name.asname or name.name].update(paths)
            elif isinstance(node, ast.ImportFrom):
                package = module.package.split(".") if module.package else []
                if node.level > len(package):
                    continue
                prefix = package[:len(package) - node.level + 1] if node.level else []
                base = ".".join([*prefix, *([node.module] if node.module else [])])
                imported = self.mark_module(path, base, node.level > 0)
                for name in node.names:
                    if name.name == "*":
                        for origin in imported:
                            for exported in self.modules[origin].exports:
                                self.mark_call(path, [origin], exported)
                        continue
                    submodule = ".".join(filter(None, [base, name.name]))
                    aliases[name.asname or name.name].update(self.mark_module(path, submodule, node.level > 0))
                    self.mark_call(path, imported, name.name)
        return aliases

    def scan(self, path, module):
        aliases = self._imports(path, module)
        for statement in module.tree.body:
            owner = statement.name if isinstance(statement, _FUNCTIONS) else None
            for node in ast.walk(statement):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    self.mark_call(path, [path], node.id, owner)
                elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                    if (base := _dotted(node.value)) in aliases:
                        self.mark_call(path, aliases[base], node.attr, owner)
                elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                    if (_dotted(node.func) in {"__import__", "importlib.import_module", "import_module"}
                            and isinstance(node.args[0].value, str)):
                        self.mark_module(path, node.args[0].value)


def findings(root, files, entries):
    modules = {}
    output = []
    for path in files:
        if path.suffix != ".py":
            continue
        try:
            modules[path] = _read_module(root, path)
        except (OSError, ValueError, SyntaxError) as exc:
            output.append(f"缺证 · {path.relative_to(root)}: {exc}")
    references = References(modules)
    for path, module in modules.items():
        references.scan(path, module)
    for mod_path, symbols in entry_symbols(root, files).items():
        if mod_path in modules:
            for symbol in symbols:
                references.mark_call(root, [mod_path], symbol)

    for path, module in modules.items():
        if module.test:
            continue
        entry = path in entries or path.name == "__main__.py" or _is_main(module)
        file = path.relative_to(root).as_posix()
        if not entry and not references.incoming[path] and path.name != "__init__.py":
            output.append(f"Python · {file}:1 · no module consumer found")
        for name, function in module.functions.items():
            consumers = references.calls[path, name]
            if name.startswith("_") and not name.startswith("__") and name not in module.exports and not consumers:
                output.append(f"Python · {file}:{function.lineno} · unreferenced private function {name}")
            elif (not entry and name in module.exports and consumers
                  and all(consumer in modules and modules[consumer].test for consumer in consumers)):
                output.append(f"Python · {file}:{function.lineno} · export {name} is referenced only by tests")
    return output
