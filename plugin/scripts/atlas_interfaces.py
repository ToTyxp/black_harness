#!/usr/bin/env python3
"""Public topological interface projection and migration diagnostics for BBX Atlas."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
import re
from typing import Any, Dict, Sequence

from atlas_rows import ARCHITECTURE, LEGACY_ARCHITECTURE, LEGACY_ATLAS, read_architecture
from atlas_rows import parse_architecture_rows as parse_architecture_rows
from guards.defaults import ATLAS_SIGNATURE_PREVIEW_LIMIT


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


def _python_interfaces_from_tree(tree):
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


JS_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")


def _js_named_exports(source, offset, line):
    from bbx_atlas import JS_TOKEN

    specifier, exports = [], []
    for match in JS_TOKEN.finditer(source, offset):
        token = match[0]
        if token.startswith(("//", "/*")):
            continue
        if token not in (",", "}"):
            if len(specifier) == 3 or not JS_IDENTIFIER.fullmatch(token):
                return
            specifier.append(token)
            continue
        if len(specifier) == 1:
            exports.append((specifier[0], "export", "export { " + specifier[0] + " }", line))
        elif len(specifier) == 3 and specifier[1] == "as":
            exports.append((specifier[2], "export", "export { " + " ".join(specifier) + " }", line))
        elif specifier or token == ",":
            return
        if token == "}":
            yield from exports
            return
        specifier.clear()


def _js_interfaces(source):
    from bbx_atlas import JS_ATOM, JS_SPACE
    declarations = re.compile(
        JS_ATOM + rf"|(?<![\w$.])(?P<export>export\b{JS_SPACE}"
        rf"(?:(?P<names>\{{)|"
        rf"(?:(?P<modifier>default|declare)\b{JS_SPACE})?"
        rf"(?:(?P<qualifier>abstract|async)\b{JS_SPACE})?"
        rf"(?P<kind>function|class|const|let|var)\b{JS_SPACE}(?:(?P<star>\*){JS_SPACE})?"
        rf"(?P<name>{JS_IDENTIFIER.pattern})))"
    )
    offset, line = 0, 1
    for match in declarations.finditer(source):
        if match["export"]:
            line += source.count("\n", offset, match.start())
            offset = match.start()
            if match["names"]:
                yield from _js_named_exports(source, match.end(), line)
                continue
            kind, name = match["kind"], match["name"]
            if kind == "class" and name == "extends":
                continue
            prefix = ["export", match["modifier"], match["qualifier"], kind + (match["star"] or ""), name]
            yield name, kind, " ".join(filter(None, prefix)), line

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
            lines.extend(_interface_line(interface)
                         for interface in module["interfaces"][:ATLAS_SIGNATURE_PREVIEW_LIMIT])
    if reminders:
        lines.extend(("", "## 复用提醒", ""))
        for reminder in reminders:
            lines.append(f"- {_code_span(reminder['label'])}")
            lines.extend(_interface_line(interface) for interface in reminder["interfaces"])
    if diagnostics is not None:
        lines.extend(("", "## 架构文档诊断", ""))
        status_labels = {"present": "存在", "empty": "存在（空文件）", "missing": "缺失", "unavailable": "不可用"}
        current = diagnostics["architecture_md_status"]
        legacy = diagnostics["legacy_architecture_md_status"]
        lines.append(f"- `{ARCHITECTURE}` {status_labels[current]}")
        lines.append(f"- `{LEGACY_ARCHITECTURE}` {status_labels[legacy]}")
        if diagnostics["legacy_architecture_md"]:
            if current == "missing":
                lines.append(f"- 当前从旧版根文件读取架构表。请将其迁移到 `{ARCHITECTURE}`。")
            elif diagnostics["has_architecture_md"]:
                lines.append(f"- 新旧文件并存，当前使用 `{ARCHITECTURE}`。请核对内容后清理旧版根文件。")
            else:
                lines.append(f"- 旧版根文件仍存在。请先修复 `{ARCHITECTURE}` 的路径，再核对并清理旧版根文件。")
        lines.append(f"- `{LEGACY_ATLAS}` {'存在' if diagnostics['legacy_atlas_md'] else '缺失'}")
        lines.append(f"- 失效登记 {diagnostics['pruned_count']} 个")
        unmapped = ", ".join(_code_span(labels[mid]) for mid in diagnostics["unmapped_modules"])
        lines.append(f"- 未登记模块 {unmapped or '无'}")
        lines.append(f"- 循环依赖 {len(diagnostics['cycles'])} 组")
        for agent in diagnostics["declarative_agents"]:
            paths = ", ".join(_code_span(path) for path in agent["paths"])
            lines.append(f"- 声明式代理 {_code_span(agent['label'])} · {paths} · {agent['only_does']}")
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
    rows, documents = read_architecture(root, diagnose=diagnose)
    scan = atlas._scan_code(root, include_metadata=False, collect_interfaces=True) if root is not None else None
    refresh_fields = {}
    if refresh:
        status = atlas._label(root, rows, force=True, scan=scan) if scan is not None else "failed"
        refresh_fields["refresh_status"] = status
    nodes, members, raw_edges, pruned_count, declarative = atlas._atlas_topology(root, rows, scan)
    incoming, outgoing = atlas._neighbors(raw_edges)
    ordered = atlas._layout(nodes, raw_edges)
    layers = [{"id": f"L{index}", "label": label, "why": "", "ai_named": False}
              for index, label in enumerate(atlas._layer_labels(ordered, nodes))]
    ordered_nodes = [nodes[mid] for layer in ordered for mid in layer]
    if scan is not None and layers and (cache_path := atlas._cache_path(root, read_only=True)) is not None:
        graph = {"layers": layers, "nodes": ordered_nodes}
        atlas._CachedLabels(graph, atlas._read_cache(cache_path, root)).apply(graph)

    modules = []
    interfaces = scan.interfaces if scan is not None else {}
    for node in ordered_nodes:
        mid = node["id"]
        module = {key: value for key, value in node.items() if key not in ("hot", "active_goal")}
        module.update(fan_in=len(incoming[mid]), interfaces=[
            interface for path in sorted(members.get(mid, ())) for interface in interfaces.get(path, ())
        ])
        modules.append(module)
    edges = [{"from": source, "to": target} for source, target in sorted(raw_edges)]
    reminders = _reuse_reminders(modules, members, outgoing, scopes) if scopes else []
    components = defaultdict(list)
    if diagnose:
        for mid, component in atlas._components(nodes, outgoing).items():
            components[component].append(mid)
    diagnostics = {
        "has_architecture_md": diagnose and documents[ARCHITECTURE] in ("present", "empty"),
        "legacy_atlas_md": diagnose and documents[LEGACY_ATLAS] in ("present", "empty"),
        "unmapped_modules": sorted(mid for mid, node in nodes.items() if node["unmapped"]) if diagnose else [],
        "pruned_count": pruned_count if diagnose else 0,
        "declarative_agents": declarative if diagnose else [],
        "cycles": sorted(sorted(group) for group in components.values() if len(group) > 1),
    }
    if diagnose:
        diagnostics.update(
            architecture_md_status=documents[ARCHITECTURE],
            legacy_architecture_md=documents[LEGACY_ARCHITECTURE] in ("present", "empty"),
            legacy_architecture_md_status=documents[LEGACY_ARCHITECTURE],
        )
    return {
        "ok": True,
        "source_mode": "doc_only" if scan is None else "hybrid" if rows else "code_only",
        "layers": layers,
        "modules": modules,
        "edges": edges,
        "reuse_reminders": reminders,
        "diagnostics": diagnostics,
        "markdown": _render_markdown(layers, modules, outgoing, reminders, diagnostics if diagnose else None),
        **refresh_fields,
    }
