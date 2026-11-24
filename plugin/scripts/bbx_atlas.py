#!/usr/bin/env python3
"""Read-only blackbox atlas graph built from live Git files and optional ARCHITECTURE.md rows."""

import argparse
import ast
from collections import Counter, defaultdict
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List
from urllib.parse import quote

import bbx_schema
import telemetry_store
from atlas_rows import CODE_SUFFIXES, parse_architecture_rows
from guards import git_fence, policy
from guards.defaults import ATLAS_DISPLAY_TEXT_LIMIT, ATLAS_MAX_NODES as MAX_NODES


JS_SUFFIXES = tuple(".js .mjs .cjs .ts .tsx .jsx".split())
EXCLUDED_DIRS = frozenset("test tests __tests__ fixtures archive archived node_modules dist build .git".split())
GENERIC_WORDS = frozenset("bbx plugin src lib pkg app main index".split()) | {ext[1:] for ext in CODE_SUFFIXES}
PACKAGE_MARKERS = {"__init__.py", "index.js", "index.mjs", "index.ts", "main.mjs", "app.js"}
SUBPACKAGE_MANIFESTS = {"package.json", "pyproject.toml", "Cargo.toml", "go.mod"}
MAX_DEPTH = 5
NAME_TIMEOUT = 180
NAME_BACKOFF = 1800
WORDS = re.compile(r"[/_.-]+")
TICKS = re.compile(r"`([^`\n]+)`")
HINT_QUOTE = re.compile(r"""`[^`\n]*`|'[^'\n]*'|"[^"\n]*"|“[^“”\n]*”|‘[^‘’\n]*’""")
HINT_SEPARATOR = re.compile(r"[\s,，、;；]+")
ROUTE_SEGMENT = re.compile(r"\[.+\]|\(.+\)")
TAG_SEPARATOR = re.compile(r"[，,、；;：:（(]")
FORWARDED = re.compile(r"向\s*`[^`\n]+`\s*转发")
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
JS_COMMENT = r"//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)"
JS_ATOM = (JS_COMMENT + r"""|'(?:\\.|[^'\\])*'""" + r'''|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`'''
           + r"|/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/[\\\n])+/[a-z]*")
JS_TOKEN = re.compile(JS_ATOM + r"|[A-Za-z_$][\w$]*|=>|===?|!==?|\?\.|\?\?|[^\s]")
JS_SPACE = rf"(?:\s|{JS_COMMENT})*"
JS_IMPORT = re.compile(JS_ATOM + rf"""|(?<![\w$])(?:import|from|require)\b{JS_SPACE}(?:\({JS_SPACE})?"""
                       + r"""(?P<quote>['"])(?P<relative>\.{1,2}/[^'"\r\n]+)(?P=quote)""")
JS_PROCESS = re.compile(r"\b(?:" + "|".join(sorted(JS_EXEC)) + r")\b")
HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]"
HAN_NAME = re.compile(HAN + "{1,4}")
HAN_TAG = re.compile(HAN + "{2,6}")
LOCK_FD_ENV = "BBX_ATLAS_LOCK_FD"


def empty_graph(source_mode: str = "doc_only") -> Dict[str, Any]:
    return {
        "layers": [], "nodes": [], "edges": [], "pruned_count": 0,
        "registered_count": 0, "unmapped_count": 0, "source_mode": source_mode,
    }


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
    if not fragment or any(ch.isspace() for ch in fragment):
        return False
    return posixpath.splitext(fragment)[1].lower() in CODE_SUFFIXES or (
        "/" in fragment and any(ch.isalpha() for ch in fragment)
    )


def _fragments(text):
    # The row parser strips backticks at the two cell boundaries.
    first, *rest = text.split("`")
    if not rest and BOUNDARY_PATH.fullmatch(text) and _path_like(text):
        return {text}, set()
    if rest and BOUNDARY_PATH.fullmatch(first):
        leading_code = len(rest) % 2 and first.isascii() and rest[0].startswith(" ")
        if _path_like(first) or leading_code:
            text = "`" + text
    if text.count("`") % 2:
        text += "`"
    text = FORWARDED.sub("", text)
    claims = {part.strip() for part in TICKS.findall(text)}
    prose = ABSOLUTE_PATH.sub(" ", TICKS.sub(" ", text))
    mentions = {part for part in re.findall(r"[\w./-]+", prose, re.ASCII)
                if part.strip("./-") and _path_like(part)}
    return claims, mentions


def _scope_hint_paths(text):
    fragments = []

    def collect(match):
        fragments.append(match[0][1:-1])
        return " "

    unquoted = HINT_QUOTE.sub(collect, text)
    fragments.extend(part.strip("\"'“”‘’") for part in HINT_SEPARATOR.split(unquoted))
    paths = {fragment.strip() for fragment in fragments}
    return {path for path in paths if path and not ABSOLUTE_PATH.match(path)}


def _words(path):
    return {word for word in WORDS.split(path.casefold()) if word} - GENERIC_WORDS


