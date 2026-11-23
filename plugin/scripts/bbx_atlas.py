#!/usr/bin/env python3
"""Read-only blackbox atlas graph built from live Git files and optional ARCHITECTURE.md rows."""

import argparse
import ast
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import stat
import subprocess
import time
from typing import Any, Dict, List
from urllib.parse import quote

import bbx_schema
import telemetry_store
from guards import policy


CODE_SUFFIXES = frozenset(".py .sh .js .mjs .cjs .ts .tsx .jsx .go .rs .java .rb .applescript".split())
JS_SUFFIXES = tuple(".js .mjs .cjs .ts .tsx .jsx".split())
EXCLUDED_DIRS = frozenset("test tests __tests__ fixtures archive archived node_modules dist build .git".split())
GENERIC_WORDS = frozenset("agent bbx control global isolation js module plugin py sh squad".split())
MAX_NODES = 24
MAX_DEPTH = 5
NAME_TIMEOUT = 180
NAME_BACKOFF = 1800
WORDS = re.compile(r"[/_.-]+")
TICKS = re.compile(r"`([^`\n]+)`")
TAG_LEADING_CODE = re.compile(r"^[^\s`]+`(?=\s)")
TAG_PARENS = re.compile(r"\([^()（）]*\)|（[^()（）]*）")
TAG_SEPARATOR = re.compile(r"[，,、；;：:（(]")
TAG_PREFIX = re.compile(r"^(?:(?:统一|负责)\s*)+")
BOUNDARY_PATH = re.compile(r"[^\s`，。；：、（）《》“”]+")
ABSOLUTE_PATH = re.compile(
    r"""(?<![A-Za-z0-9_./\\])(?:~?/|[A-Za-z]:[/\\]|\\\\)[^\s`"'<>|,;()\[\]{}，。；：、（）《》“”]*"""
)
FILE_NAME = re.compile(
    r"(?<![\w.-])[\w.-]+\.(?:" + "|".join(sorted(suffix[1:] for suffix in CODE_SUFFIXES)) + r")(?![\w.-])"
)
PYTHON_CALLS = {"run", "Popen", "check_output", "check_call", "call", "spec_from_file_location", "import_module"}
JS_EXEC = {"execFile", "execFileSync", "spawn", "spawnSync", "fork"}
JS_PATH_CALLS = {"join", "resolve", "realpathSync", "fileURLToPath", "URL"}
JS_TOKEN = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|'(?:\\.|[^'\\])*'"""
    r'''|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`'''
    r"""|/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n])+/[a-z]*|[A-Za-z_$][\w$]*|=>|[^\s]"""
)
HAN_NAME = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]{1,4}")
LOCK_FD_ENV = "BBX_ATLAS_LOCK_FD"


def empty_graph(source_mode: str = "doc_only") -> Dict[str, Any]:
    return {"layers": [], "nodes": [], "edges": [], "pruned_count": 0, "source_mode": source_mode}


def _git(workspace, *args):
    try:
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(workspace), *args],
            stderr=subprocess.DEVNULL, timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _tracked_files(root):
    raw = _git(root, "ls-files", "-z")
    if raw is None:
        return None
    directories = {}
    files = set()
    for entry in filter(None, raw.split(b"\0")):
        relative = os.fsdecode(entry)
        path = root / relative
        try:
            if path.parent not in directories:
                directories[path.parent] = path.parent.resolve() == path.parent
            if directories[path.parent] and stat.S_ISREG(path.lstat().st_mode):
                files.add(relative)
        except (OSError, RuntimeError):
            continue
    return files


def _is_code(path):
    name = posixpath.basename(path).lower()
    stem, suffix = posixpath.splitext(name)
    return (
        suffix in CODE_SUFFIXES
        and not name.startswith(("test_", "selftest"))
        and not stem.endswith((".test", ".spec", "_test"))
        and "_archived" not in path.lower()
        and not EXCLUDED_DIRS.intersection(path.lower().split("/")[:-1])
    )


def _safe_text(value, limit, workspace):
    value = value if isinstance(value, str) else ""
    if workspace:
        value = value.replace(str(workspace) + os.sep, "").replace(str(workspace), "")
    return ABSOLUTE_PATH.sub("", value).strip()[:limit]


def _node(node_id, label, tag="", only_does="", never_does="", unmapped=False):
    return {
        "id": node_id, "label": label, "tag": tag, "layer": "L0",
        "only_does": only_does, "never_does": never_does, "path": "",
        "hot": False, "active_goal": "", "unmapped": unmapped,
    }


