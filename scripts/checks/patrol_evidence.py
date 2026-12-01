"""Collect static consumption evidence from an exported repository tree."""

import json
import os
from pathlib import Path
import re
import shlex

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None


JS_SUFFIXES = {".js", ".cjs", ".mjs", ".ts", ".cts", ".mts", ".jsx", ".tsx", ".vue", ".svelte"}
_IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "vendor", "dist", "build"}
_FILE_SUFFIXES = JS_SUFFIXES | {".py", ".html", ".htm", ".css", ".sh"}
_STRING_PATH = re.compile(r"""['"](?P<path>[^'"\n?#]+\.[A-Za-z0-9]+)(?:[?#][^'"\n]*)?['"]""")
_HTML_ATTR = re.compile(r"""\b(?:src|href)\s*=\s*['"](?P<path>[^'"?#]+)(?:[?#][^'"]*)?['"]""", re.I)


def source_files(root):
    files = []
    for parent, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
        for name in names:
            path = Path(parent) / name
            if path.is_file() and not path.is_symlink():
                files.append(path)
    return sorted(files)


def is_test(path):
    return bool({"tests", "test", "__tests__"}.intersection(path.parts[:-1]) or
                path.name.startswith("test_") or ".test." in path.name or ".spec." in path.name)


def _strings(data, key=None):
    if isinstance(data, dict):
        for field, value in data.items():
            yield from _strings(value, field)
    elif isinstance(data, list):
        for item in data:
            yield from _strings(item, key)
    elif isinstance(data, str) and key in {"command", "args", "script", "entry", "entrypoint", "entry_point", "path"}:
        if key == "command":
            try:
                yield from shlex.split(data)
                return
            except ValueError:
                pass
        yield data


def _paths(root, parent, names):
    for name in names:
        if name.startswith(("//", "#")) or "://" in name:
            continue
        raw = Path(name.lstrip("/"))
        if raw.suffix.lower() not in _FILE_SUFFIXES:
            continue
        for directory in (parent, root):
            path = (directory / raw).resolve()
            if path.is_relative_to(root) and path.is_file():
                yield path


def host_entries(root, files):
    """Find code launched by manifests and files named in HTML or route handlers."""
    entries = set()
    notes = []
    for path in files:
        if is_test(path.relative_to(root)):
            continue
        try:
            if path.name in {"sidecar.json", "hooks.json", "plugin.json", "package.json"}:
                data = json.loads(path.read_text(encoding="utf-8"))
                names = list(_strings(data))
                if path.name == "package.json" and isinstance(data, dict):
                    for command in _manifest_paths(data.get("scripts")):
                        names.extend(_strings(command, "command"))
                    for field in ("main", "module", "bin", "exports"):
                        names.extend(_manifest_paths(data.get(field)))
                entries.update(_paths(root, path.parent, names))
            elif path.suffix in {".html", ".htm"}:
                text = path.read_text(encoding="utf-8")
                entries.update(_paths(root, path.parent, (m["path"] for m in _HTML_ATTR.finditer(text))))
                entries.update(_paths(root, path.parent, (m["path"] for m in _STRING_PATH.finditer(text))))
            elif path.suffix in JS_SUFFIXES:
                for line in path.read_text(encoding="utf-8").splitlines():
                    candidates = [m["path"] for m in _STRING_PATH.finditer(line)]
                    if re.search(r"\b(?:readFile(?:Sync)?|sendFile|route|page|URL)\s*\(", line):
                        entries.update(_paths(root, path.parent, candidates))
                    else:
                        entries.update(_paths(root, path.parent, (c for c in candidates if c.endswith((".html", ".htm")))))
            elif path.name == "Makefile" or path.suffix == ".sh":
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.lstrip().startswith("#"):
                        continue
                    for match in re.finditer(
                        r"(?:\$\(PYTHON\)|\$\{PYTHON\}|\bpython(?:3(?:\.\d+)?)?)(?:\s+-[A-Za-z]+)*\s+([^\s;&|]+\.py)\b",
                        line,
                    ):
                        entries.update(_paths(root, path.parent, [match[1].strip("\"'")]))
                    for match in re.finditer(
                        r"\b(?:bash|sh|zsh|node)(?:\s+-[A-Za-z]+)*\s+([^\s;&|]+\.(?:sh|js|mjs|cjs))\b",
                        line,
                    ):
                        entries.update(_paths(root, path.parent, [match[1].strip("\"'")]))
            elif path.name == "pyproject.toml":
                if tomllib is None:
                    notes.append(f"缺证 · {path.relative_to(root)}: Python 3.11+ is needed to read TOML entry points")
                    continue
                project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
                for field in ("scripts", "gui-scripts", "entry-points"):
                    for value in _manifest_paths(project.get(field)):
                        module = value.split(":", 1)[0].replace(".", "/")
                        for directory in (path.parent, path.parent / "src"):
                            entries.update(_paths(root, directory, [module + ".py", module + "/__init__.py"]))
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            notes.append(f"缺证 · {path.relative_to(root)}: {exc}")
    entries.update(_route_entries(files))
    return entries, notes


def entry_symbols(root, files):
    from collections import defaultdict

    symbols = defaultdict(set)
    if tomllib is None:
        return symbols
    for path in files:
        if path.name != "pyproject.toml":
            continue
        try:
            project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        for field in ("scripts", "gui-scripts", "entry-points"):
            for value in _manifest_paths(project.get(field)):
                module_name, sep, attr = value.partition(":")
                symbol = attr.split(".", 1)[0].strip() if sep else ""
                if not module_name or not symbol:
                    continue
                rel = module_name.strip().replace(".", "/")
                for directory in (path.parent, path.parent / "src"):
                    for resolved in _paths(root, directory, [rel + ".py", rel + "/__init__.py"]):
                        symbols[resolved].add(symbol)
    return symbols


def _manifest_paths(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _manifest_paths(item)
    elif isinstance(value, list):
        for item in value:
            yield from _manifest_paths(item)


def _route_entries(files):
    for manifest in (p for p in files if p.name == "package.json"):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            dependencies = set(data.get("dependencies", ())) | set(data.get("devDependencies", ()))
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        for path in files:
            if path.suffix not in JS_SUFFIXES or not path.is_relative_to(manifest.parent):
                continue
            parts = path.relative_to(manifest.parent).parts
            folders = parts[:-1]
            if folders[:1] == ("src",):
                folders = folders[1:]
            if ("next" in dependencies and (folders[:1] == ("pages",) or
                                             folders[:1] == ("app",) and path.stem in {"page", "layout", "route"})
                    or "@sveltejs/kit" in dependencies and folders[:1] == ("routes",) and path.stem.startswith("+")
                    or "nuxt" in dependencies and folders[:1] == ("pages",)):
                yield path
