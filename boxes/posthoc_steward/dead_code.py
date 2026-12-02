"""Mechanical dead-code sweeping (Python AST/vulture + sandboxed offline Knip) with monotonic ratcheting."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any

from .store import StewardWorkspace

JS_SUFFIXES = frozenset({".js", ".cjs", ".mjs", ".ts", ".cts", ".mts", ".jsx", ".tsx", ".vue", ".svelte"})
_IGNORED_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", "vendor", "dist", "build", ".next", ".nuxt", ".svelte-kit", ".task-tmp",
})
_MANIFEST_FILE_SUFFIXES = JS_SUFFIXES | {".py", ".html", ".htm", ".css", ".sh"}
_STRING_PATH_RE = re.compile(r"""['"](?P<path>[^'"\n?#]+\.[A-Za-z0-9]+)(?:[?#][^'"\n]*)?['"]""")
_HTML_ATTR_RE = re.compile(r"""\b(?:src|href)\s*=\s*['"](?P<path>[^'"?#]+)(?:[?#][^'"]*)?['"]""", re.I)
_PY_SHEBANG_RE = re.compile(rb"^#!.*\bpython(?:3(?:\.\d+)?)?\b")
_WRAPPER_IMPORT_RE = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+([A-Za-z_]\w*)", re.M)
_VULTURE_LINE_RE = re.compile(r"^(?P<file>.+?):(?P<line>\d+):\s+unused\s+(?P<kind>\w+)\s+'(?P<name>[^']+)'\s+\((?P<conf>\d+)%\s+confidence\)")
_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")


@dataclass(frozen=True)
class DeadCodeFinding:
    ecosystem: str
    file: str
    line: int
    rule_id: str
    symbol: str
    message: str

    @property
    def digest(self) -> str:
        payload = f"{self.ecosystem}|{self.rule_id}|{self.symbol}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def is_test_rel_path(rel_path: Path) -> bool:
    parts = rel_path.parts
    if {"tests", "test", "__tests__", "fixtures"}.intersection(parts[:-1]):
        return True
    name = rel_path.name
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
        or name == "conftest.py"
    )