def _path_like(fragment):
    return posixpath.splitext(fragment)[1].lower() in CODE_SUFFIXES or (
        "/" in fragment and not re.search(r"\s/|/\s", fragment)
    )


def _fragments(text):
    # The table parser strips Markdown ticks at cell boundaries.
    parts = text.split("`")
    if len(parts) == 1:
        candidate = text.strip()
        return [candidate] if candidate and BOUNDARY_PATH.fullmatch(candidate) else []
    if BOUNDARY_PATH.fullmatch(parts[0].strip()) and _path_like(parts[0]):
        text = "`" + text
    tail = parts[-1].strip()
    if BOUNDARY_PATH.fullmatch(tail) and _path_like(tail):
        text += "`"
    return [fragment.strip() for fragment in TICKS.findall(text)]


def _term(word):
    # Match role nouns such as publisher to the same term in a command name.
    if len(word) >= 7 and word.endswith("er"):
        return word[:-2]
    return word


def _words(path):
    return {_term(word) for word in WORDS.split(path.casefold()) if word}


def _registered_tag(row, root):
    status = row.get("status", row.get("tag"))
    if status:
        return _safe_text(status, 8, root)
    description = row.get("only_does")
    if not isinstance(description, str):
        return ""
    description = description.strip()
    # The table parser strips backticks at cell boundaries, including around a path-only cell.
    if BOUNDARY_PATH.fullmatch(description) and _path_like(description):
        return ""
    description = TAG_LEADING_CODE.sub("", description)
    if description.count("`") % 2:
        description += "`"
    description = TICKS.sub("", description)
    while (without_parens := TAG_PARENS.sub("", description)) != description:
        description = without_parens
    first_phrase = TAG_SEPARATOR.split(description, maxsplit=1)[0]
    first_phrase = TAG_PREFIX.sub("", first_phrase.lstrip())
    safe_phrase = _safe_text(first_phrase, len(first_phrase), root)
    return " ".join(safe_phrase.split())[:8].rstrip()


def _registered(rows, root, tracked, files):
    nodes = {}
    fields = {}
    for row in rows:
        label = _safe_text(row.get("module_id"), 64, root)
        node_id = quote(label, safe="._-/", errors="surrogatepass")
        if not node_id or node_id in nodes:
            continue
        nodes[node_id] = _node(
            node_id, label, _registered_tag(row, root),
            _safe_text(row.get("only_does"), 160, root),
            _safe_text(row.get("never_does"), 160, root),
        )
        fields[node_id] = row
    if tracked is None:
        return nodes, {}, 0

    basenames = defaultdict(list)
    code_dirs = defaultdict(list)
    all_dirs = set()
    for path in tracked:
        basenames[posixpath.basename(path)].append(path)
        parent = posixpath.dirname(path)
        while parent:
            all_dirs.add(parent)
            if path in files:
                code_dirs[parent].append(path)
            parent = posixpath.dirname(parent)

    claims = {}
    missing = set()
    for node_id, row in fields.items():
        saw_path = found_path = False
        for field in ("only_does", "flow"):
            for fragment in _fragments(row.get(field, "") or ""):
                saw_path |= _path_like(fragment)
                fragment = fragment.removeprefix("./").rstrip("/")
                if fragment in tracked:
                    candidates = [fragment] if fragment in files else []
                    rank = (2, 0, node_id)
                elif fragment in all_dirs:
                    candidates = code_dirs[fragment]
                    rank = (3, fragment.count("/"), node_id)
                elif len(basenames.get(fragment, ())) == 1:
                    candidates = [path for path in basenames[fragment] if path in files]
                    rank = (2, 0, node_id)
                else:
                    continue
                found_path = True
                for path in candidates:
                    if path not in claims or rank > claims[path]:
                        claims[path] = rank
        if saw_path and not found_path:
            missing.add(node_id)

    terms = {
        node_id: _words(nodes[node_id]["label"]) - GENERIC_WORDS
        for node_id in nodes
    }
    for path in files.keys() - claims.keys():
        stem = posixpath.splitext(path)[0]
        file_terms = _words(posixpath.basename(stem)) - GENERIC_WORDS
        path_terms = _words(stem) - GENERIC_WORDS
        for node_id, words in terms.items():
            hits = len(words & path_terms)
            if hits >= 2 or (file_terms and file_terms <= words):
                rank = (1, hits, node_id)
                if path not in claims or rank > claims[path]:
                    claims[path] = rank
    owners = {path: rank[2] for path, rank in claims.items()}
    pruned = missing - set(owners.values())
    for node_id in pruned:
        del nodes[node_id]
    return nodes, owners, len(pruned)


