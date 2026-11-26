#!/usr/bin/env python3
"""Read-only blackbox atlas graph built from live Git files and optional ARCHITECTURE.md rows."""

import argparse
import ast
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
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

PLUGIN_DIR = Path(__file__).resolve().parents[1]
RUNTIME_DIR = str(PLUGIN_DIR / "runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

import bbx_ledger
import bbx_schema
import telemetry_store
from atlas_rows import ARCHITECTURE, parse_architecture_rows
from guards import git_fence, policy
from guards.defaults import ATLAS_DISPLAY_TEXT_LIMIT, ATLAS_MAX_NODES as MAX_NODES


CODE_SUFFIXES = frozenset(".py .sh .js .mjs .cjs .ts .tsx .jsx .go .rs .java .rb .applescript".split())
MANIFEST_SUFFIXES = frozenset((".md", ".json", ".toml", ".yaml", ".yml"))
JS_SUFFIXES = tuple(".js .mjs .cjs .ts .tsx .jsx".split())
EXCLUDED_DIRS = frozenset("test tests __tests__ fixtures archive archived node_modules dist build .git".split())
GENERIC_WORDS = frozenset("bbx plugin src lib pkg app main index".split()) | {ext[1:] for ext in CODE_SUFFIXES}
PACKAGE_MARKERS = {"__init__.py", "index.js", "index.mjs", "index.ts", "main.mjs", "app.js"}
MAX_DEPTH = 5
NAME_TIMEOUT = 180
NAME_BACKOFF = 1800
WORDS = re.compile(r"[/_.-]+")
TICKS = re.compile(r"`([^`\n]+)`")
TAG_SEPARATOR = re.compile(r"[，,、；;：:（(]")
FORWARDED = re.compile(r"向\s*`[^`\n]+`\s*转发")
ABSOLUTE_PATH = re.compile(
    r"""(?<![A-Za-z0-9_./\\])(?:~?/|[A-Za-z]:[/\\]|\\\\)[^\s`"'<>|,;()\[\]{}，。；：、（）《》“”]*"""
)
FILE_NAME = re.compile(
    r"(?<![\w.-])[\w.-]+\.(?:" + "|".join(sorted(suffix[1:] for suffix in CODE_SUFFIXES)) + r")(?![\w.-])"
)
PYTHON_CALLS = {"run", "Popen", "check_output", "check_call", "call", "spec_from_file_location", "import_module"}
SHEBANG_SUFFIXES = dict.fromkeys(("sh", "bash", "zsh", "dash", "ksh"), ".sh")
SHEBANG_SUFFIXES.update(python=".py", python3=".py", node=".js")
SHELL_RUNNERS = SHEBANG_SUFFIXES.keys() | {".", "source", "osascript"}
SHELL_PREFIXES = {"!", "if", "then", "elif", "else", "do", "while", "until", "time"}
SHELL_WRAPPERS = {"command", "exec", "env", "nohup", "timeout", "xargs"}
SHELL_WRAPPER_OPTIONS = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "exec": {"-a"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "xargs": {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--max-args", "--max-procs"},
}
SHELL_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)")
SHELL_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
SHELL_BOUNDARY = re.compile(r"[();&|]+")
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
    files = {}
    for entry in filter(None, raw.split(b"\0")):
        relative = os.fsdecode(entry)
        path = root / relative
        try:
            if path.parent not in directories:
                directories[path.parent] = path.parent.resolve() == path.parent
            if directories[path.parent]:
                mode = path.lstat().st_mode
                if stat.S_ISREG(mode):
                    files[relative] = mode
        except (OSError, RuntimeError):
            continue
    return files


def _code_suffix(path, mode):
    name = posixpath.basename(path).lower()
    stem, suffix = posixpath.splitext(name)
    if name.startswith(("test_", "selftest")) or stem.endswith((".test", ".spec", "_test")):
        return None
    if any(part in EXCLUDED_DIRS or part.endswith("_archived") or part.startswith("archived_")
           for part in path.lower().split("/")[:-1]):
        return None
    if suffix in CODE_SUFFIXES or (not suffix and mode & 0o111):
        return suffix
    return None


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
    suffix = posixpath.splitext(fragment)[1].lower()
    return suffix in CODE_SUFFIXES or suffix in MANIFEST_SUFFIXES or (
        "/" in fragment and any(ch.isalpha() for ch in fragment)
    )


def _fragments(text):
    text = FORWARDED.sub("", text)
    claims = {part.strip() for part in TICKS.findall(text)}
    prose = ABSOLUTE_PATH.sub(" ", TICKS.sub(" ", text))
    mentions = {part for part in re.findall(r"[\w./-]+", prose, re.ASCII)
                if part.strip("./-") and _path_like(part)}
    return claims, mentions


def _words(path):
    return {word for word in WORDS.split(path.casefold()) if word} - GENERIC_WORDS


def _row_node(row, root):
    label = _safe_text(row.get("module_id"), 64, root)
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


def _python_tree(source):
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _python_refs(tree, path, modules, files, script_refs):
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
            elif name == "import_module":
                args = node.args[:1]
                keywords = {"name"}
            else:
                args = node.args
                keywords = {"args", "executable"}
            pending = args + [kw.value for kw in node.keywords if kw.arg in keywords]
            if name == "import_module":
                for arg in pending:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        yield resolve(arg.value, 0), 2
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


def _shebang_suffix(header):
    if not header.startswith(b"#!"):
        return None
    try:
        words = shlex.split(os.fsdecode(header[2:]))
    except ValueError:
        return None
    command = next((posixpath.basename(word) for word in words), "")
    if command == "env":
        command = next((posixpath.basename(word) for word in words[1:]
                        if not word.startswith("-") and not SHELL_ASSIGNMENT.fullmatch(word)), "")
    return SHEBANG_SUFFIXES.get(command)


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


def _shell_invocation(words):
    args = deque(words)
    while args:
        word = args.popleft()
        if word in SHELL_PREFIXES or SHELL_ASSIGNMENT.fullmatch(word):
            continue
        program = posixpath.basename(word)
        if program not in SHELL_WRAPPERS or "/" in word and not word.startswith("/"):
            return word, list(args)

        while args and args[0].startswith("-"):
            option = args.popleft()
            if program == "command" and option in {"-v", "-V"}:
                return "", []
            if option in SHELL_WRAPPER_OPTIONS.get(program, ()) and args:
                args.popleft()
            if option == "--":
                break
        if program == "timeout" and args:
            args.popleft()
    return "", []


def _shell_commands(words):
    command, redirects = [], []
    words = iter(words)
    for word in words:
        if SHELL_BOUNDARY.fullmatch(word):
            yield command, redirects
            command, redirects = [], []
        elif word.startswith(("<", ">")):
            operand = next(words, "")
            if word == "<<" and operand == "-":
                operand += next(words, "")
            if word == "<<" and operand:
                redirects.append(operand)
        else:
            command.append(word)
    yield command, redirects


def _shell_refs(source, python_refs, script_refs, resolve_script):
    lines = iter(source.splitlines(keepends=True))
    variables = {}

    def expand(word):
        return SHELL_VARIABLE.sub(lambda ref: variables.get(ref[1] or ref[2], ref[0]), word)

    for line in lines:
        while line.endswith("\\\n"):
            line = line[:-2] + next(lines, "")
        lexer = shlex.shlex(line, posix=True, punctuation_chars="();&|<>")
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            continue
        heredocs = []
        for words, delimiters in _shell_commands(words):
            command, arguments = _shell_invocation(words)
            if not command:
                for word in words:
                    if assignment := SHELL_ASSIGNMENT.fullmatch(word):
                        variables[assignment[1]] = expand(assignment[2])
            command = expand(command)
            target = resolve_script(command)
            if target:
                yield target, 1
            interpreter = posixpath.basename(command)
            if target or interpreter in SHELL_RUNNERS:
                for arg in arguments:
                    yield from script_refs(expand(arg))
            python = interpreter in {"python", "python3"} and _python_stdin(arguments)
            heredocs.extend((delimiter, python) for delimiter in delimiters)
        for delimiter, python in heredocs:
            body = []
            strip_tabs = delimiter.startswith("-")
            if strip_tabs:
                delimiter = delimiter[1:]
            for line in lines:
                if strip_tabs:
                    line = line.lstrip("\t")
                if line.rstrip("\r\n") == delimiter:
                    break
                body.append(line)
            if python:
                yield from python_refs("".join(body))


def _references(root, tracked, *, collect_interfaces=False):
    files, extensionless = {}, {}
    for path, mode in sorted(tracked.items()):
        suffix = _code_suffix(path, mode)
        if suffix == "":
            try:
                with _open_regular(root / path) as stream:
                    header = stream.readline(4096)
                    suffix = _shebang_suffix(header)
                    if suffix:
                        extensionless[path] = header + stream.read()
            except OSError:
                continue
        if suffix:
            files[path] = suffix

    names = defaultdict(list)
    imports = defaultdict(list)
    for path, suffix in files.items():
        names[posixpath.basename(path)].append(path)
        if suffix == ".py" and path not in extensionless:
            for name in _python_names(path):
                imports[name].append(path)
    unique = {name: paths[0] for name, paths in names.items() if len(paths) == 1}
    modules = {name: paths[0] for name, paths in imports.items() if len(paths) == 1}

    def resolve_script(literal):
        path = literal.removeprefix("./")
        return path if path in files else unique.get(posixpath.basename(path))

    def script_refs(literal):
        if target := resolve_script(literal):
            yield target, 1
        else:
            for match in FILE_NAME.finditer(literal):
                if match[0] in unique:
                    yield unique[match[0]], 1

    if collect_interfaces:
        from atlas_interfaces import _js_interfaces, _python_interfaces_from_tree

    edges, executables, interfaces = {}, set(), {}
    for path, suffix in files.items():
        if path in extensionless:
            raw = extensionless[path]
        else:
            try:
                with _open_regular(root / path) as stream:
                    raw = stream.read() if suffix in (".py", ".sh", *JS_SUFFIXES) else stream.read(2)
            except OSError:
                continue
        if tracked[path] & 0o111 or raw.startswith(b"#!") or suffix == ".sh":
            executables.add(path)
        if b"\0" in raw:
            continue

        symbols = ()
        if suffix == ".py":
            tree = _python_tree(raw)
            if tree is None:
                continue
            refs = _python_refs(tree, path, modules, files, script_refs)
            if collect_interfaces:
                symbols = _python_interfaces_from_tree(tree)
        elif suffix == ".sh":
            def python_refs(text):
                tree = _python_tree(text)
                return () if tree is None else _python_refs(tree, path, modules, files, script_refs)

            refs = _shell_refs(raw.decode("utf-8", errors="replace"), python_refs, script_refs, resolve_script)
        elif suffix in JS_SUFFIXES:
            source = raw.decode("utf-8", errors="replace")
            refs = _js_refs(source, path, files, unique)
            if collect_interfaces:
                symbols = _js_interfaces(source)
        else:
            continue
        for target, weight in refs:
            if target and target != path:
                pair = path, target
                edges[pair] = max(edges.get(pair, 0), weight)
        if collect_interfaces:
            interfaces[path] = [{"name": name, "kind": kind, "signature": signature, "path": path, "line": line}
                                for name, kind, signature, line in symbols]
    return files, edges, executables, interfaces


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


def _row_claims(rows, tracked, owners):
    by_name = defaultdict(list)
    directories = set()
    for path in tracked:
        by_name[posixpath.basename(path)].append(path)
        directory = posixpath.dirname(path)
        while directory and directory not in directories:
            directories.add(directory)
            directory = posixpath.dirname(directory)

    file_claims, directory_claims = defaultdict(set), defaultdict(set)
    dead, declarative = set(), {}
    for mid, (node, row) in rows.items():
        path_refs, alive = False, False
        code_claims, manifests = set(), set()
        # Parse the original cell before display redaction can unbalance code spans.
        only = row.get("only_does")
        claims, mentions = _fragments(only if isinstance(only, str) else "")
        for raw in claims | mentions:
            if ABSOLUTE_PATH.match(raw):
                continue
            fragment = raw.removeprefix("./").rstrip("/")
            path_refs |= _path_like(raw) or fragment in directories
            if fragment in directories:
                alive = True
                if raw in claims:
                    for uid in {owner for p, owner in owners.items() if p.startswith(fragment + "/")}:
                        directory_claims[mid].add(uid)
                continue
            same_name = by_name.get(fragment, ())
            alive |= fragment in tracked or bool(same_name)
            path = fragment
            if path not in tracked and len(same_name) == 1:
                path, = same_name
            if raw in claims:
                if path in owners:
                    code_claims.add(path)
                elif path in tracked and posixpath.splitext(path)[1].lower() in MANIFEST_SUFFIXES:
                    manifests.add(path)
        if path_refs and not alive:
            dead.add(mid)
        for path in code_claims:
            file_claims[path].add(mid)
        if manifests and not (code_claims or directory_claims[mid]):
            declarative[mid] = {"id": mid, "label": node["label"], "paths": sorted(manifests),
                                "only_does": node["only_does"]}
    return file_claims, directory_claims, dead, declarative


def _match_units(units, rows, file_scores, directory_claims, declarative):
    primary = {uid: _words(posixpath.basename(uid.rstrip("/"))) for uid in units}
    terms = {uid: set().union(*(_words(p) for p in members)) for uid, members in units.items()}
    candidates = []
    for mid, (node, _) in rows.items():
        if mid in declarative:
            continue
        words = _words(node["label"])
        for uid in units:
            overlap = words & primary[uid]
            directory = uid in directory_claims[mid]
            score = file_scores[mid][uid] + 40 * len(overlap) + 12 * len(words & (terms[uid] - primary[uid]))
            if overlap and primary[uid] <= words:
                score += 30
            if directory or score:
                candidates.append((directory, score + 5 * uid.endswith("/"), len(units[uid]), node["label"], uid, mid))

    matches, registered = {}, {}
    for directory, _, _, _, uid, mid in sorted(candidates, reverse=True):
        if uid in registered or uid not in units:
            continue
        if mid not in matches:
            matches[mid] = uid
            registered[uid] = mid
        elif directory:
            # A directory claim can cover multiple clusters of independent scripts.
            units[matches[mid]].update(units.pop(uid))
    return matches, registered


def _attach_rows(units, rows, tracked, *, limit=False):
    owners = _ownership(units)
    file_claims, directory_claims, dead, declarative = _row_claims(rows, tracked, owners)
    detached, file_scores = defaultdict(set), defaultdict(Counter)
    for path, claimants in file_claims.items():
        uid = owners[path]
        if len(claimants) == 1:
            mid, = claimants
            detached[mid].add(path)
            units[uid].remove(path)
        for mid in claimants:
            file_scores[mid][uid] += 100
    units = {uid: paths for uid, paths in units.items() if paths}
    matches, registered = _match_units(units, rows, file_scores, directory_claims, declarative)
    for mid, uid in matches.items():
        units[uid].update(detached.pop(mid, ()))

    # A file UID must still point to a member of its unit after detachment.
    for uid, paths in list(units.items()):
        if uid not in paths and not uid.endswith("/"):
            representative = min(paths)
            units[representative] = units.pop(uid)
            if uid in registered:
                registered[representative] = registered.pop(uid)
    for mid, paths in sorted(detached.items()):
        origins = {owners[path] for path in paths}
        available = {uid for uid in origins - units.keys() if uid.endswith("/") or uid in paths}
        uid = min(available or paths)
        units[uid] = paths
        registered[uid] = mid
    if limit:
        _limit_units(units, set(registered))

    nodes, members = {}, {}
    for uid, paths in units.items():
        if uid in registered:
            node, _ = rows[registered[uid]]
        else:
            label = uid.rstrip("/") if uid.endswith("/") else posixpath.splitext(uid)[0]
            node_id = "unmapped:" + quote(uid, safe="/", errors="surrogatepass")
            node = _node(node_id, label, "未登记", unmapped=True)
        node["path"] = uid
        nodes[node["id"]] = node
        members[node["id"]] = paths
    pruned = len(dead - set(registered.values()))
    return nodes, members, pruned, [declarative[mid] for mid in sorted(declarative)]


def _read_json(path):
    try:
        with _open_regular(path) as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _v9_live_goals(root):
    goals = []
    try:
        run_ids = bbx_ledger.list_run_ids(root)
    except (bbx_ledger.LedgerError, OSError):
        return goals
    for run_id in run_ids:
        try:
            run = bbx_ledger.load_run_state(root, run_id, readonly=True)
        except (bbx_ledger.LedgerError, OSError):
            continue
        if run["landed"] or run["abandoned"]:
            continue
        goal = _safe_text(run["goal"], 60, root)
        if not goal:
            continue
        for slice_state in run["slices"].values():
            wt, spec = slice_state["wt_real"], slice_state["spec"]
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
            goals.extend(_v9_live_goals(root))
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
        for allowed, goal in goals:
            if any(matches(display.rstrip("/"), pattern)
                   or (display.endswith("/") and matches(pattern, display))
                   or any(matches(p, pattern) for p in paths)
                   for pattern in allowed):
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


@dataclass
class _CodeScan:
    tracked: dict
    units: dict
    edges: dict
    metadata: tuple
    interfaces: dict


def _scan_code(root, *, include_metadata=True, collect_interfaces=False):
    tracked = _tracked_files(root)
    if tracked is None:
        return None
    files, file_edges, executables, interfaces = _references(root, tracked, collect_interfaces=collect_interfaces)
    units = _code_units(files, file_edges, executables)
    metadata = _live_metadata(root) if units and include_metadata else (set(), [])
    return _CodeScan(tracked, units, file_edges, metadata, interfaces)


def _atlas_topology(root, parsed_rows, scan, *, limit=False):
    """Return nodes, memberships, direct edges, and documentation diagnostics."""
    rows = {}
    for row in parsed_rows:
        node = _row_node(row, root)
        if node["id"]:
            rows.setdefault(node["id"], (node, row))
    if scan is None:
        entries = list(rows.values())[:MAX_NODES] if limit else rows.values()
        return {node["id"]: node for node, _ in entries}, {}, {}, 0, []
    units = {uid: paths.copy() for uid, paths in scan.units.items()}
    nodes, members, pruned, declarative = _attach_rows(units, rows, scan.tracked, limit=limit)
    return nodes, members, _unit_edges(scan.edges, _ownership(members)), pruned, declarative


def _build_graph(root, parsed_rows, scan):
    nodes, members, raw_edges, pruned, _ = _atlas_topology(root, parsed_rows, scan, limit=True)
    edges = {}
    if scan is not None:
        edges = _reduce_edges(nodes, raw_edges)
        _add_metadata(nodes, members, *scan.metadata)
    ordered = _layout(nodes, edges)
    labels = _layer_labels(ordered, nodes)
    graph = {
        "layers": [{"id": f"L{index}", "label": label, "why": "", "ai_named": False}
                   for index, label in enumerate(labels)],
        "nodes": [nodes[n] for layer in ordered for n in layer],
        "edges": [{"from": source, "to": target} for source, target in sorted(edges)],
        "pruned_count": pruned,
        "source_mode": "doc_only" if scan is None else "hybrid" if parsed_rows else "code_only",
    }
    return graph, {mid: len(paths) for mid, paths in members.items()}


def _cache_path(root, *, read_only=False):
    try:
        if read_only:
            config = Path(policy.workspace_config_dir())
        else:
            config = Path(bbx_schema.get_config_dir()).resolve()
        directory = config / "atlas_names"
        if config.is_relative_to(root) or directory.resolve() != directory:
            return None
        return directory / (telemetry_store.hash_repo(str(root)) + ".json")
    except (OSError, RuntimeError, ValueError):
        return None


def _regular_mtime(path):
    if path is not None:
        try:
            metadata = path.lstat()
            if stat.S_ISREG(metadata.st_mode):
                return metadata.st_mtime_ns
        except OSError:
            pass
    return None


def atlas_fingerprint(workspace: str) -> str:
    """Fingerprint Atlas inputs visible without reading the graph or scanning source."""
    if not workspace:
        return ""
    root = Path(workspace).expanduser().resolve()
    head = _git(root, "rev-parse", "--verify", "HEAD") or b""
    index_name = _git(root, "rev-parse", "--git-path", "index")
    index = root / os.fsdecode(index_name.removesuffix(b"\n")) if index_name else None
    paths = (root / ARCHITECTURE, index, _cache_path(root, read_only=True))
    mtimes = [_regular_mtime(path) for path in paths]
    return hashlib.sha256(head + json.dumps(mtimes).encode("ascii")).hexdigest()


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


def _apply_names(graph, root, *, read_only=False):
    if not graph["layers"] or (path := _cache_path(root, read_only=read_only)) is None:
        return
    cache = _read_cache(path, root)
    labels = _CachedLabels(graph, cache)
    if read_only:
        labels.apply(graph)
        return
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


def _panel_graph(root, rows, scan, *, read_only=False):
    graph, _ = _build_graph(root, rows, scan)
    if graph["source_mode"] != "doc_only":
        _apply_names(graph, root, read_only=read_only)
    return graph


def build_atlas_graph(workspace: str, parsed_rows: List[Dict[str, str]], *, read_only=False) -> Dict[str, Any]:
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
    return _panel_graph(root, parsed_rows, _scan_code(root), read_only=read_only)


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