def _iter_tree_files(tree_root: Path) -> list[Path]:
    discovered: list[Path] = []
    for parent, dirs, names in os.walk(tree_root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
        for name in sorted(names):
            p = Path(parent) / name
            if p.is_file() and not p.is_symlink():
                discovered.append(p)
    return discovered


def _is_python_script(path: Path) -> bool:
    if path.suffix == ".py":
        return True
    if path.suffix:
        return False
    try:
        with path.open("rb") as stream:
            first_line = stream.readline(256)
        return bool(_PY_SHEBANG_RE.match(first_line))
    except OSError:
        return False


def _extract_manifest_strings(data: Any, key: str | None = None) -> list[str]:
    out: list[str] = []
    if isinstance(data, dict):
        for field, value in data.items():
            out.extend(_extract_manifest_strings(value, str(field)))
    elif isinstance(data, list):
        for item in data:
            out.extend(_extract_manifest_strings(item, key))
    elif isinstance(data, str) and key in {"command", "args", "script", "entry", "entrypoint", "entry_point", "path"}:
        if key == "command":
            try:
                out.extend(shlex.split(data))
                return out
            except ValueError:
                pass
        out.append(data)
    return out


def _flatten_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        res: list[str] = []
        for item in value.values():
            res.extend(_flatten_strings(item))
        return res
    if isinstance(value, list):
        res = []
        for item in value:
            res.extend(_flatten_strings(item))
        return res
    return []


def _resolve_candidate_paths(tree_root: Path, base_dir: Path, names: list[str]) -> set[Path]:
    matched: set[Path] = set()
    for name in names:
        if not name or name.startswith(("//", "#")) or "://" in name:
            continue
        raw = Path(name.lstrip("/"))
        if raw.suffix.lower() not in _MANIFEST_FILE_SUFFIXES and raw.parent.name != "hooks":
            continue
        for anchor in (base_dir, tree_root):
            try:
                candidate = (anchor / raw).resolve()
            except OSError:
                continue
            if candidate.is_relative_to(tree_root) and candidate.is_file():
                matched.add(candidate)
    return matched


def _module_to_files(tree_root: Path, search_roots: list[Path], dotted: str) -> set[Path]:
    rel = dotted.strip().replace(".", "/")
    if not rel:
        return set()
    found: set[Path] = set()
    for sroot in search_roots:
        for suffix_cand in (f"{rel}.py", f"{rel}/__init__.py", f"{rel}/__main__.py"):
            cand = (sroot / suffix_cand).resolve()
            if cand.is_relative_to(tree_root) and cand.is_file():
                found.add(cand)
    return found


def discover_host_entries(tree_root: Path, files: list[Path]) -> tuple[set[Path], dict[Path, set[str]], list[Path]]:
    """Return (entry_files, entry_symbols_by_file, python_search_roots)."""
    entries: set[Path] = set()
    entry_symbols: dict[Path, set[str]] = defaultdict(set)
    py_roots: list[Path] = [tree_root]
    if (tree_root / "src").is_dir():
        py_roots.append(tree_root / "src")

    for path in files:
        rel = path.relative_to(tree_root)
        if is_test_rel_path(rel):
            continue
        try:
            if path.name == "pyproject.toml":
                data = tomllib.loads(path.read_text(encoding="utf-8"))
                project = data.get("project") if isinstance(data, dict) else None
                if isinstance(project, dict):
                    groups: list[dict[str, Any]] = []
                    for key in ("scripts", "gui-scripts"):
                        if isinstance(project.get(key), dict):
                            groups.append(project[key])
                    if isinstance(project.get("entry-points"), dict):
                        for grp in project["entry-points"].values():
                            if isinstance(grp, dict):
                                groups.append(grp)
                    for grp in groups:
                        for target in grp.values():
                            if not isinstance(target, str):
                                continue
                            mod_name, sep, sym = target.partition(":")
                            for mod_file in _module_to_files(tree_root, py_roots, mod_name):
                                entries.add(mod_file)
                                if sep and sym.strip():
                                    entry_symbols[mod_file].add(sym.strip().split(".")[0])
            elif path.name in {"sidecar.json", "hooks.json", "plugin.json", "package.json"}:
                data = json.loads(path.read_text(encoding="utf-8"))
                names = _extract_manifest_strings(data)
                if path.name == "package.json" and isinstance(data, dict):
                    for cmd in _flatten_strings(data.get("scripts")):
                        names.extend(_extract_manifest_strings(cmd, "command"))
                    for field in ("main", "module", "bin", "exports", "types", "typings"):
                        names.extend(_flatten_strings(data.get(field)))
                    deps = set(data.get("dependencies") or ()) | set(data.get("devDependencies") or ())
                    for fpath in files:
                        if fpath.suffix not in JS_SUFFIXES or not fpath.is_relative_to(path.parent):
                            continue
                        sub_parts = fpath.relative_to(path.parent).parts
                        folders = sub_parts[1:-1] if sub_parts[:1] == ("src",) else sub_parts[:-1]
                        if (
                            ("next" in deps and (folders[:1] == ("pages",) or (folders[:1] == ("app",) and fpath.stem in {"page", "layout", "route", "loading", "error", "middleware"})))
                            or ("@sveltejs/kit" in deps and folders[:1] == ("routes",) and fpath.stem.startswith("+"))
                            or ("nuxt" in deps and folders[:1] in {("pages",), ("layouts",), ("server",)})
                        ):
                            entries.add(fpath)
                entries.update(_resolve_candidate_paths(tree_root, path.parent, names))
            elif path.suffix in {".html", ".htm"}:
                text = path.read_text(encoding="utf-8", errors="ignore")
                refs = [m["path"] for m in _HTML_ATTR_RE.finditer(text)] + [m["path"] for m in _STRING_PATH_RE.finditer(text)]
                entries.update(_resolve_candidate_paths(tree_root, path.parent, refs))
            elif path.name == "Makefile" or path.suffix == ".sh":
                for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.lstrip().startswith("#"):
                        continue
                    for m in re.finditer(r"(?:\$\(PYTHON\)|\$\{PYTHON\}|\bpython(?:3(?:\.\d+)?)?)(?:\s+-[A-Za-z]+)*\s+-m\s+([A-Za-z_][\w.]*)", line):
                        entries.update(_module_to_files(tree_root, py_roots, m.group(1)))
                    for m in re.finditer(r"(?:\$\(PYTHON\)|\$\{PYTHON\}|\bpython(?:3(?:\.\d+)?)?)(?:\s+-[A-Za-z]+)*\s+([^\s;&|]+\.py)\b", line):
                        entries.update(_resolve_candidate_paths(tree_root, path.parent, [m.group(1).strip("\"'")]))
                    for m in re.finditer(r"\b(?:bash|sh|zsh|node)(?:\s+-[A-Za-z]+)*\s+([^\s;&|]+\.(?:sh|js|mjs|cjs|ts))\b", line):
                        entries.update(_resolve_candidate_paths(tree_root, path.parent, [m.group(1).strip("\"'")]))
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            continue

    return entries, entry_symbols, py_roots


@dataclass
class _PyModule:
    path: Path
    rel_posix: str
    tree: ast.Module
    package: str
    defs: dict[str, tuple[int, bool]]  # name -> (lineno, is_protocol_or_exempt_class)
    explicit_all: set[str]
    is_test: bool
    is_entry: bool


def _dotted_expr(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_expr(node.value)
        return f"{prefix}.{node.attr}" if prefix else ""
    return ""


def _is_exempt_class(node: ast.ClassDef) -> bool:
    exempt_bases = {"Protocol", "ABC", "TestCase", "Exception", "BaseException", "Enum", "IntEnum", "StrEnum"}
    for base in node.bases:
        base_target = base.value if isinstance(base, ast.Subscript) else base
        dotted = _dotted_expr(base_target)
        leaf = dotted.rsplit(".", 1)[-1] if dotted else ""
        if leaf in exempt_bases:
            return True
    return False


def _has_main_guard(tree: ast.Module) -> bool:
    for stmt in tree.body:
        if isinstance(stmt, ast.If):
            text = ast.unparse(stmt.test)
            if "__name__" in text and "__main__" in text:
                return True
    return False


def _parse_py_module(tree_root: Path, py_roots: list[Path], path: Path, entries: set[Path]) -> _PyModule | None:
    try:
        source = path.read_text(encoding="utf-8")
        parsed = ast.parse(source, filename=path.relative_to(tree_root).as_posix())
    except (OSError, UnicodeDecodeError, SyntaxError):
        return None

    rel = path.relative_to(tree_root)
    pkg = ""
    for proot in sorted(py_roots, key=lambda p: len(p.parts), reverse=True):
        if path.is_relative_to(proot):
            sub = path.relative_to(proot)
            pkg_parts = list(sub.parts[:-1])
            if all((proot / Path(*pkg_parts[: i + 1]) / "__init__.py").is_file() for i in range(len(pkg_parts))):
                pkg = ".".join(pkg_parts)
                break

    defs: dict[str, tuple[int, bool]] = {}
    explicit_all: set[str] = set()
    for stmt in parsed.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not (stmt.name.startswith("__") and stmt.name.endswith("__")):
                has_decorator = bool(stmt.decorator_list)
                defs[stmt.name] = (stmt.lineno, has_decorator)
        elif isinstance(stmt, ast.ClassDef):
            defs[stmt.name] = (stmt.lineno, _is_exempt_class(stmt))
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(stmt.value, (ast.List, ast.Tuple, ast.Set)):
                    for elt in stmt.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            explicit_all.add(elt.value)

    is_extless_script = path.suffix == ""
    is_entry = (
        path in entries
        or is_extless_script
        or path.name in {"__main__.py", "setup.py", "conftest.py"}
        or _has_main_guard(parsed)
    )
    return _PyModule(
        path=path,
        rel_posix=rel.as_posix(),
        tree=parsed,
        package=pkg,
        defs=defs,
        explicit_all=explicit_all,
        is_test=is_test_rel_path(rel),
        is_entry=is_entry,
    )


def scan_python_dead_code(
    orig_repo: Path,
    tree_root: Path,
    files: list[Path],
    entries: set[Path],
    entry_symbols: dict[Path, set[str]],
    py_roots: list[Path],
) -> list[DeadCodeFinding]:
    modules: dict[Path, _PyModule] = {}
    by_dotted: dict[str, set[Path]] = defaultdict(set)
    by_dir_stem: dict[tuple[Path, str], Path] = {}

    for fpath in files:
        if not _is_python_script(fpath):
            continue
        mod = _parse_py_module(tree_root, py_roots, fpath, entries)
        if mod is None:
            continue
        modules[fpath] = mod
        if fpath.suffix == ".py":
            by_dir_stem[(fpath.parent, fpath.stem)] = fpath
            for proot in py_roots:
                if fpath.is_relative_to(proot):
                    sub = fpath.relative_to(proot)
                    parts = list(sub.with_suffix("").parts)
                    if parts[-1] == "__init__":
                        parts = parts[:-1]
                    if parts:
                        by_dotted[".".join(parts)].add(fpath)

    incoming: dict[Path, set[Path]] = defaultdict(set)
    symbol_consumers: dict[tuple[Path, str], set[Path]] = defaultdict(set)
    reexports: dict[tuple[Path, str], set[tuple[Path, str]]] = defaultdict(set)
    local_loads: dict[Path, set[str]] = defaultdict(set)

    for target_file, syms in entry_symbols.items():
        if target_file in modules:
            incoming[target_file].add(tree_root)
            for s in syms:
                symbol_consumers[(target_file, s)].add(tree_root)

    def _resolve_mod(src_path: Path, name: str, *, is_relative: bool = False) -> set[Path]:
        if not name:
            return set()
        matched = set(by_dotted.get(name, ()))
        if not matched and not is_relative and "." not in name:
            sib = by_dir_stem.get((src_path.parent, name))
            if sib is not None:
                matched.add(sib)
        return matched

    def _mark_module(src_path: Path, name: str, *, is_relative: bool = False) -> set[Path]:
        exact = _resolve_mod(src_path, name, is_relative=is_relative)
        all_hit = set(exact)
        cur = name
        while "." in cur:
            cur = cur.rsplit(".", 1)[0]
            all_hit.update(_resolve_mod(src_path, cur, is_relative=is_relative))
        for dst in all_hit:
            if dst != src_path:
                incoming[dst].add(src_path)
        return exact

    for src_path, mod in modules.items():
        aliases: dict[str, set[Path]] = defaultdict(set)
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    targets = _mark_module(src_path, alias.name)
                    aliases[alias.asname or alias.name.split(".", 1)[0]].update(targets)
                    aliases[alias.asname or alias.name].update(targets)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    pkg_parts = mod.package.split(".") if mod.package else []
                    up = node.level - 1
                    if up > len(pkg_parts):
                        continue
                    prefix = pkg_parts[: len(pkg_parts) - up]
                    base = ".".join([*prefix, *([node.module] if node.module else [])])
                else:
                    base = node.module or ""
                base_targets = _mark_module(src_path, base, is_relative=node.level > 0) if base else set()
                for alias in node.names:
                    if alias.name == "*":
                        for origin in base_targets:
                            for def_name in modules[origin].defs:
                                symbol_consumers[(origin, def_name)].add(src_path)
                        continue
                    sub_name = f"{base}.{alias.name}" if base else alias.name
                    sub_targets = _mark_module(src_path, sub_name, is_relative=node.level > 0)
                    bound = alias.asname or alias.name
                    if sub_targets:
                        aliases[bound].update(sub_targets)
                    for origin in base_targets:
                        if src_path != origin:
                            symbol_consumers[(origin, alias.name)].add(src_path)
                            reexports[(src_path, bound)].add((origin, alias.name))

        # Second walk for calls, attributes, -m invocations, and wrapper string templates
        for stmt in mod.tree.body:
            owner = stmt.name if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else None
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    local_loads[src_path].add(node.id)
                    if node.id != owner and node.id in mod.defs:
                        symbol_consumers[(src_path, node.id)].add(src_path)
                elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                    base_expr = _dotted_expr(node.value)
                    if base_expr in aliases:
                        for origin in aliases[base_expr]:
                            symbol_consumers[(origin, node.attr)].add(src_path)
                elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    fn = _dotted_expr(node.func)
                    if fn in {"__import__", "importlib.import_module", "import_module"}:
                        _mark_module(src_path, node.args[0].value)
                elif isinstance(node, (ast.List, ast.Tuple)):
                    elts = node.elts
                    for idx in range(len(elts) - 1):
                        a, b = elts[idx], elts[idx + 1]
                        if (
                            isinstance(a, ast.Constant)
                            and a.value == "-m"
                            and isinstance(b, ast.Constant)
                            and isinstance(b.value, str)
                        ):
                            for hit in _mark_module(src_path, b.value):
                                modules[hit].is_entry = True
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "import " in node.value:
                    for w_mod, w_sym in _WRAPPER_IMPORT_RE.findall(node.value):
                        for hit in _mark_module(src_path, w_mod):
                            modules[hit].is_entry = True
                            symbol_consumers[(hit, w_sym)].add(tree_root)

    # Fixed-point propagation of consumers across re-export chains (e.g. pkg/__init__.py -> impl.py)
    changed = True
    while changed:
        changed = False
        for (reexp_path, bound_sym), origins in reexports.items():
            downstream = symbol_consumers.get((reexp_path, bound_sym), set())
            if not downstream:
                continue
            for origin_path, origin_sym in origins:
                before = len(symbol_consumers[(origin_path, origin_sym)])
                symbol_consumers[(origin_path, origin_sym)].update(downstream - {origin_path})
                if len(symbol_consumers[(origin_path, origin_sym)]) != before:
                    changed = True

    findings: list[DeadCodeFinding] = []
    for path, mod in sorted(modules.items(), key=lambda kv: kv[1].rel_posix):
        if mod.is_test:
            continue
        if not mod.is_entry and path.name != "__init__.py" and not incoming.get(path):
            findings.append(
                DeadCodeFinding(
                    ecosystem="python",
                    file=mod.rel_posix,
                    line=1,
                    rule_id="orphan-module",
                    symbol="<module>",
                    message="no module consumer found across repository",
                )
            )
            continue

        for sym_name, (lineno, is_exempt) in sorted(mod.defs.items(), key=lambda kv: kv[1][0]):
            if is_exempt or sym_name in mod.explicit_all or (mod.is_entry and sym_name == "main"):
                continue
            raw_consumers = set(symbol_consumers.get((path, sym_name), set()))
            # Discount a barrel __init__.py consumer ONLY if __init__.py never loads the symbol in code AND nobody imports it from __init__.py
            effective_consumers = {
                c for c in raw_consumers
                if not (
                    c in modules
                    and c.name == "__init__.py"
                    and sym_name not in local_loads.get(c, set())
                    and not symbol_consumers.get((c, sym_name))
                )
            }
            if not effective_consumers:
                findings.append(
                    DeadCodeFinding(
                        ecosystem="python",
                        file=mod.rel_posix,
                        line=lineno,
                        rule_id="unused-symbol",
                        symbol=sym_name,
                        message=f"unreferenced top-level symbol {sym_name!r}",
                    )
                )
            elif all(c in modules and modules[c].is_test for c in effective_consumers):
                findings.append(
                    DeadCodeFinding(
                        ecosystem="python",
                        file=mod.rel_posix,
                        line=lineno,
                        rule_id="test-only-export",
                        symbol=sym_name,
                        message=f"symbol {sym_name!r} is referenced only by test modules",
                    )
                )

    findings.extend(_run_optional_vulture(orig_repo, tree_root, entries, findings))
    return findings


def _run_optional_vulture(
    orig_repo: Path,
    tree_root: Path,
    entries: set[Path],
    existing: list[DeadCodeFinding],
) -> list[DeadCodeFinding]:
    venv_vulture = orig_repo / ".venv" / "bin" / "vulture"
    vulture_bin = str(venv_vulture) if venv_vulture.is_file() and os.access(venv_vulture, os.X_OK) else shutil.which("vulture")
    if not vulture_bin:
        return []
    already = {(f.file, f.symbol) for f in existing}
    cmd = [vulture_bin, ".", "--min-confidence", "80", "--exclude", "tests,test,__tests__,fixtures,node_modules,.venv"]
    try:
        proc = subprocess.run(cmd, cwd=tree_root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode not in (0, 3):
        return []
    extra: list[DeadCodeFinding] = []
    for line in proc.stdout.splitlines():
        m = _VULTURE_LINE_RE.match(line.strip())
        if not m:
            continue
        rel_file = Path(m["file"]).as_posix().lstrip("./")
        abs_file = (tree_root / rel_file).resolve()
        if not abs_file.is_relative_to(tree_root) or abs_file in entries or is_test_rel_path(Path(rel_file)):
            continue
        sym = m["name"]
        if (rel_file, sym) in already:
            continue
        already.add((rel_file, sym))
        extra.append(
            DeadCodeFinding(
                ecosystem="python",
                file=rel_file,
                line=int(m["line"]),
                rule_id=f"vulture-unused-{m['kind']}",
                symbol=sym,
                message=f"vulture ({m['conf']}%): unused {m['kind']} {sym!r}",
            )
        )
    return extra


def _run_sandboxed_knip(cmd: list[str], cwd: Path, writable_tmp: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    if sys.platform == "darwin" and _SANDBOX_EXEC.is_file():
        tmp_escaped = json.dumps(str(writable_tmp.resolve()), ensure_ascii=False)
        profile = (
            "(version 1)\n(allow default)\n(deny network*)\n(deny file-write*)\n"
            f'(allow file-write* (subpath {tmp_escaped}) (literal "/dev/null"))\n'
        )
        full_cmd = [str(_SANDBOX_EXEC), "-p", profile, *cmd]
    else:
        full_cmd = cmd
    return subprocess.run(full_cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)


def scan_javascript_knip(
    orig_repo: Path,
    tree_root: Path,
    files: list[Path],
    entries: set[Path],
) -> tuple[list[DeadCodeFinding], str]:
    """Return (findings, knip_status: 'not_applicable' | 'knip_unavailable' | 'ok' | 'error')."""
    has_js = any(p.suffix in JS_SUFFIXES or p.name == "package.json" for p in files if not is_test_rel_path(p.relative_to(tree_root)))
    if not has_js:
        return [], "not_applicable"

    pkg_manifests = [p for p in files if p.name == "package.json" and not is_test_rel_path(p.relative_to(tree_root))]
    global_knip = shutil.which("knip")
    if not pkg_manifests:
        return [], "knip_unavailable"

    findings: list[DeadCodeFinding] = []
    found_any_bin = False
    ran_any = False
    had_error = False

    for snap_pkg in pkg_manifests:
        rel_dir = snap_pkg.parent.relative_to(tree_root)
        orig_pkg_dir = orig_repo / rel_dir
        local_knip = orig_pkg_dir / "node_modules" / ".bin" / "knip"
        root_knip = orig_repo / "node_modules" / ".bin" / "knip"
        knip_bin: str | None = None
        orig_nm: Path | None = None
        if local_knip.is_file() and os.access(local_knip, os.X_OK):
            knip_bin = str(local_knip)
            orig_nm = orig_pkg_dir / "node_modules"
        elif root_knip.is_file() and os.access(root_knip, os.X_OK):
            knip_bin = str(root_knip)
            orig_nm = orig_repo / "node_modules"
        elif global_knip:
            knip_bin = global_knip
            if (orig_pkg_dir / "node_modules").is_dir():
                orig_nm = orig_pkg_dir / "node_modules"

        if not knip_bin:
            continue
        found_any_bin = True

        snap_nm = snap_pkg.parent / "node_modules"
        linked_nm = False
        with tempfile.TemporaryDirectory(prefix="bbx-knip-tmp-") as tmp_str:
            tmp_dir = Path(tmp_str).resolve()
            cfg_file = tmp_dir / "knip.config.json"
            entry_rels = sorted(
                p.relative_to(snap_pkg.parent).as_posix()
                for p in entries
                if p.suffix in JS_SUFFIXES and p.is_relative_to(snap_pkg.parent)
            )
            cfg_data: dict[str, Any] = {}
            if entry_rels:
                cfg_data["entry"] = ["{index,src/index}.{js,jsx,ts,tsx,mjs,cjs,mts,cts}", *entry_rels]
            cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

            try:
                if orig_nm is not None and not os.path.lexists(snap_nm):
                    snap_nm.symlink_to(orig_nm.resolve(), target_is_directory=True)
                    linked_nm = True
                env = {
                    **os.environ,
                    "TMPDIR": str(tmp_dir),
                    "HOME": str(tmp_dir),
                    "XDG_CACHE_HOME": str(tmp_dir),
                    "npm_config_cache": str(tmp_dir / "npm-cache"),
                    "npm_config_offline": "true",
                    "COREPACK_ENABLE_NETWORK": "0",
                    "NO_UPDATE_NOTIFIER": "1",
                }
                proc = _run_sandboxed_knip(
                    [knip_bin, "--config", str(cfg_file), "--include", "files,exports,dependencies", "--reporter", "json", "--no-exit-code"],
                    snap_pkg.parent,
                    tmp_dir,
                    env,
                )
            except (OSError, subprocess.SubprocessError):
                had_error = True
                continue
            finally:
                if linked_nm:
                    snap_nm.unlink(missing_ok=True)

            if proc.returncode != 0 or not proc.stdout.strip():
                had_error = True
                continue
            try:
                report = json.loads(proc.stdout)
            except ValueError:
                had_error = True
                continue
            if not isinstance(report, dict):
                had_error = True
                continue
            ran_any = True
            findings.extend(_parse_knip_report(tree_root, snap_pkg.parent, report, entries))

    if not found_any_bin:
        return [], "knip_unavailable"
    if had_error or not ran_any:
        return findings, "knip_error"
    return findings, "ok"


def _parse_knip_report(tree_root: Path, pkg_dir: Path, report: dict[str, Any], entries: set[Path]) -> list[DeadCodeFinding]:
    out: list[DeadCodeFinding] = []
    seen_files: set[str] = set()

    def _norm_file(raw: Any) -> tuple[Path, str] | None:
        if not isinstance(raw, str) or not raw:
            return None
        cand = (pkg_dir / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
        if not cand.is_relative_to(tree_root):
            return None
        return cand, cand.relative_to(tree_root).as_posix()

    for raw_f in report.get("files") or ():
        norm = _norm_file(raw_f)
        if norm and norm[0] not in entries and norm[1] not in seen_files:
            seen_files.add(norm[1])
            out.append(DeadCodeFinding("javascript", norm[1], 1, "knip-unused-file", "<file>", "Knip found no module consumer"))

    for item in report.get("issues") or ():
        if not isinstance(item, dict):
            continue
        norm = _norm_file(item.get("file"))
        if norm is None:
            continue
        abs_f, rel_f = norm
        if item.get("files") and abs_f not in entries and rel_f not in seen_files:
            seen_files.add(rel_f)
            out.append(DeadCodeFinding("javascript", rel_f, 1, "knip-unused-file", "<file>", "Knip found no module consumer"))
        if abs_f in entries:
            continue
        for exp in item.get("exports") or ():
            if isinstance(exp, dict) and isinstance(exp.get("name"), str):
                line = exp["line"] if type(exp.get("line")) is int and exp["line"] > 0 else 1
                name = exp["name"]
                out.append(DeadCodeFinding("javascript", rel_f, line, "knip-unused-export", name, f"Knip found no consumer for export {name!r}"))
        for dep_field in ("dependencies", "devDependencies"):
            for dep in item.get(dep_field) or ():
                dep_name = dep.get("name") if isinstance(dep, dict) else (dep if isinstance(dep, str) else None)
                if isinstance(dep_name, str) and dep_name:
                    out.append(DeadCodeFinding("javascript", rel_f, 1, "knip-unused-dependency", dep_name, f"Knip found unused dependency {dep_name!r}"))
    return out


def findings_to_inventory(findings: list[DeadCodeFinding]) -> dict[str, dict[str, int]]:
    inventory: dict[str, Counter[str]] = {}
    for item in findings:
        inventory.setdefault(item.file, Counter())[item.digest] += 1
    return {file: dict(sorted(counts.items())) for file, counts in sorted(inventory.items()) if counts}


def _is_js_baseline_path(rel_file: str) -> bool:
    p = Path(rel_file)
    return p.suffix in JS_SUFFIXES or p.name == "package.json"


def sweep_snapshot_dead_code(
    steward: StewardWorkspace,
    orig_repo: Path,
    tree_root: Path,
    *,
    seed_baseline: bool = False,
    prev_knip_status: str = "unscanned",
) -> dict[str, Any]:
    """Run Python + JS/TS mechanical dead-code sweep on a materialized tree and reconcile ratchet baseline."""
    orig_repo = orig_repo.resolve()
    tree_root = tree_root.resolve()
    files = _iter_tree_files(tree_root)
    entries, entry_symbols, py_roots = discover_host_entries(tree_root, files)
    py_findings = scan_python_dead_code(orig_repo, tree_root, files, entries, entry_symbols, py_roots)
    js_findings, knip_status = scan_javascript_knip(orig_repo, tree_root, files, entries)
    all_findings = sorted([*py_findings, *js_findings], key=lambda f: (f.file, f.line, f.rule_id, f.symbol))
    current_inv = findings_to_inventory(all_findings)

    baseline, is_in_repo = steward.load_dead_code_baseline(orig_repo)
    if seed_baseline:
        if not is_in_repo and (current_inv or knip_status != "knip_unavailable"):
            steward.save_dead_code_baseline(orig_repo, current_inv)
            baseline = current_inv
        return {
            "seeded": True,
            "knip_status": knip_status,
            "added_findings": [],
            "retired_count": 0,
            "active_debt_count": sum(sum(c.values()) for c in current_inv.values()),
            "total_findings": len(all_findings),
        }

    # If Knip just became available on a previously knip_unavailable repo, seed ONLY the initial JS findings once
    if prev_knip_status == "knip_unavailable" and knip_status == "ok" and js_findings and not is_in_repo:
        js_inv = findings_to_inventory(js_findings)
        merged_base = {f: dict(c) for f, c in baseline.items()}
        for f, counts in js_inv.items():
            dst = merged_base.setdefault(f, {})
            for dg, cnt in counts.items():
                dst[dg] = max(dst.get(dg, 0), cnt)
        steward.save_dead_code_baseline(orig_repo, merged_base)
        baseline = merged_base

    running: dict[str, Counter[str]] = {}
    added: list[dict[str, Any]] = []
    for item in all_findings:
        cnts = running.setdefault(item.file, Counter())
        cnts[item.digest] += 1
        allowed = baseline.get(item.file, {}).get(item.digest, 0)
        if cnts[item.digest] > allowed:
            added.append(asdict(item))

    # Preserve existing JS/TS baseline entries whenever Knip was unavailable or errored on this pass
    effective_inv = dict(current_inv)
    if knip_status not in {"ok", "not_applicable"}:
        for f, counts in baseline.items():
            if _is_js_baseline_path(f) and f not in effective_inv:
                effective_inv[f] = dict(counts)
        effective_inv = dict(sorted(effective_inv.items()))

    old_total = sum(sum(c.values()) for c in baseline.values())
    cur_total = sum(sum(c.values()) for c in effective_inv.values())
    retired = 0
    if not added and cur_total < old_total:
        retired = old_total - cur_total
        if not is_in_repo:
            steward.save_dead_code_baseline(orig_repo, effective_inv)

    return {
        "seeded": False,
        "knip_status": knip_status,
        "added_findings": added,
        "retired_count": retired,
        "active_debt_count": cur_total,
        "total_findings": len(all_findings),
    }