def _python_names(path):
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return (".".join(parts[index:]) for index in range(len(parts)))


def _python_refs(source, path, modules, files, script_refs):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return

    def resolve(name, level):
        if not level:
            return modules.get(name)
        directory = posixpath.dirname(path)
        for _ in range(level - 1):
            if not directory:
                return None
            directory = posixpath.dirname(directory)
        stem = posixpath.join(directory, name.replace(".", "/")).rstrip("/")
        for candidate in (stem + ".py", posixpath.join(stem, "__init__.py")):
            if candidate in files:
                return candidate
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield resolve(alias.name, 0), 2
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            yield resolve(base, node.level), 2
            for alias in node.names:
                yield resolve(".".join(filter(None, (base, alias.name))), node.level), 2
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name not in PYTHON_CALLS:
                continue
            if name == "spec_from_file_location":
                args = node.args[1:2]
                keywords = {"location"}
            else:
                args = node.args[:1]
                keywords = {"name"} if name == "import_module" else {"args", "executable"}
            pending = args + [kw.value for kw in node.keywords if kw.arg in keywords]
            while pending:
                expr = pending.pop()
                if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                    yield from script_refs(expr.value)
                elif isinstance(expr, (ast.List, ast.Tuple, ast.BinOp, ast.JoinedStr, ast.Starred)):
                    pending.extend(ast.iter_child_nodes(expr))
                elif isinstance(expr, ast.Call):
                    pending.extend(expr.args)


def _relative_js(origin, target, files):
    stem = posixpath.normpath(posixpath.join(posixpath.dirname(origin), target))
    candidates = [stem]
    if not posixpath.splitext(stem)[1]:
        candidates.extend(stem + suffix for suffix in JS_SUFFIXES)
        candidates.extend(posixpath.join(stem, "index" + suffix) for suffix in JS_SUFFIXES)
    return next((candidate for candidate in candidates if candidate in files), None)


@contextmanager
def _open_regular(path):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Atlas input must be a regular file")
        yield stream