def _row_node(row, label, root):
    node_id = quote(label, safe="._-/", errors="surrogatepass")
    only = _safe_text(row.get("only_does"), ATLAS_DISPLAY_TEXT_LIMIT, root)
    tag = _safe_text(row.get("status"), 8, root)
    if not tag:
        phrase = TAG_SEPARATOR.split(only, maxsplit=1)[0].strip()
        if 2 <= len(phrase) <= 6 and "`" not in phrase and not _path_like(phrase):
            tag = phrase
    never = _safe_text(row.get("never_does"), ATLAS_DISPLAY_TEXT_LIMIT, root)
    return _node(node_id, label, tag, only, never)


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
                args = node.args
                keywords = {"name"} if name == "import_module" else {"args", "executable"}
            pending = args + [kw.value for kw in node.keywords if kw.arg in keywords]
            while pending:
                expr = pending.pop()
                if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                    yield from script_refs(expr.value)
                elif isinstance(expr, (ast.List, ast.Tuple, ast.BinOp, ast.BoolOp, ast.JoinedStr, ast.Starred)):
                    pending.extend(ast.iter_child_nodes(expr))
                elif isinstance(expr, ast.IfExp):
                    pending.extend((expr.body, expr.orelse))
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
        self.bindings = defaultdict(list)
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

    def _key(self, at, name):
        scope = self.scope[at]
        while scope >= 0 and (scope, name) not in self.bindings:
            scope = self.scope[scope]
        return scope, name

    def _after_type(self, start, delimiter):
        t = self.tokens
        if t[start:start+1] == [":"]:
            for i in self._top(start+1, len(t)):
                if t[i] in (delimiter, ";", ",", "}", "=>"):
                    return i
            return len(t)
        return start

    def _index_bindings(self):
        t = self.tokens
        bodies, initializers = {}, set()
        for i, token in enumerate(t):
            if token in ("const", "let", "var"):
                j = i + 1
                while j < len(t):
                    equals = self._after_type(j+1, "=")
                    if t[equals:equals+1] != ["="]:
                        break
                    initializers.add(equals)
                    start = equals + 1
                    end = self._end(start)
                    helper = t[start:start+3] == ["(", ")", "=>"]
                    if helper:
                        start += 3
                    spans = [(start, end)]
                    if helper and t[start:start+1] == ["{"]:
                        spans = bodies.setdefault(start, [])
                    scope = self.scope[i]
                    if token == "var":
                        while scope >= 0 and scope not in bodies:
                            scope = self.scope[scope]
                    self.bindings[scope, t[j]].append((equals, helper, spans))
                    if t[end:end+1] != [","]:
                        break
                    j = end + 1
            elif token == "=" and i not in initializers and i and t[i-2:i-1] != ["."]:
                key = self._key(i, t[i-1])
                if key in self.bindings:
                    # A write in a nested function is not an assignment at its declaration site.
                    self.bindings[self.scope[i], t[i-1]].append((i, False, [(i+1, self._end(i+1))]))
            elif token == "function" and i+2 < len(t):
                args = i+1 if t[i+1] == "(" else i+2
                close = self.close.get(args)
                if close is None:
                    continue
                body = self._after_type(close+1, "{")
                if t[body:body+1] == ["{"]:
                    spans = bodies.setdefault(body, [])
                    if args == i+2:
                        self.bindings[self.scope[i], t[i+1]].append((-1, True, spans if close == args+1 else []))
                    for j in self._top(args+1, close):
                        if t[j-1] in ("(", ","):
                            self.bindings[body, t[j]].append((-1, False, []))
            elif token == "=>" and t[i+1:i+2] == ["{"]:
                bodies.setdefault(i+1, [])
            elif token == "return" and i+1 not in self.newlines:
                scope = self.scope[i]
                while scope >= 0 and scope not in bodies:
                    scope = self.scope[scope]
                if scope in bodies:
                    bodies[scope].append((i+1, self._end(i+1)))

    def _arguments(self, start, end):
        for j in self._top(start, end):
            if self.tokens[j] == ",":
                yield start, j
                start = j + 1
        yield start, end

    def _scripts(self, start, end, unique):
        t = self.tokens
        pending, visited = list(self._arguments(start, end)), set()
        while pending:
            i, end = pending.pop()
            # Only the value arms of a conditional can supply an executable or argv.
            question = None
            nesting = 0
            for j in self._top(i, end):
                if t[j] == "?":
                    if question is None:
                        question = j
                    nesting += 1
                elif t[j] == ":" and nesting:
                    nesting -= 1
                    if not nesting:
                        pending.extend(((question+1, j), (j+1, end)))
                        break
            if question is not None:
                continue
            while i < end:
                token = t[i]
                if token[0] in "'\"`":
                    name = posixpath.basename(token[1:-1])
                    if name.endswith((".py", ".sh")) and name in unique:
                        yield unique[name], 1
                elif token in ("(", "[") and i in self.close:
                    pending.extend(self._arguments(i+1, self.close[i]))
                elif token.isidentifier() or token.startswith("$"):
                    call = t[i+1:i+2] == ["("] and i+1 in self.close
                    if call and token in JS_PATH_CALLS:
                        pending.extend(self._arguments(i+2, self.close[i+1]))
                    elif t[i+1:i+2] == ["["] and i+1 in self.close:
                        i = self.close[i+1]  # A computed property is not the entire bound array.
                    elif t[i-1:i] not in (["."], ["?."]) and t[i+1:i+2] not in (["."], ["?."]):
                        key = self._key(i, token)
                        for offset, helper, spans in reversed(self.bindings.get(key, ())):
                            if offset <= i:
                                binding = (*key, offset)
                                if binding not in visited and helper == call and (not call or t[i+2] == ")"):
                                    visited.add(binding)
                                    pending.extend(spans)
                                break
                    if call:
                        i += 1
                i = self.close.get(i, i) + 1

    def executions(self, unique):
        t = self.tokens
        for i, token in enumerate(t):
            if token in JS_EXEC and t[i+1:i+2] == ["("] and i+1 in self.close:
                start, end = i+2, self.close[i+1]
                # Only the executable and argv can name scripts. Options and callbacks cannot.
                commas = (j for j in self._top(start, end) if t[j] == ",")
                next(commas, None)
                yield from self._scripts(start, next(commas, end), unique)


def _js_refs(source, path, files, unique):
    # The lexer consumes comments, strings and regex literals before looking for imports.
    for match in JS_IMPORT.finditer(source):
        if match["relative"]:
            yield _relative_js(path, match["relative"], files), 2
    if JS_PROCESS.search(source):
        yield from _JavaScript(source).executions(unique)


