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
EXCLUDED_DIRS = frozenset("test tests __tests__ fixtures archive archived node_modules".split())
GENERIC_WORDS = frozenset("agent bbx control global isolation js module plugin py sh squad".split())
MAX_FILE_BYTES = 256 * 1024
MAX_FILES = 3000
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
QUOTED = re.compile(r"""(['"`])([^'"`\r\n]+)\1""")
JS_IMPORT = re.compile(r"""\b(?:from\s*|import\s*(?:\(\s*)?|require\s*\(\s*)(['"])(\.{1,2}/[^'"\r\n]+)\1""")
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
        and not name.startswith("test_")
        and not stem.endswith((".test", ".spec"))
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
    return _safe_text(TAG_PREFIX.sub("", first_phrase.lstrip()), 8, root)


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


def _python_refs(tree, path, files, modules):
    def python_file(directory, name):
        stem = posixpath.join(directory, name.replace(".", "/")).rstrip("/")
        return next(
            (candidate for candidate in (stem + ".py", posixpath.join(stem, "__init__.py"))
             if candidate in files),
            None,
        )

    def resolve(name, level):
        directory = posixpath.dirname(path)
        if level:
            for _ in range(1, level):
                if not directory:
                    return None
                directory = posixpath.dirname(directory)
            return python_file(directory, name)
        candidates = modules.get(name, ())
        if len(candidates) <= 1:
            return candidates[0] if candidates else None
        while directory:
            if candidate := python_file(directory, name):
                return candidate
            directory = posixpath.dirname(directory)
        return python_file(directory, name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield resolve(alias.name, 0)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            yield resolve(base, node.level)
            for alias in node.names:
                yield resolve(".".join(filter(None, (base, alias.name))), node.level)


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


def _references(root, files):
    basenames = defaultdict(list)
    modules = defaultdict(list)
    for path, suffix in files.items():
        basenames[posixpath.basename(path)].append(path)
        if suffix == ".py":
            for name in _python_names(path):
                modules[name].append(path)
    refs = {}
    for path in sorted(files)[:MAX_FILES]:
        try:
            with _open_regular(root / path) as stream:
                raw = stream.read(MAX_FILE_BYTES)
        except OSError:
            continue
        if b"\0" in raw:
            continue
        source = raw.decode("utf-8", errors="replace")
        suffix = files[path]
        targets = set()
        if suffix == ".py":
            try:
                targets.update(_python_refs(ast.parse(source), path, files, modules))
            except (SyntaxError, RecursionError):
                pass
        elif suffix in JS_SUFFIXES:
            targets.update(_relative_js(path, match[2], files) for match in JS_IMPORT.finditer(source))

        # Bare shell arguments and quoted basenames are both common cross-language references.
        names = {match[0] for match in FILE_NAME.finditer(source)}
        for match in QUOTED.finditer(source):
            literal = match[2]
            candidate = posixpath.normpath(posixpath.join(posixpath.dirname(path), literal))
            if literal in files:
                targets.add(literal)
            elif candidate in files:
                targets.add(candidate)
            elif (name := posixpath.basename(literal)) in basenames:
                names.add(name)
        for name in names:
            candidates = basenames.get(name, ())
            sibling = posixpath.join(posixpath.dirname(path), name)
            if sibling in files:
                targets.add(sibling)
            elif len(candidates) == 1:
                targets.add(candidates[0])
        targets.discard(None)
        targets.discard(path)
        if targets:
            refs[path] = targets
    return refs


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
    refs = _references(root, files)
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
    override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    try:
        config = Path(override or policy.BBX_CONFIG_ROOT).expanduser().resolve()
        directory = config / "atlas_names"
        if config.is_relative_to(root) or directory.resolve() != directory:
            return None
        return Path(bbx_schema.get_config_dir()) / "atlas_names" / (telemetry_store.hash_repo(str(root)) + ".json")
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