class _JavaScript:
    """Index lexical bindings, then follow only expressions used by a process call."""

    def __init__(self, source):
        self.tokens = []
        self.newlines = set()
        self.close = {}
        self.scope = []
        stack = []
        scope = -1
        end = 0
        for match in JS_TOKEN.finditer(source):
            token = match[0]
            if token.startswith(("//", "/*")):
                continue
            i = len(self.tokens)
            if "\n" in source[end:match.start()]:
                self.newlines.add(i)
            end = match.end()
            self.tokens.append(token)
            self.scope.append(scope)
            if token in ("(", "[", "{"):
                stack.append(i)
                if token == "{":
                    scope = i
            elif token in (")", "]", "}") and stack:
                opening = stack.pop()
                self.close[opening] = i
                if token == "}":
                    scope = self.scope[opening]
        self.bindings = {}
        self._index_bindings()

    def _top(self, start, end):
        while start < end:
            yield start
            start = self.close.get(start, start) + 1

    def _end(self, start):
        # End of an initializer or return, including automatic semicolon insertion.
        t = self.tokens
        for i in self._top(start, len(t)):
            if t[i] in (",", ";", ")", "]", "}"):
                return i
            if i > start and i in self.newlines and t[i] not in (".", "(", "[", "+", "?", ":") and t[i-1] not in (".", "+", "?", ":", "=>"):
                return i
        return len(t)

    def _index_bindings(self):
        t = self.tokens
        bodies = {}
        for i, token in enumerate(t):
            if token in ("const", "let", "var"):
                j = i + 1
                while j + 2 < len(t) and t[j+1] == "=":
                    start = j + 2
                    end = self._end(start)
                    key = self.scope[i], t[j]
                    if t[start:start+3] == ["(", ")", "=>"]:
                        start += 3
                        if t[start:start+1] == ["{"]:
                            bodies[start] = []
                            self.bindings[key] = True, bodies[start]
                        else:
                            self.bindings[key] = True, [(start, end)]
                    else:
                        self.bindings[key] = False, [(start, end)]
                    if t[end:end+1] != [","]:
                        break
                    j = end + 1
            elif token == "function" and i + 2 < len(t):
                args = i + 1 if t[i+1] == "(" else i + 2
                body = self.close.get(args, -1) + 1
                if body and t[body:body+1] == ["{"]:
                    bodies[body] = []
                    if args == i + 2 and body == args + 2:
                        self.bindings[self.scope[i], t[i+1]] = True, bodies[body]
            elif token == "return" and i + 1 not in self.newlines:
                scope = self.scope[i]
                while scope >= 0 and scope not in bodies:
                    scope = self.scope[scope]
                if scope in bodies:
                    bodies[scope].append((i+1, self._end(i+1)))

    def _scripts(self, start, end, unique):
        t = self.tokens
        pending, visited = [(start, end)], set()
        while pending:
            i, end = pending.pop()
            while i < end:
                token = t[i]
                if token[0] in "'\"`":
                    name = posixpath.basename(token[1:-1])
                    if name.endswith((".py", ".sh")) and name in unique:
                        yield unique[name], 1
                elif token in ("(", "[") and i in self.close:
                    pending.append((i+1, self.close[i]))
                elif token.isidentifier():
                    call = t[i+1:i+2] == ["("] and i+1 in self.close
                    if call and token in JS_PATH_CALLS:
                        pending.append((i+2, self.close[i+1]))
                    elif t[i-1:i] != ["."] and t[i+1:i+2] != ["."]:
                        scope = self.scope[i]
                        while scope >= 0 and (scope, token) not in self.bindings:
                            scope = self.scope[scope]
                        key = scope, token
                        binding = self.bindings.get(key)
                        if binding and key not in visited and binding[0] == call and (not call or t[i+2] == ")"):
                            visited.add(key)
                            pending.extend(binding[1])
                    if call:
                        i += 1
                i = self.close.get(i, i) + 1

    def references(self, path, files, unique):
        t = self.tokens
        for i, token in enumerate(t):
            if token in ("from", "import", "require"):
                j = i + 1 + (t[i+1:i+2] == ["("])
                if j < len(t) and t[j][0] in "'\"" and t[j][1:].startswith(("./", "../")):
                    yield _relative_js(path, t[j][1:-1], files), 2
            if token in JS_EXEC and t[i+1:i+2] == ["("] and i+1 in self.close:
                start, end = i+2, self.close[i+1]
                # Only the executable and argv can name scripts. Options and callbacks cannot.
                commas = (j for j in self._top(start, end) if t[j] == ",")
                next(commas, None)
                yield from self._scripts(start, next(commas, end), unique)


def _shell_refs(source, python_refs, script_refs):
    lines = iter(source.splitlines(keepends=True))
    for line in lines:
        while line.endswith("\\\n"):
            line = line[:-2] + next(lines, "")
        if line.lstrip().startswith("#") or not ("<<" in line or FILE_NAME.search(line)):
            continue
        lexer = shlex.shlex(line, posix=True, punctuation_chars="();&|<>")
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            continue
        command = ""
        heredocs = []
        for i, word in enumerate(words):
            if re.fullmatch(r"[();&|]+", word):
                command = ""
            elif word == "<<" and i+1 < len(words):
                marker = re.fullmatch(r"(-?)([A-Za-z_]\w*)", words[i+1])
                if marker:
                    heredocs.append((marker, command))
            elif not command:
                if word in {"if", "then", "elif", "else", "do", "while", "!", "exec", "env", "command"} or "=" in word:
                    continue
                command = posixpath.basename(word)
                yield from script_refs(word)
            elif command in {"python", "python3", "sh", "bash", "zsh", "node", "source", "."}:
                yield from script_refs(word)
        for marker, interpreter in heredocs:
            body = []
            for line in lines:
                if marker[1]:
                    line = line.lstrip("\t")
                if line.rstrip("\r\n") == marker[2]:
                    break
                body.append(line)
            if interpreter in {"python", "python3"}:
                yield from python_refs("".join(body))