def _python_stdin(arguments):
    args = iter(arguments)
    for arg in args:
        if arg == "-":
            return True
        if arg == "--":
            return next(args, "-") == "-"
        if not arg.startswith("-") or arg.startswith(("-m", "-c")):
            return False
        if arg in ("-W", "-X", "--check-hash-based-pycs"):
            next(args, None)
    return True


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
        start = 0
        heredocs = []
        for i, word in enumerate(words):
            if re.fullmatch(r"[();&|]+", word):
                command = ""
            elif word == "<<" and i+1 < len(words):
                delimiter = words[i+1]
                if delimiter == "-" and i+2 < len(words):
                    delimiter += words[i+2]
                marker = re.fullmatch(r"(-?)(.+)", delimiter)
                if marker:
                    python = command in {"python", "python3"} and _python_stdin(words[start+1:i])
                    heredocs.append((marker, python))
            elif not command:
                if re.match(r"[A-Za-z_]\w*=", word):
                    continue
                if word in {"if", "then", "elif", "else", "do", "while", "!", "exec", "env", "command"}:
                    continue
                command, start = posixpath.basename(word), i
                yield from script_refs(word)
            elif command not in {"echo", "printf", ":", "test", "[", "[["}:
                yield from script_refs(word)
        for marker, python in heredocs:
            body = []
            for line in lines:
                if marker[1]:
                    line = line.lstrip("\t")
                if line.rstrip("\r\n") == marker[2]:
                    break
                body.append(line)
            if python:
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
            refs = _js_refs(source, path, files, unique)
        else:
            continue
        for target, weight in refs:
            if target and target != path:
                pair = path, target
                edges[pair] = max(edges.get(pair, 0), weight)
    return edges, executables


def _neighbors(edges):
    incoming, outgoing = defaultdict(set), defaultdict(set)
    for source, target in edges:
        outgoing[source].add(target)
        incoming[target].add(source)
    return incoming, outgoing


def _is_bag(members, executables, incoming, outgoing):
    if len(members) <= 2 or any(posixpath.basename(p) in PACKAGE_MARKERS for p in members):
        return False
    if len(members & executables) >= 3:
        return True
    seen, todo = set(), [next(iter(members))]
    while todo:
        path = todo.pop()
        if path not in seen:
            seen.add(path)
            todo.extend(((incoming[path] | outgoing[path]) & members) - seen)
    return seen != members


def _bag_units(members, edges, incoming, outgoing):
    parent = {path: path for path in members}

    def root(path):
        while path != parent[path]:
            parent[path] = parent[parent[path]]
            path = parent[path]
        return path

    entries = {p for p in members if incoming[p] - members}
    anchored = entries.copy()
    for path in sorted(members):
        for peer in sorted(incoming[path] & outgoing[path] & members):
            a, b = root(path), root(peer)
            if a == b or (a in anchored and b in anchored and not {path, peer} <= entries):
                continue
            parent[b] = a
            if b in anchored:
                anchored.add(a)

    # Recount callers after each round. A group that owns an external entry
    # is never moved through one of its helpers into another entry's group.
    while True:
        votes = defaultdict(Counter)
        for path in members:
            target = root(path)
            if target not in anchored:
                for caller in incoming[path] & members:
                    source = root(caller)
                    if source != target:
                        votes[target][source] += edges[caller, path]
        if not votes:
            break
        for target, callers in sorted(votes.items()):
            source = max(sorted(callers), key=callers.get)
            if root(target) == target and root(source) != target:
                parent[target] = root(source)

    groups = defaultdict(set)
    for path in members:
        groups[root(path)].add(path)
    units = {}
    for group in groups.values():
        representative = max(sorted(group & entries or group), key=lambda p: (
            len(incoming[p] - group), len(outgoing[p] & group), -len(p),
        ))
        units[representative] = group
    return units


def _ownership(units):
    return {path: uid for uid, members in units.items() for path in members}


def _unit_edges(edges, owners):
    weights = Counter()
    for (source, target), weight in edges.items():
        a, b = owners[source], owners[target]
        if a != b:
            weights[a, b] += weight
    return weights


def _contract_wrappers(units, edges):
    for _ in range(5):
        incoming, outgoing = _neighbors(_unit_edges(edges, _ownership(units)))
        proposals = []
        for uid, members in sorted(units.items()):
            if len(members) != 1:
                continue
            if len(incoming[uid]) == 1 and outgoing[uid]:
                caller = next(iter(incoming[uid]))
                uid_root = uid.split("/", 1)[0] if "/" in uid else ""
                caller_root = caller.split("/", 1)[0] if "/" in caller else ""
                if uid.endswith("/") or not uid_root or not caller_root or uid_root == caller_root:
                    proposals.append((0, uid, caller))
            elif not incoming[uid] and len(outgoing[uid]) == 1:
                target, = outgoing[uid]
                directory = posixpath.dirname(next(iter(members)))
                if len(units[target]) > 1 or any(posixpath.dirname(p) == directory for p in units[target]):
                    proposals.append((1, uid, target))
        if not proposals:
            break
        for _, uid, target in sorted(proposals):
            if uid in units and len(units[uid]) == 1 and target in units:
                units[target].update(units.pop(uid))


def _code_units(files, edges, executables):
    by_dir = defaultdict(set)
    for path in files:
        by_dir[posixpath.dirname(path)].add(path)
    incoming, outgoing = _neighbors(edges)
    bags = {d for d, members in by_dir.items() if _is_bag(members, executables, incoming, outgoing)}
    for directory in sorted(by_dir, key=lambda d: (-d.count("/"), d)):
        parent = posixpath.dirname(directory)
        if not parent or parent not in by_dir or parent in bags:
            continue
        members = by_dir[directory]
        callers = set().union(*(incoming[p] for p in members)) - members
        if callers and all(p.startswith(parent + "/") for p in callers):
            by_dir[parent].update(by_dir.pop(directory))

    units = {}
    for directory, members in by_dir.items():
        if directory in bags:
            units.update(_bag_units(members, edges, incoming, outgoing))
        elif directory:
            units[directory + "/"] = members
        else:
            # A cohesive checkout root has no relative directory UID. Use its entry file.
            uid = max(sorted(members), key=lambda p: (
                p in PACKAGE_MARKERS, len(incoming[p] - members), len(outgoing[p] & members),
            ))
            units[uid] = members
    _contract_wrappers(units, edges)
    return units


