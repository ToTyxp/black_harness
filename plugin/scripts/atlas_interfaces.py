#!/usr/bin/env python3
"""Public topological interface projection and migration diagnostics for BBX Atlas."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
import re
from typing import Any, Dict, List, Sequence


ARCHITECTURE = Path("ARCHITECTURE.md")
LEGACY_ATLAS = Path("openspec/atlas.md")
ATLAS_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
ATLAS_SEPARATOR = re.compile(r":?-+:?")
ATLAS_HEADERS = {"module", "模块", "模块 id"}


def parse_architecture_rows(workspace: str) -> List[Dict[str, str]]:
    """Parse module rows in the same format as the panel status table."""
    if not workspace:
        return []
    root = Path(workspace).expanduser().resolve()
    atlas_path = root / ARCHITECTURE
    if not atlas_path.exists():
        atlas_path = root / LEGACY_ATLAS

    modules = []
    fence = ""
    last_module_line = None
    try:
        if atlas_path.resolve() != atlas_path or not atlas_path.is_file():
            return []
        with atlas_path.open(encoding="utf-8", errors="replace") as atlas:
            for line_number, raw_line in enumerate(atlas, start=1):
                line = raw_line.strip()
                marker = ATLAS_FENCE.fullmatch(line)
                if fence:
                    if marker and marker[1].startswith(fence) and not marker[2]:
                        fence = ""
                    continue
                if raw_line.startswith(("    ", "\t")):
                    continue
                if marker:
                    fence = marker[1]
                    continue
                if not line.startswith("|"):
                    continue

                cells = [cell.strip() for cell in line[1:].removesuffix("|").split("|")]
                if len(cells) not in (4, 5):
                    continue
                if all(ATLAS_SEPARATOR.fullmatch(cell) for cell in cells):
                    # The separator identifies the preceding row as a header.
                    if last_module_line == line_number - 1:
                        modules.pop()
                    continue
                columns = [cell.strip("`_*").strip() for cell in cells]
                module_id = columns[0]
                label = module_id.casefold()
                if not module_id or label in ATLAS_HEADERS or module_id.startswith("示例"):
                    continue
                if "module id" in label or "黑盒模块" in label:
                    continue
                only_does, never_does, flow = columns[-3:]
                modules.append({
                    "module_id": module_id[:64],
                    "status": columns[1][:32] if len(columns) == 5 else "",
                    "only_does": only_does[:160],
                    "never_does": never_does[:160],
                    "flow": flow[:160],
                })
                last_module_line = line_number
    except (OSError, RuntimeError):
        return []
    return modules


def _signature_text(node):
    from bbx_atlas import ABSOLUTE_PATH

    for part in ast.walk(node):
        if isinstance(part, ast.Constant):
            if isinstance(part.value, str):
                part.value = ABSOLUTE_PATH.sub("", part.value)
            elif isinstance(part.value, bytes):
                part.value = ABSOLUTE_PATH.sub("", part.value.decode("latin-1")).encode("latin-1")
    return ast.unparse(node)


def _python_signature(node):
    parameters = [_signature_text(p) for p in getattr(node, "type_params", ())]
    name = node.name + ("[" + ", ".join(parameters) + "]" if parameters else "")
    if isinstance(node, ast.ClassDef):
        bases = [_signature_text(base) for base in [*node.bases, *node.keywords]]
        return "class", "class " + name + ("(" + ", ".join(bases) + ")" if bases else "")

    kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    signature = f"{kind} {name}({_signature_text(node.args)})"
    if node.returns:
        signature += " -> " + _signature_text(node.returns)
    return kind, signature


def _keywords(node):
    return {keyword.arg: keyword.value for keyword in node.keywords} if isinstance(node, ast.Call) else {}


def _cli_signature(name, spec):
    fields = _keywords(spec)
    words = ["bbx.py", name]
    if getattr(fields.get("repo"), "value", True) is not False:
        words.append("<repo>")
    for positional in getattr(fields.get("positionals"), "elts", ()):
        if isinstance(positional, ast.Tuple) and len(positional.elts) == 2:
            label, required = (getattr(part, "value", None) for part in positional.elts)
            if isinstance(label, str) and label.isidentifier():
                operand = f"<{label}>"
                words.append(operand if required else f"[{operand}]")

    groups = defaultdict(list)
    for option in getattr(fields.get("options"), "elts", ()):
        if not isinstance(option, ast.Call) or not option.args:
            continue
        flag = getattr(option.args[0], "value", None)
        if not isinstance(flag, str) or not re.fullmatch(r"--[a-zA-Z0-9][\w-]*", flag):
            continue
        attributes = _keywords(option)
        takes_value = getattr(attributes.get("takes_value"), "value", True)
        text = f"{flag} <{flag[2:]}>" if takes_value else flag
        group = getattr(attributes.get("mutex_group"), "value", None)
        if isinstance(group, str) and group:
            groups[group].append(text)
        else:
            words.append(text if getattr(attributes.get("required"), "value", False) else f"[{text}]")
    words.extend("(" + " | ".join(options) + ")" for options in groups.values())
    return " ".join(words)


def _python_interfaces(source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
            try:
                kind, signature = _python_signature(node)
            except RecursionError:
                continue
            yield node.name, kind, signature, node.lineno
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Dict):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "BBX_SUBCOMMANDS" for target in targets):
                for key, spec in zip(node.value.keys, node.value.values):
                    name = getattr(key, "value", None)
                    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][\w-]*", name):
                        yield name, "cli", _cli_signature(name, spec), key.lineno


def _js_interfaces(source):
    from bbx_atlas import JS_ATOM, JS_SPACE

    declarations = re.compile(
        JS_ATOM + rf"|(?<![\w$.])(?P<export>export\b{JS_SPACE}"
        rf"(?:(?P<modifier>default|declare)\b{JS_SPACE})?(?:(?P<qualifier>abstract|async)\b{JS_SPACE})?"
        rf"(?P<kind>function|class|const)\b{JS_SPACE}(?:(?P<star>\*){JS_SPACE})?"
        r"(?P<name>[A-Za-z_$][\w$]*))"
    )
    offset, line = 0, 1
    for match in declarations.finditer(source):
        if match["export"]:
            line += source.count("\n", offset, match.start())
            offset = match.start()
            kind, name = match["kind"], match["name"]
            if kind == "class" and name == "extends":
                continue
            prefix = ["export", match["modifier"], match["qualifier"], kind + (match["star"] or ""), name]
            yield name, kind, " ".join(filter(None, prefix)), line


def _public_interfaces(root, paths):
    from bbx_atlas import JS_SUFFIXES, _open_regular

    interfaces = []
    for path in sorted(paths):
        suffix = Path(path).suffix.lower()
        if suffix not in (".py", *JS_SUFFIXES):
            continue
        file = root / path
        try:
            if file.parent.resolve() != file.parent:
                continue
            with _open_regular(file) as stream:
                source = stream.read()
        except (OSError, RuntimeError):
            continue
        if b"\0" in source:
            continue
        if suffix == ".py":
            symbols = _python_interfaces(source)
        else:
            symbols = _js_interfaces(source.decode("utf-8", errors="replace"))
        interfaces.extend({"name": name, "kind": kind, "signature": signature, "path": path, "line": line}
                          for name, kind, signature, line in symbols)
    return interfaces


def _reuse_reminders(modules, members, outgoing, scopes):
    from guards.git_fence import match_scope_pattern

    patterns = {pattern.strip().strip("`").strip() for pattern in scopes}
    patterns = {"**" if pattern in (".", "./") else pattern.removeprefix("./").rstrip("/") for pattern in patterns}
    prefixes = [pattern + "/**" for pattern in sorted(patterns - {""})]
    touched = {mid for mid, paths in members.items()
               if any(match_scope_pattern(path, prefix) for prefix in prefixes for path in paths)}
    nearby = touched.union(*(outgoing[mid] for mid in touched))
    return [{"module_id": module["id"], "label": module["label"], "interfaces": module["interfaces"]}
            for module in modules if module["id"] in nearby and module["interfaces"]]


def _code_span(text):
    text = " ".join(text.splitlines())
    ticks = "`" * (1 + max(map(len, re.findall(r"`+", text)), default=0))
    if text.startswith(("`", " ")) or text.endswith(("`", " ")):
        text = f" {text} "
    return f"{ticks}{text}{ticks}"


def _interface_line(interface):
    location = f"{interface['path']}:{interface['line']}"
    return f"  - {_code_span(interface['signature'])} · {_code_span(location)}"


def _render_markdown(layers, modules, outgoing, reminders, diagnostics):
    lines = ["# 黑盒拓扑与公开接口"]
    labels = {module["id"]: module["label"] for module in modules}
    by_layer = defaultdict(list)
    for module in modules:
        by_layer[module["layer"]].append(module)
    for layer in layers:
        lines.extend(("", f"## {layer['id']} {layer['label']}", ""))
        for module in by_layer[layer["id"]]:
            lines.append(f"- {_code_span(module['label'])} · 直接上游 {module['fan_in']} 个"
                         f" · 公开接口 {len(module['interfaces'])} 项")
            if outgoing[module["id"]]:
                targets = ", ".join(_code_span(labels[mid]) for mid in sorted(outgoing[module["id"]]))
                lines.append(f"  - 依赖 {targets}")
            lines.extend(_interface_line(interface) for interface in module["interfaces"][:2])
    if reminders:
        lines.extend(("", "## 复用提醒", ""))
        for reminder in reminders:
            lines.append(f"- {_code_span(reminder['label'])}")
            lines.extend(_interface_line(interface) for interface in reminder["interfaces"])
    if diagnostics is not None:
        lines.extend(("", "## 架构文档诊断", ""))
        present = {True: "存在", False: "缺失"}
        lines.append(f"- `ARCHITECTURE.md` {present[diagnostics['has_architecture_md']]}")
        lines.append(f"- `openspec/atlas.md` {present[diagnostics['legacy_atlas_md']]}")
        lines.append(f"- 失效登记 {diagnostics['pruned_count']} 个")
        unmapped = ", ".join(_code_span(labels[mid]) for mid in diagnostics["unmapped_modules"])
        lines.append(f"- 未登记模块 {unmapped or '无'}")
    return "\n".join(lines) + "\n"


def inspect_workspace_atlas(
    workspace: str,
    *,
    scopes: Sequence[str] = (),
    diagnose: bool = False,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Return modules and their public declarations, plus direct caller-to-callee edges.

    Each interface carries a signature, repository-relative path and 1-based line.
    Reuse reminders include scoped modules and their immediate dependencies.
    """
    import bbx_atlas as atlas

    root = Path(workspace).expanduser().resolve() if workspace else None
    rows = parse_architecture_rows(str(root)) if root is not None else []
    if refresh and root is not None:
        atlas._label(root, rows, force=True)
    scan = atlas._scan_code(root, include_metadata=False) if root is not None else None
    nodes, members, raw_edges, _, pruned_count = atlas._atlas_topology(root, rows, scan)
    incoming, outgoing = atlas._neighbors(raw_edges)
    ordered = atlas._layout(nodes, raw_edges)
    layers = [{"id": f"L{index}", "label": label, "why": "", "ai_named": False}
              for index, label in enumerate(atlas._layer_labels(ordered, nodes))]
    ordered_nodes = [nodes[mid] for layer in ordered for mid in layer]
    if scan is not None and layers and (cache_path := atlas._cache_path(root, read_only=True)) is not None:
        graph = {"layers": layers, "nodes": ordered_nodes}
        atlas._CachedLabels(graph, atlas._read_cache(cache_path, root)).apply(graph)

    modules = []
    for node in ordered_nodes:
        mid = node["id"]
        module = {key: value for key, value in node.items() if key not in ("hot", "active_goal")}
        module.update(fan_in=len(incoming[mid]), interfaces=_public_interfaces(root, members.get(mid, ())))
        modules.append(module)
    edges = [{"from": source, "to": target} for source, target in sorted(raw_edges)]
    reminders = _reuse_reminders(modules, members, outgoing, scopes) if scopes else []
    diagnostics = {
        "has_architecture_md": bool(diagnose and root is not None and (root / ARCHITECTURE).is_file()),
        "legacy_atlas_md": bool(diagnose and root is not None and (root / LEGACY_ATLAS).is_file()),
        "unmapped_modules": sorted(mid for mid, node in nodes.items() if node["unmapped"]) if diagnose else [],
        "pruned_count": pruned_count if diagnose else 0,
    }
    return {
        "ok": True,
        "source_mode": "doc_only" if scan is None else "hybrid" if rows else "code_only",
        "layers": layers,
        "modules": modules,
        "edges": edges,
        "reuse_reminders": reminders,
        "diagnostics": diagnostics,
        "markdown": _render_markdown(layers, modules, outgoing, reminders, diagnostics if diagnose else None),
    }