def _references(root, files):
    names = defaultdict(list)
    imports = defaultdict(list)
    for path, suffix in files.items():
        names[posixpath.basename(path)].append(path)
        if suffix == ".py":
            for name in _python_names(path):
                imports[name].append(path)
    unique = {name: paths[0] for name, paths in names.items() if len(paths) == 1}
    modules = {name: paths[0] for name, paths in imports.items() if len(paths) == 1}

    def script_refs(literal):
        basename = posixpath.basename(literal)
        if basename in unique:
            yield unique[basename], 1
        else:
            for match in FILE_NAME.finditer(literal):
                if match[0] in unique:
                    yield unique[match[0]], 1

    edges, executables = {}, set()
    for path, suffix in files.items():
        try:
            with _open_regular(root / path) as stream:
                raw = stream.read() if suffix in (".py", ".sh", *JS_SUFFIXES) else stream.read(2)
        except OSError:
            continue
        if raw.startswith(b"#!") or suffix == ".sh":
            executables.add(path)
        if b"\0" in raw:
            continue
        source = raw.decode("utf-8", errors="replace")

        def python_refs(text):
            return _python_refs(text, path, modules, files, script_refs)

        if suffix == ".py":
            refs = python_refs(source)
        elif suffix == ".sh":
            refs = _shell_refs(source, python_refs, script_refs)
        elif suffix in JS_SUFFIXES:
            refs = _JavaScript(source).references(path, files, unique)
        else:
            continue
        for target, weight in refs:
            if target and target != path:
                pair = path, target
                edges[pair] = max(edges.get(pair, 0), weight)
    return edges, executables


def _discover(nodes, owners, files, refs):
    related = defaultdict(set)
    for source, targets in refs.items():
        for target in targets:
            if posixpath.dirname(source) != posixpath.dirname(target):
                continue
            if source in owners and target not in owners:
                related[target].add(owners[source])
            elif target in owners and source not in owners:
                related[source].add(owners[target])
    for path, votes in related.items():
        if len(votes) == 1:
            owners[path], = votes

    groups = defaultdict(list)
    for path in sorted(files.keys() - owners.keys()):
        directory = posixpath.dirname(path)
        groups[directory + "/" if directory else path].append(path)
    while len(nodes) + len(groups) > MAX_NODES and len(groups) > 1:
        smallest = min(
            (path for path in groups if path != "./"),
            key=lambda path: (len(groups[path]), -path.count("/"), path),
        )
        parent = posixpath.dirname(smallest.rstrip("/"))
        groups[parent + "/" if parent else "./"].extend(groups.pop(smallest))
    for path, members in sorted(groups.items()):
        if path.endswith("/"):
            label = "根目录" if path == "./" else path.rstrip("/")[:64]
        else:
            label = _safe_text(posixpath.splitext(path)[0], 64, None)
        node_id = "unmapped:" + quote(path, safe="/", errors="surrogatepass")
        nodes[node_id] = _node(node_id, label, "未登记", unmapped=True)
        nodes[node_id]["path"] = path
        owners.update(dict.fromkeys(members, node_id))


def _read_json(path):
    try:
        with _open_regular(path) as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _add_metadata(root, nodes, owners):
    recent = _git(root, "log", "-n", "15", "--name-only", "--format=", "--relative", "-z") or b""
    for entry in recent.split(b"\0"):
        path = os.fsdecode(entry)
        if path in owners:
            nodes[owners[path]]["hot"] = True

    members = defaultdict(list)
    for path, owner in owners.items():
        members[owner].append(path)
    for node_id, paths in members.items():
        if nodes[node_id]["unmapped"]:
            continue
        if len(paths) == 1:
            nodes[node_id]["path"] = paths[0]
        else:
            common = posixpath.commonpath(paths)
            nodes[node_id]["path"] = common + "/" if common else "./"

    try:
        common = bbx_schema._repo_common_git(str(root))
        receipts = sorted((Path(common) / "gate-receipts" / "worktrees").glob("*.json")) if common else []
    except (OSError, ValueError):
        return
    matches = bbx_schema.match_scope_pattern
    for path in receipts:
        receipt = _read_json(path)
        wt = receipt.get("wt_real")
        goal = _safe_text(receipt.get("goal"), 60, root)
        if not goal or not isinstance(wt, str) or not Path(wt).is_absolute() or not Path(wt).is_dir():
            continue
        allowed = _read_json(Path(wt) / ".task-tmp" / "scope.json").get("allowed")
        if not isinstance(allowed, list) or any(not isinstance(pattern, str) for pattern in allowed):
            continue
        if set(allowed) == {"**"}:
            continue
        for node_id, paths in members.items():
            node = nodes[node_id]
            display_path = node["path"]
            if not node["active_goal"] and any(
                any(matches(member, pattern) for member in paths)
                or (display_path.endswith("/") and (
                    matches(display_path.rstrip("/"), pattern) or matches(pattern, display_path)
                ))
                for pattern in allowed
            ):
                node["active_goal"] = goal