def _limit_units(units, claimed):
    # Promote small siblings to their nearest common directory; the root has no display UID.
    def smallest(uid):
        return len(units[uid]), -uid.rstrip("/").count("/"), uid

    while len(units) > MAX_NODES:
        free = units.keys() - claimed
        uid = min(free or units, key=smallest)
        peers = (free if len(free) > 1 else units.keys()) - {uid}
        directory = posixpath.dirname(uid.rstrip("/"))
        while directory and not any(p.startswith(directory + "/") for p in peers):
            directory = posixpath.dirname(directory)
        parent = directory + "/" if directory else ""
        candidates = [p for p in peers if p.startswith(parent)]
        peer = parent if parent in candidates else min(candidates, key=smallest)
        merged = units.pop(uid) | units.pop(peer)
        destination = parent if parent and parent not in claimed and peer not in claimed else peer
        units[destination] = merged


def _tracked_locations(tracked):
    by_name = defaultdict(list)
    directories = set()
    for path in tracked:
        by_name[posixpath.basename(path)].append(path)
        directory = posixpath.dirname(path)
        while directory and directory not in directories:
            directories.add(directory)
            directory = posixpath.dirname(directory)
    return by_name, directories


def _attached_nodes(units, rows, matches, display_paths):
    nodes, members = {}, {}
    registered = {uid: mid for mid, uid in matches.items()}
    for uid, paths in units.items():
        if uid in registered:
            node, _ = rows[registered[uid]]
        else:
            label = uid.rstrip("/") if uid.endswith("/") else posixpath.splitext(uid)[0]
            node_id = "unmapped:" + quote(uid, safe="/", errors="surrogatepass")
            node = _node(node_id, label, "未登记", unmapped=True)
        node["path"] = display_paths.get(node["id"], uid)
        nodes[node["id"]] = node
        members[node["id"]] = paths
    return nodes, members


def _row_claims(rows, tracked, by_name, directories):
    dir_claimants = defaultdict(set)
    files, basenames = defaultdict(set), defaultdict(set)
    dead = set()
    for mid, (_, records) in rows.items():
        claims, mentions, exact = set(), set(), set()
        for row in records:
            # Parse the original cells before display redaction can unbalance code spans.
            only, hint = row.get("only_does"), row.get("scope_hint")
            row_claims, row_mentions = _fragments(only if isinstance(only, str) else "")
            claims.update(row_claims)
            mentions.update(row_mentions)
            if isinstance(hint, str):
                exact.update(_scope_hint_paths(hint))
            module_id = row["module_id"].strip()
            path = module_id.removeprefix("./").rstrip("/")
            if path in tracked or path in directories:
                exact.add(module_id)

        path_refs, alive = False, False
        descriptive = claims | mentions
        for raw in descriptive | exact:
            if ABSOLUTE_PATH.match(raw):
                continue
            fragment = raw.removeprefix("./").rstrip("/")
            path_refs |= raw in exact or _path_like(raw) or fragment in directories
            claimed = raw in claims or raw in exact
            if fragment in directories:
                alive = True
                if claimed:
                    dir_claimants[fragment].add(mid)
            elif fragment in tracked:
                alive = True
                if claimed:
                    files[mid].add(fragment)
            elif raw in descriptive:
                same_name = by_name.get(fragment, ())
                alive |= bool(same_name)
                if raw in claims and len(same_name) == 1:
                    basenames[mid].add(same_name[0])
        if path_refs and not alive:
            dead.add(mid)

    exclusive_dirs = {directory: next(iter(claimants)) for directory, claimants in dir_claimants.items()
                      if len(claimants) == 1}
    return exclusive_dirs, files, basenames, dead


def _deepest_directory(directory, directories):
    while directory and directory not in directories:
        directory = posixpath.dirname(directory)
    return directory or None


def _split_mixed_units(units, exclusive_dirs):
    unit_dirs = {}
    if not exclusive_dirs:
        return dict.fromkeys(units)
    for uid, paths in sorted(units.items()):
        groups = defaultdict(set)
        for path in paths:
            groups[_deepest_directory(posixpath.dirname(path), exclusive_dirs)].add(path)
        if len(groups) == 1:
            unit_dirs[uid] = next(iter(groups))
            continue

        del units[uid]
        for directory in sorted(groups, key=lambda path: path or ""):
            members = groups[directory]
            if directory:
                key = directory + "/"
            elif not _deepest_directory(posixpath.dirname(uid), exclusive_dirs):
                key = uid
            else:
                key = min(members)
            if key in units:
                key = min(members)
            units[key] = members
            unit_dirs[key] = directory
    return unit_dirs


def _split_exact_files(units, unit_dirs, exclusive_dirs, files):
    owners = _ownership(units)
    declarations = defaultdict(list)
    for mid, paths in files.items():
        for path in paths & owners.keys():
            declarations[owners[path]].append((mid, path))

    for uid, claims in declarations.items():
        if len(units[uid]) == 1:
            continue
        directory = unit_dirs[uid]
        claimants = {mid for mid, _ in claims}
        if directory:
            claimants.add(exclusive_dirs[directory])
        if len(claimants) == 1:
            continue

        paths = {path for _, path in claims}
        remaining = units.pop(uid) - paths
        del unit_dirs[uid]
        if remaining:
            key = min(remaining) if uid in paths else uid
            units[key] = remaining
            unit_dirs[key] = directory
        for path in paths:
            units[path] = {path}
            unit_dirs[path] = None


def _match_rows(units, rows, exclusive_dirs, unit_dirs, explicit, fallback):
    if not rows:
        return {}, set()
    primary = {uid: _words(posixpath.basename(uid.rstrip("/"))) for uid in units}
    terms = {uid: set().union(*(_words(p) for p in members)) for uid, members in units.items()}
    candidates = []
    for mid, (node, _) in rows.items():
        words = _words(node["label"])
        for uid in units:
            directory = unit_dirs[uid]
            rank, depth, exact_dir = 0, 0, False
            if uid in explicit[mid]:
                rank = 2
            elif directory:
                if exclusive_dirs[directory] != mid:
                    continue
                rank, depth, exact_dir = 1, directory.count("/") + 1, uid == directory + "/"

            overlap = words & primary[uid]
            score = 40 * len(overlap) + 12 * len(words & (terms[uid] - primary[uid]))
            if overlap and primary[uid] <= words:
                score += 30
            if not rank:
                # A basename lookup is weaker than a repository-relative declaration.
                score += 100 * fallback[mid][uid]
            if rank or score:
                priority = (rank, depth, exact_dir, score, uid.endswith("/"), len(units[uid]), node["label"])
                candidates.append((priority, uid, mid))

    matches, claimed = {}, set()
    for _, uid, mid in sorted(candidates, reverse=True):
        if mid not in matches and uid not in claimed:
            matches[mid] = uid
            claimed.add(uid)
    return matches, claimed