def _layout(nodes, edges):
    if not nodes:
        return []
    outgoing = {node_id: [] for node_id in nodes}
    for source, target in sorted(edges):
        outgoing[source].append(target)

    # Reverse DFS back edges for layout while preserving the actual call direction in the graph.
    dag = {node_id: set() for node_id in nodes}
    active, visited = set(), set()
    for start in sorted(nodes):
        if start in visited:
            continue
        visited.add(start)
        active.add(start)
        stack = [(start, iter(outgoing[start]))]
        while stack:
            source, children = stack[-1]
            target = next(children, None)
            if target is None:
                active.remove(source)
                stack.pop()
            elif target in active:
                dag[target].add(source)
            else:
                dag[source].add(target)
                if target not in visited:
                    visited.add(target)
                    active.add(target)
                    stack.append((target, iter(outgoing[target])))

    incoming = {node_id: set() for node_id in nodes}
    for source, targets in dag.items():
        for target in targets:
            incoming[target].add(source)
    degrees = {node_id: len(parents) for node_id, parents in incoming.items()}
    queue = deque(sorted(node_id for node_id in degrees if not degrees[node_id]))
    depths = dict.fromkeys(nodes, 0)
    while queue:
        source = queue.popleft()
        for target in dag[source]:
            depths[target] = max(depths[target], depths[source] + 1)
            degrees[target] -= 1
            if not degrees[target]:
                queue.append(target)
    bottom = max(depths.values())
    layers = [[] for _ in range(min(bottom, MAX_DEPTH) + 1)]
    for node_id in sorted(nodes):
        depth = bottom if incoming[node_id] and not dag[node_id] else depths[node_id]
        if bottom > MAX_DEPTH:
            depth = round(depth * MAX_DEPTH / bottom)
        layers[depth].append(node_id)
        nodes[node_id]["layer"] = f"L{depth}"

    positions = {node_id: index for layer in layers for index, node_id in enumerate(layer)}

    def sweep(indices, neighbors):
        for depth in indices:
            layer_id = f"L{depth}"

            def center(node_id):
                ranks = [positions[peer] for peer in neighbors[node_id] if nodes[peer]["layer"] != layer_id]
                return sum(ranks) / len(ranks) if ranks else positions[node_id]

            layers[depth].sort(key=center)
            positions.update((node_id, index) for index, node_id in enumerate(layers[depth]))

    for _ in range(4):
        sweep(range(1, len(layers)), incoming)
        sweep(range(len(layers) - 2, -1, -1), dag)
    return layers


def _build_graph(root, parsed_rows):
    tracked = _tracked_files(root)
    files = {path: posixpath.splitext(path)[1].lower() for path in tracked or () if _is_code(path)}
    nodes, owners, pruned = _registered(parsed_rows, root, tracked, files)
    file_edges, _ = _references(root, files)
    refs = defaultdict(set)
    for source, target in file_edges:
        refs[source].add(target)
    _discover(nodes, owners, files, refs)
    edges = {
        (owners[source], owners[target])
        for source, targets in refs.items()
        for target in targets
        if owners[source] != owners[target]
    }
    if owners:
        _add_metadata(root, nodes, owners)
    ordered = _layout(nodes, edges)
    count = len(ordered)
    if count <= 1:
        labels = ["模块"] if count else []
    else:
        middle = ["核心"] if count == 3 else [f"核心{index}" for index in range(1, count - 1)]
        labels = ["入口", *middle, "底座"]
    return {
        "layers": [{"id": f"L{index}", "label": label, "why": "", "ai_named": False}
                   for index, label in enumerate(labels)],
        "nodes": [nodes[node_id] for layer in ordered for node_id in layer],
        "edges": [{"from": source, "to": target} for source, target in sorted(edges)],
        "pruned_count": pruned,
        "source_mode": "doc_only" if tracked is None else "hybrid" if parsed_rows else "code_only",
    }


def _cache_path(root):
    try:
        config = Path(bbx_schema.get_config_dir()).resolve()
        directory = config / "atlas_names"
        if config.is_relative_to(root) or directory.resolve() != directory:
            return None
        return directory / (telemetry_store.hash_repo(str(root)) + ".json")
    except (OSError, RuntimeError, ValueError):
        return None


def _valid_name(entry, root):
    if not isinstance(entry, dict):
        return None
    name, why = entry.get("name"), entry.get("why")
    if not isinstance(name, str) or not HAN_NAME.fullmatch(name):
        return None
    if not isinstance(why, str) or len(why) > 20:
        return None
    return {"name": name, "why": _safe_text(why, 20, root)}


def _read_cache(path, root):
    cache = _read_json(path)
    names = cache.get("names")
    names = {
        signature: entry for signature, value in names.items()
        if (entry := _valid_name(value, root))
    } if isinstance(names, dict) else {}
    fail_until = cache.get("fail_until")
    return {"names": names, "fail_until": fail_until if isinstance(fail_until, (int, float)) else 0}


def _layer_signatures(graph):
    members = defaultdict(list)
    for node in graph["nodes"]:
        members[node["layer"]].append(node["id"])
    return {layer["id"]: ",".join(sorted(members[layer["id"]])) for layer in graph["layers"]}


def _resolve_names(graph, names, signatures):
    entries = {}
    used = set()
    reused = {}
    for layer in graph["layers"]:
        layer_id = layer["id"]
        signature = signatures[layer_id]
        entry = names.get(signature)
        if entry is None:
            members = set(signature.split(","))
            best = 0.6
            for old_signature in sorted(names):
                previous = set(old_signature.split(","))
                similarity = len(members & previous) / len(members | previous)
                if similarity > best or (similarity == best and entry is None):
                    best, entry = similarity, names[old_signature]
            if entry is not None:
                reused[signature] = entry
        if entry and entry["name"] not in used:
            entries[layer_id] = entry
            used.add(entry["name"])

    # A fallback label can collide with an earlier cached name.
    while True:
        placeholders = {layer["label"] for layer in graph["layers"] if layer["id"] not in entries}
        demoted = [layer_id for layer_id, entry in entries.items() if entry["name"] in placeholders]
        if not demoted:
            break
        for layer_id in demoted:
            del entries[layer_id]
    return entries, reused