def _consolidate_unmapped(units, claimed, tracked):
    """Fold free route groups and subpackages without reusing claimed keys."""
    free = units.keys() - claimed
    if not free:
        return
    packages = set()
    for path in tracked:
        directory, filename = posixpath.split(path)
        if directory and filename in SUBPACKAGE_MANIFESTS:
            packages.add(directory)

    def containing_package(paths):
        directory = posixpath.commonpath([posixpath.dirname(path) for path in paths])
        return _deepest_directory(directory, packages)

    for uid in sorted(free):
        parts = posixpath.dirname(uid).split("/")
        group = next((i for i, part in enumerate(parts) if ROUTE_SEGMENT.fullmatch(part)), 0)
        if not group:
            continue
        target = "/".join(parts[:group]) + "/"
        if target in claimed or not all(path.startswith(target) for path in units[uid]):
            continue
        package = containing_package(units[uid]) if packages else None
        if package and not target.startswith(package + "/"):
            continue
        units.setdefault(target, set()).update(units.pop(uid))

    if not packages:
        return
    for uid in sorted(units.keys() - claimed):
        package = containing_package(units[uid])
        if package:
            target = package + "/"
            if target != uid and target not in claimed:
                units.setdefault(target, set()).update(units.pop(uid))


def _attach_rows(units, rows, tracked, by_name, directories):
    exclusive_dirs, files, basenames, dead = _row_claims(rows, tracked, by_name, directories)
    unit_dirs = _split_mixed_units(units, exclusive_dirs)
    if files:
        _split_exact_files(units, unit_dirs, exclusive_dirs, files)
    owners = _ownership(units)
    explicit = {mid: {owners[p] for p in files[mid] if p in owners} for mid in rows}
    fallback = {mid: Counter(owners[p] for p in basenames[mid] if p in owners) for mid in rows}
    matches, claimed = _match_rows(units, rows, exclusive_dirs, unit_dirs, explicit, fallback)
    for mid, uid in matches.items():
        legacy = {other for other in fallback[mid] if exclusive_dirs.get(unit_dirs[other], mid) == mid}
        for other in sorted((explicit[mid] | legacy) - claimed):
            units[uid].update(units.pop(other))
            claimed.add(other)

    display_paths = {}
    for other in sorted(units.keys() - claimed):
        directory = unit_dirs[other]
        mid = exclusive_dirs.get(directory)
        if mid not in matches:
            continue
        uid = matches[mid]
        units[uid].update(units.pop(other))
        claimed.add(other)
        prefix = directory + "/"
        display = display_paths.get(mid, uid)
        if display.endswith("/") and display != prefix and display.startswith(prefix):
            display_paths[mid] = prefix
    return matches, claimed, display_paths, len(dead - matches.keys())


def _read_json(path):
    try:
        with _open_regular(path) as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _v9_live_goals(common, root):
    runs_dir = Path(common) / "bbx" / "runs"
    goals = []
    try:
        logs = sorted(runs_dir.glob("*.jsonl"))
    except OSError:
        return goals
    for path in logs:
        try:
            with _open_regular(path) as stream:
                raw = stream.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        complete = raw[: raw.rfind("\n") + 1]
        goal = ""
        active = True
        slices = {}
        for line in complete.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "run_created":
                goal = _safe_text(event.get("goal"), 60, root)
            elif kind in ("batch_landed", "run_abandoned"):
                active = False
            elif kind == "slice_created":
                sid = event.get("slice_id")
                if isinstance(sid, str) and sid:
                    slices[sid] = (event.get("wt_real"), event.get("spec"))
            elif kind == "spec_updated":
                sid = event.get("slice_id")
                if isinstance(sid, str) and sid in slices:
                    slices[sid] = (slices[sid][0], event.get("spec"))
            elif kind == "slice_recast":
                sid = event.get("slice_id")
                if isinstance(sid, str) and sid in slices and "wt_real" in event:
                    slices[sid] = (event.get("wt_real"), slices[sid][1])
        if not active or not goal:
            continue
        for wt, spec in slices.values():
            if not isinstance(wt, str) or not Path(wt).is_absolute() or not Path(wt).is_dir():
                continue
            allowed = spec.get("scope", {}).get("allowed") if isinstance(spec, dict) and isinstance(spec.get("scope"), dict) else None
            if not isinstance(allowed, list) or any(not isinstance(pattern, str) for pattern in allowed):
                continue
            if allowed and set(allowed) != {"**"}:
                goals.append((allowed, goal))
    return goals


def _live_metadata(root):
    recent = _git(root, "log", "-n", "15", "--name-only", "--format=", "--relative", "-z") or b""
    hot = {os.fsdecode(entry) for entry in recent.split(b"\0") if entry}
    goals = []
    try:
        common = bbx_schema._repo_common_git(str(root))
        if common:
            goals.extend(_v9_live_goals(common, root))
        receipts = sorted((Path(common) / "gate-receipts" / "worktrees").glob("*.json")) if common else []
    except (OSError, ValueError):
        return hot, goals
    for path in receipts:
        receipt = _read_json(path)
        wt = receipt.get("wt_real")
        goal = _safe_text(receipt.get("goal"), 60, root)
        if not goal or not isinstance(wt, str) or not Path(wt).is_absolute() or not Path(wt).is_dir():
            continue
        allowed = _read_json(Path(wt) / ".task-tmp" / "scope.json").get("allowed")
        if not isinstance(allowed, list) or any(not isinstance(pattern, str) for pattern in allowed):
            continue
        if allowed and set(allowed) != {"**"}:
            goals.append((allowed, goal))
    return hot, goals