@contextmanager
def _name_lock(path, inherited=None):
    fd = inherited
    try:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if fd is None:
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, path.lstat()):
                raise OSError("Atlas lock changed")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None
        else:
            yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _apply_names(graph, root):
    if not graph["layers"] or (path := _cache_path(root)) is None:
        return
    signatures = _layer_signatures(graph)
    cache = _read_cache(path, root)
    entries, reused = _resolve_names(graph, cache["names"], signatures)
    allow_spawn = not os.environ.get("CODEX_BLACKBOX_CONFIG_DIR") or bool(os.environ.get("BBX_ATLAS_BRIDGE"))
    should_spawn = (
        allow_spawn and len(entries) < len(signatures) and cache["fail_until"] <= time.time()
        and not policy.is_workspace_paused_fast(str(root))
    )
    if reused or should_spawn:
        try:
            with _name_lock(path.with_suffix(".lock")) as fd:
                if fd is not None:
                    cache = _read_cache(path, root)
                    entries, reused = _resolve_names(graph, cache["names"], signatures)
                    if reused:
                        cache["names"].update(reused)
                        bbx_schema._atomic_write_json(str(path), cache)
                    if should_spawn and len(entries) < len(signatures) and cache["fail_until"] <= time.time():
                        # The worker inherits the held lock, covering process start as well as inference.
                        subprocess.Popen(
                            ["python3", "-B", str(Path(__file__).resolve()), "name-layers", "--workspace", str(root)],
                            env={**os.environ, LOCK_FD_ENV: str(fd)}, pass_fds=(fd,), start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
        except (OSError, ValueError):
            pass
    for layer in graph["layers"]:
        if entry := entries.get(layer["id"]):
            layer.update(label=entry["name"], why=entry["why"], ai_named=True)


def build_atlas_graph(workspace: str, parsed_rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Return the atlas graph contract for the panel.

    Contract (all paths repository-relative, never absolute):
      layers: [{id: "L0".."L5", label, why, ai_named}]  top = entry, bottom = leaves
        2~6 layers when there are edges. A nonempty graph without edges uses one layer.
      nodes:  [{id, label, tag, layer, only_does, never_does, path, hot, active_goal, unmapped}]
      edges:  [{from, to}]  caller -> callee
      pruned_count: int, source_mode: "hybrid" | "code_only" | "doc_only"
    """
    if not workspace:
        return empty_graph()
    root = Path(workspace).expanduser().resolve()
    graph = _build_graph(root, parsed_rows)
    _apply_names(graph, root)
    return graph


def _prompt(graph):
    directories = {
        part.casefold()
        for node in graph["nodes"] for part in posixpath.dirname(node["path"]).split("/") if part
    }

    def semantic(text, fallback):
        if text.casefold() in directories or not re.fullmatch(r"[\w -]+", text):
            return fallback
        return text

    layers = defaultdict(list)
    membership = {}
    for node in graph["nodes"]:
        layer = node["layer"]
        membership[node["id"]] = layer
        label = "未登记模块" if node["unmapped"] else semantic(node["label"], "已登记模块")
        tag = semantic(node["tag"], "")
        layers[layer].append(f"{label}（{tag}）" if tag else label)
    links = Counter(
        (membership[edge["from"]], membership[edge["to"]])
        for edge in graph["edges"] if membership[edge["from"]] != membership[edge["to"]]
    )
    return "\n".join([
        "根据各层的模块语义和层间调用，为每层起一个不同的中文概括名。",
        '只输出 JSON，格式为 {"layers":[{"id":"L0","name":"入口","why":"负责接受请求"}]}。',
        "name 使用一至四个汉字，why 最多二十字。",
        "",
        *(f"{layer} {'、'.join(labels)}" for layer, labels in layers.items()),
        *(f"{source} → {target}（{count}）" for (source, target), count in sorted(links.items())),
        "",
    ])


def _bridge_names(root, cache_path, graph):
    prompt = cache_path.with_suffix(".prompt.md")
    work = cache_path.parent / "work" / cache_path.stem
    if work.resolve() != work:
        return []
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(work.iterdir()):
        return []
    fd = os.open(prompt, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(_prompt(graph))
    bridge = os.environ.get("BBX_ATLAS_BRIDGE") or Path(__file__).resolve().parents[1] / "runtime" / "codex-bridge.sh"
    output = subprocess.check_output(
        ["sh", str(bridge), "run-reviewer", "--effort", "low", str(work), str(prompt)],
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=NAME_TIMEOUT,
        encoding="utf-8", errors="replace",
    )
    payload = json.loads(output[output.index("{"):output.rindex("}") + 1])
    return payload["layers"] if isinstance(payload, dict) and isinstance(payload.get("layers"), list) else []


def _name_layers(root, rows, inherited=None):
    path = _cache_path(root)
    if path is None:
        return
    with _name_lock(path.with_suffix(".lock"), inherited) as fd:
        if fd is None or policy.is_workspace_paused_fast(str(root)):
            return
        graph = _build_graph(root, rows)
        signatures = _layer_signatures(graph)
        cache = _read_cache(path, root)
        entries, reused = _resolve_names(graph, cache["names"], signatures)
        cache["names"].update(reused)
        if len(entries) == len(signatures) or cache["fail_until"] > time.time():
            if reused:
                bbx_schema._atomic_write_json(str(path), cache)
            return
        try:
            reply = _bridge_names(root, path, graph)
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            reply = []
        pending = set(signatures) - entries.keys()
        used = {entry["name"] for entry in entries.values()}
        accepted = {}
        for value in reply:
            if entry := _valid_name(value, root):
                layer_id = value.get("id")
                if isinstance(layer_id, str) and layer_id in pending and entry["name"] not in used:
                    accepted[signatures[layer_id]] = entry
                    pending.remove(layer_id)
                    used.add(entry["name"])
        cache["names"].update(accepted)
        cache["fail_until"] = 0 if accepted else time.time() + NAME_BACKOFF
        bbx_schema._atomic_write_json(str(path), cache)


def main():
    # Use the same optional Markdown table parser as status.
    from bbx_ctl import parse_workspace_atlas

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("graph", "name-layers"):
        commands.add_parser(command).add_argument("--workspace", required=True)
    args = parser.parse_args()
    root = Path(args.workspace).expanduser().resolve()
    rows = parse_workspace_atlas(str(root))
    if args.command == "graph":
        print(json.dumps(build_atlas_graph(str(root), rows), ensure_ascii=True))
    else:
        inherited = os.environ.pop(LOCK_FD_ENV, "")
        _name_layers(root, rows, int(inherited) if inherited.isdecimal() else None)


if __name__ == "__main__":
    main()