def _add_metadata(nodes, members, hot, goals):
    matches = git_fence.match_scope_pattern
    for mid, paths in members.items():
        node = nodes[mid]
        node["hot"] = not hot.isdisjoint(paths)
        display = node["path"]
        if paths:
            scope_paths = paths
        else:
            scope_paths = (display.rstrip("/"),)
        for allowed, goal in goals:
            if any(matches(path, pattern) for path in scope_paths for pattern in allowed) or (
                not paths and display.endswith("/") and any(matches(pattern, display) for pattern in allowed)
            ):
                node["active_goal"] = goal
                break


def _components(nodes, outgoing):
    """Tarjan components, numbered in reverse topological order."""
    number, low, component = {}, {}, {}
    active = []
    count = 0

    def enter(node):
        number[node] = low[node] = len(number)
        active.append(node)
        return node, iter(outgoing[node])

    for start in sorted(nodes):
        if start in number:
            continue
        stack = [enter(start)]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is not None:
                if child not in number:
                    stack.append(enter(child))
                elif child not in component:
                    low[node] = min(low[node], number[child])
                continue
            stack.pop()
            if stack:
                parent = stack[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == number[node]:
                while True:
                    peer = active.pop()
                    component[peer] = count
                    if peer == node:
                        break
                count += 1
    return component


def _reduce_edges(nodes, weights):
    _, outgoing = _neighbors(weights)
    component = _components(nodes, outgoing)
    representatives = defaultdict(dict)
    kept = {}
    for edge in sorted(weights):
        a, b = (component[n] for n in edge)
        if a == b:
            kept[edge] = weights[edge]
        else:
            representatives[a].setdefault(b, edge)
    # A nearer successor precedes every successor it can reach in this order.
    reachable = defaultdict(set)
    for a in sorted(representatives):
        for b, edge in sorted(representatives[a].items(), reverse=True):
            if b not in reachable[a]:
                kept[edge] = weights[edge]
                reachable[a].add(b)
                reachable[a].update(reachable[b])
    return kept


def _eades_order(nodes, edges):
    incoming, outgoing = _neighbors(edges)
    in_weight = Counter()
    out_weight = Counter()
    for (source, target), weight in edges.items():
        in_weight[target] += weight
        out_weight[source] += weight
    remaining = set(nodes)
    left, right = [], []
    while remaining:
        sinks = sorted(n for n in remaining if not out_weight[n])
        if sinks:
            batch = sinks
            right.extend(batch)
        else:
            batch = sorted(n for n in remaining if not in_weight[n])
            if not batch:
                batch = [max(sorted(remaining), key=lambda n: out_weight[n] - in_weight[n])]
            left.extend(batch)
        remaining.difference_update(batch)
        for node in batch:
            for target in outgoing[node] & remaining:
                in_weight[target] -= edges[node, target]
            for source in incoming[node] & remaining:
                out_weight[source] -= edges[source, node]
    return left + right[::-1]


def _layout(nodes, edges):
    if not nodes:
        return []
    order = _eades_order(nodes, edges)
    rank = {n: i for i, n in enumerate(order)}
    incoming, dag = _neighbors((u, v) for u, v in edges if rank[u] < rank[v])
    depths = dict.fromkeys(nodes, 0)
    for source in order:
        for target in dag[source]:
            depths[target] = max(depths[target], depths[source] + 1)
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


ROLE_WORDS = {
    "交互": "界面 面板 交互 展示 输入 ui panel view frontend",
    "编排": "编排 调度 派工 路由 协调 orchestrator dispatch dispatcher router scheduler",
    "数据": "数据 存储 持久化 模型 记录 data database store storage schema model",
    "安全": "安全 守卫 权限 围栏 审批 校验 guard guards security policy auth",
    "工具": "工具 辅助 通用 命令 tool tools util utils helper cli",
}


def _layer_labels(ordered, nodes):
    if len(ordered) < 2:
        return ["模块"] if ordered else []
    labels = ["入口"]
    for members in ordered[1:-1]:
        text = " ".join(nodes[n]["label"] + " " + nodes[n]["only_does"] for n in members).casefold()
        words = set(re.findall(r"[a-z]+", text))
        scores = {role: sum((w in words if w.isascii() else w in text) for w in terms.split())
                  for role, terms in ROLE_WORDS.items()}
        role = max(scores, key=scores.get)
        labels.append(role if scores[role] and role not in labels else "")
    missing = labels.count("")
    index = 0
    for i, label in enumerate(labels):
        if not label:
            index += 1
            labels[i] = "核心" if missing == 1 else f"核心{index}"
    return [*labels, "底座"]


def _scan_code(root, *, include_metadata=True):
    tracked = _tracked_files(root)
    if tracked is None:
        return None
    files = {p: posixpath.splitext(p)[1].lower() for p in tracked if _is_code(p)}
    file_edges, executables = _references(root, files)
    units = _code_units(files, file_edges, executables)
    metadata = _live_metadata(root) if units and include_metadata else (set(), [])
    return tracked, units, file_edges, metadata


def _registered_rows(root, parsed_rows, tracked, directories):
    rows, records_by_raw_id = {}, {}
    suffixes = Counter()
    for row in parsed_rows:
        raw_id = row.get("module_id")
        if not isinstance(raw_id, str) or not (raw_id := raw_id.strip()):
            continue
        if raw_id in records_by_raw_id:
            records_by_raw_id[raw_id].append(row)
            continue

        path = raw_id.removeprefix("./").rstrip("/")
        if (path in tracked or path in directories) and not ABSOLUTE_PATH.match(raw_id):
            label = raw_id.removeprefix(str(root) + os.sep)[:64]
        else:
            label = _safe_text(raw_id, 64, root)
        if not label:
            continue

        node = _row_node(row, label, root)
        base = mid = node["id"]
        while mid in rows:
            suffixes[base] += 1
            mid = f"{base}~{suffixes[base] + 1}"
        node["id"] = mid
        records = records_by_raw_id[raw_id] = [row]
        rows[mid] = node, records
    return rows


def _atlas_topology(root, parsed_rows, scan, *, limit=False):
    """Return the topology, stale registration count, and totals before limiting."""
    tracked = scan[0] if scan is not None else ()
    by_name, directories = _tracked_locations(tracked)
    rows = _registered_rows(root, parsed_rows, tracked, directories)
    if scan is None:
        entries = list(rows.values())[:MAX_NODES] if limit else rows.values()
        counts = {"registered_count": len(rows), "unmapped_count": 0}
        return {node["id"]: node for node, _ in entries}, {}, {}, {}, 0, counts
    _, scanned_units, file_edges, _ = scan
    units = {uid: paths.copy() for uid, paths in scanned_units.items()}
    matches, claimed, display_paths, pruned = _attach_rows(units, rows, tracked, by_name, directories)
    _consolidate_unmapped(units, claimed, tracked)
    counts = {"registered_count": len(matches), "unmapped_count": len(units) - len(matches)}
    if limit:
        _limit_units(units, claimed)
    nodes, members = _attached_nodes(units, rows, matches, display_paths)
    return nodes, members, _unit_edges(file_edges, _ownership(members)), file_edges, pruned, counts


def _build_graph(root, parsed_rows, scan):
    nodes, members, raw_edges, _, pruned, counts = _atlas_topology(root, parsed_rows, scan, limit=True)
    edges = {}
    if scan is not None:
        edges = _reduce_edges(nodes, raw_edges)
        _add_metadata(nodes, members, *scan[3])
    ordered = _layout(nodes, edges)
    labels = _layer_labels(ordered, nodes)
    graph = {
        "layers": [{"id": f"L{index}", "label": label, "why": "", "ai_named": False}
                   for index, label in enumerate(labels)],
        "nodes": [nodes[n] for layer in ordered for n in layer],
        "edges": [{"from": source, "to": target} for source, target in sorted(edges)],
        "pruned_count": pruned,
        "source_mode": "doc_only" if scan is None else "hybrid" if parsed_rows else "code_only",
        **counts,
    }
    return graph, {mid: len(paths) for mid, paths in members.items()}


def _cache_path(root, *, read_only=False):
    try:
        if read_only:
            location = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip() or policy.BBX_CONFIG_ROOT
            config = Path(location).expanduser().resolve()
        else:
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


def _valid_tag(value):
    return isinstance(value, str) and HAN_TAG.fullmatch(value) is not None


def _read_cache(path, root):
    cache = _read_json(path)
    names, tags = cache.get("names"), cache.get("tags")
    names = {
        sig: entry for sig, value in names.items() if (entry := _valid_name(value, root))
    } if isinstance(names, dict) else {}
    tags = {key: tag for key, tag in tags.items() if _valid_tag(tag)} if isinstance(tags, dict) else {}
    fail_until = cache.get("fail_until")
    return {"names": names, "tags": tags, "fail_until": fail_until if isinstance(fail_until, (int, float)) else 0}


def _layer_signatures(graph):
    members = defaultdict(list)
    for node in graph["nodes"]:
        members[node["layer"]].append(node["id"])
    return {layer["id"]: ",".join(sorted(members[layer["id"]])) for layer in graph["layers"]}


def _resolve_names(graph, names, signatures):
    entries = {}
    used = set()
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
    return entries


class _CachedLabels:
    def __init__(self, graph, cache):
        self.signatures = _layer_signatures(graph)
        self.layers = _resolve_names(graph, cache["names"], self.signatures)
        self.reused = {self.signatures[lid]: entry for lid, entry in self.layers.items()
                       if self.signatures[lid] not in cache["names"]}
        self.tag_keys = {}
        self.tags = {}
        for node in graph["nodes"]:
            role = node["only_does"] or node["path"]
            digest = hashlib.sha1(role.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
            key = self.tag_keys[node["id"]] = node["id"] + ":" + digest
            if key in cache["tags"]:
                self.tags[node["id"]] = cache["tags"][key]

    @property
    def missing(self):
        return len(self.layers) < len(self.signatures) or len(self.tags) < len(self.tag_keys)

    def apply(self, graph):
        for layer in graph["layers"]:
            if entry := self.layers.get(layer["id"]):
                layer.update(label=entry["name"], why=entry["why"], ai_named=True)
        for node in graph["nodes"]:
            if node["id"] in self.tags:
                node["tag"] = self.tags[node["id"]]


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
    cache = _read_cache(path, root)
    labels = _CachedLabels(graph, cache)
    allow_spawn = "CODEX_BLACKBOX_CONFIG_DIR" not in os.environ or bool(os.environ.get("BBX_ATLAS_BRIDGE"))
    should_spawn = (labels.missing and allow_spawn and cache["fail_until"] <= time.time()
                    and not policy.is_workspace_paused_fast(str(root)))
    if labels.reused or should_spawn:
        try:
            with _name_lock(path.with_suffix(".lock")) as fd:
                if fd is not None:
                    cache = _read_cache(path, root)
                    labels = _CachedLabels(graph, cache)
                    if labels.reused:
                        cache["names"].update(labels.reused)
                        bbx_schema._atomic_write_json(str(path), cache)
                    if should_spawn and labels.missing and cache["fail_until"] <= time.time():
                        # Carry the lock through exec so concurrent status calls share one worker.
                        subprocess.Popen(
                            ["python3", "-B", str(Path(__file__).resolve()), "label", "--workspace", str(root)],
                            env={**os.environ, LOCK_FD_ENV: str(fd)}, pass_fds=(fd,), start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
        except (OSError, ValueError):
            pass
    labels.apply(graph)


def _panel_graph(root, rows, scan):
    graph, _ = _build_graph(root, rows, scan)
    if graph["source_mode"] != "doc_only":
        _apply_names(graph, root)
    return graph


def build_atlas_graph(workspace: str, parsed_rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Return the atlas graph contract for the panel.

    Contract (all paths repository-relative, never absolute):
      layers: [{id: "L0".."L5", label, why, ai_named}]  top = entry, bottom = leaves
        2~6 layers when there are edges. A nonempty graph without edges uses one layer.
      nodes:  [{id, label, tag, layer, only_does, never_does, path, hot, active_goal, unmapped}]
      edges:  [{from, to}]  caller -> callee
      pruned_count: int, source_mode: "hybrid" | "code_only" | "doc_only"
      registered_count, unmapped_count: int totals before the panel node limit
    """
    if not workspace:
        return empty_graph()
    root = Path(workspace).expanduser().resolve()
    return _panel_graph(root, parsed_rows, _scan_code(root))


def _semantic_words(text):
    # Drop complete path-like spans, including unquoted filenames in prose.
    return " ".join(word for word in re.findall(r"[\w./\\~-]+", TICKS.sub(" ", text))
                    if not any(c in word for c in "/\\.~"))


def _topology(graph, counts, aliases):
    nodes = []
    for node in graph["nodes"]:
        label = posixpath.basename(node["label"].replace("\\", "/").rstrip("/"))
        stem, suffix = posixpath.splitext(label)
        name = _semantic_words(stem if suffix.lower() in CODE_SUFFIXES else label)
        item = {"id": aliases[node["id"]], "layer": node["layer"], "name": name or "模块"}
        if node["unmapped"]:
            item["files"] = counts[node["id"]]
        else:
            item["role"] = _semantic_words(node["only_does"])[:40]
        nodes.append(item)
    return {
        "layers": [layer["id"] for layer in graph["layers"]],
        "nodes": nodes,
        "edges": [{"from": aliases[e["from"]], "to": aliases[e["to"]]} for e in graph["edges"]],
    }


def _bridge_labels(path, topology):
    request = (
        "根据节点职责和调用拓扑，给每层起不同的中文名，给每个节点写中文短签。"
        "层名一至四个汉字，why 最多二十字，短签二至六个汉字。仅返回 JSON。"
        '格式为 {"layers":{"L0":{"name":"入口","why":"接收请求"}},"tags":{"n0":"调度"}}。\n'
        + json.dumps(topology, ensure_ascii=False, separators=(",", ":"))
    )
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        work = Path(temporary) / "work"
        work.mkdir()
        override = os.environ.get("BBX_ATLAS_BRIDGE")
        if override:
            prompt = Path(temporary) / "request"
            prompt.write_text(request, encoding="utf-8")
            output = subprocess.check_output(
                ["sh", override, "run-reviewer", "--effort", "low", str(work), str(prompt)],
                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=NAME_TIMEOUT,
                encoding="utf-8", errors="replace",
            )
        else:
            runtime_dir = str(Path(__file__).resolve().parents[1] / "runtime")
            if runtime_dir not in sys.path:
                sys.path.insert(0, runtime_dir)
            import bbx_adapters
            turn = bbx_adapters.run_review(
                backend="codex", repo_dir=str(work), prompt_text=request,
                role="reviewer", effort="low", readonly=True,
            )
            if not turn.ok or not turn.raw_text:
                return {}
            output = turn.raw_text
    payload = json.loads(output[output.index("{"):output.rindex("}") + 1])
    return payload if isinstance(payload, dict) else {}


def _label(root, rows, force=False, inherited=None):
    path = _cache_path(root)
    if path is None:
        return
    with _name_lock(path.with_suffix(".lock"), inherited) as fd:
        if fd is None or policy.is_workspace_paused_fast(str(root)):
            return
        graph, counts = _build_graph(root, rows, _scan_code(root))
        if graph["source_mode"] == "doc_only" or not graph["nodes"]:
            return
        cache = _read_cache(path, root)
        labels = _CachedLabels(graph, cache)
        cache["names"].update(labels.reused)
        if not force and (not labels.missing or cache["fail_until"] > time.time()):
            if labels.reused:
                bbx_schema._atomic_write_json(str(path), cache)
            return
        aliases = {node["id"]: f"n{i}" for i, node in enumerate(graph["nodes"])}
        try:
            reply = _bridge_labels(path, _topology(graph, counts, aliases))
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            reply = {}
        layers = reply.get("layers")
        changes = {}
        if isinstance(layers, dict):
            for lid in labels.signatures:
                if (force or lid not in labels.layers) and (entry := _valid_name(layers.get(lid), root)):
                    changes[lid] = entry
        # Keep valid cached and local labels when a partial reply would displace them.
        while changes:
            used = {labels.layers.get(layer["id"], {}).get("name", layer["label"])
                    for layer in graph["layers"] if layer["id"] not in changes}
            collisions = []
            for lid, entry in changes.items():
                if entry["name"] in used:
                    collisions.append(lid)
                used.add(entry["name"])
            if not collisions:
                break
            for lid in collisions:
                del changes[lid]
        for lid, entry in changes.items():
            cache["names"][labels.signatures[lid]] = entry

        tags = reply.get("tags")
        received = bool(changes)
        if isinstance(tags, dict):
            for mid, alias in aliases.items():
                if (force or mid not in labels.tags) and _valid_tag(tags.get(alias)):
                    cache["tags"][labels.tag_keys[mid]] = tags[alias]
                    received = True
        incomplete = _CachedLabels(graph, cache).missing
        cache["fail_until"] = time.time() + NAME_BACKOFF if incomplete or not received else 0
        bbx_schema._atomic_write_json(str(path), cache)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("graph").add_argument("--workspace", required=True)
    label = commands.add_parser("label", aliases=["name-layers"])
    label.add_argument("--workspace", required=True)
    label.add_argument("--force", action="store_true")
    args = parser.parse_args()
    root = Path(args.workspace).expanduser().resolve()
    if args.command == "graph":
        # Read architecture rows while the Git scan discovers code units.
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            scan = pool.submit(_scan_code, root)
            rows = parse_architecture_rows(str(root))
        graph = _panel_graph(root, rows, scan.result())
        print(json.dumps(graph, ensure_ascii=True))
    else:
        rows = parse_architecture_rows(str(root))
        inherited = os.environ.pop(LOCK_FD_ENV, "")
        _label(root, rows, args.force, int(inherited) if inherited.isdecimal() else None)


if __name__ == "__main__":
    main()
