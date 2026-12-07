"""Project an atlas snapshot into the vendored Archify v3.3.4 architecture schema."""

from __future__ import annotations

from collections import defaultdict
import re
from urllib.parse import urlsplit

from contracts.atlas_contract import ATLAS_HTML_FILENAME, DependencyEdge, ModuleSurface, StructuralSnapshot

from .extractor import digest

_MAX_CONNECTION_LABEL_UNITS = 12
_COMPONENT_TYPES = {
    "assembly": "frontend",
    "boxes.conductor": "cloud",
    "boxes.observer_ui": "frontend",
    "boxes.security_guard": "security",
    "boxes.fact_ledger": "database",
    "boxes.posthoc_steward": "external",
    "boxes.arch_atlas": "external",
    "contracts": "messagebus",
    "vocab": "database",
}
_LEGEND = {
    "frontend": "总装与只读观测",
    "cloud": "声明式编排",
    "backend": "核心执行黑盒",
    "security": "唯一安全守卫",
    "messagebus": "公开契约接缝",
    "database": "语汇核与事实账本",
    "external": "独立事后治理层",
}
_FLAG_LABELS = {
    "wide_surface": "宽接口",
    "missing_all": "缺 __all__",
    "high_fan_out": "高扇出",
    "orphan_module": "独立入口",
}
_FORGES = {"github.com": "github", "gitlab.com": "gitlab", "gitee.com": "gitee"}


def _repository(snapshot: StructuralSnapshot) -> dict[str, str]:
    if not re.fullmatch(r"[a-fA-F0-9]{40}", snapshot.head_oid):
        raise ValueError("Archify repository evidence requires a 40-character Git commit OID")
    parts = urlsplit(snapshot.repo_url)
    provider = _FORGES.get(parts.hostname)
    path_pattern = r"[\w.-]+(?:/[\w.-]+)+" if provider == "gitlab" else r"[\w.-]+/[\w.-]+"
    web = (
        provider and parts.scheme == "https" and parts.port in {None, 443}
        and re.fullmatch(path_pattern, parts.path.strip("/"), re.ASCII)
    )
    repository = {"url": snapshot.repo_url, "revision": snapshot.head_oid, "link_mode": "web" if web else "local-only"}
    if web:
        repository["provider"] = provider
    return repository


def _interface(module: ModuleSurface) -> set[tuple[str, str, str]]:
    return {(symbol.name, symbol.kind, symbol.signature) for symbol in module.symbols}


def signature_changes(snapshot: StructuralSnapshot, previous_audit: dict) -> dict[str, list[str]]:
    """Read the previous public inventory and list semantic signature changes."""
    before = {}
    for module in previous_audit.get("modules", []):
        before[module["module_id"]] = {
            (symbol["name"], symbol["kind"], symbol["signature"])
            for symbol in module["symbols"]
        }
    after = {module.module_id: _interface(module) for module in snapshot.modules}
    changes = {}
    for module_id in sorted(before.keys() | after.keys()):
        added = after.get(module_id, set()) - before.get(module_id, set())
        removed = before.get(module_id, set()) - after.get(module_id, set())
        if added or removed:
            changes[module_id] = [
                *(f"− {name} [{kind}]  {signature}" for name, kind, signature in sorted(removed)),
                *(f"+ {name} [{kind}]  {signature}" for name, kind, signature in sorted(added)),
            ]
    return changes


def _sources(module: ModuleSurface) -> list[dict]:
    sources = []
    for path, line, end, label in [
        (module.source_file or module.rel_path, module.line, module.end_line, "模块入口"),
        *((symbol.rel_path, symbol.line, symbol.end_line, symbol.name[:48]) for symbol in module.symbols),
    ]:
        if not path or re.search(r"[\\\x00-\x1f\x7f\ud800-\udfff]", path) or len(path.encode("utf-16-le")) // 2 > 240:
            continue
        if any(source["path"] == path for source in sources):
            continue
        source = {"path": path, "label": label}
        if line:
            source.update(line=line, end_line=max(line, end))
        sources.append(source)
        if len(sources) == 3:
            break
    return sources


def _explanation(lines: list[str]) -> str:
    # Archify uses JavaScript UTF-16 code-unit length (max 1200) during schema validation.
    text = "\n".join(line for line in lines if line)
    encoded = text.encode("utf-16-le")
    if len(encoded) <= 2400:
        return text
    return encoded[:2396].decode("utf-16-le", errors="ignore").rstrip() + "…"


def _connection_label(edge: DependencyEdge) -> str:
    """Fit the dependency label inside Archify's auto-layout corridor."""
    units = 0
    prefix_end = 0
    for index, char in enumerate(edge.label):
        units += 1 if char.isascii() or char == "…" else 2
        if units > _MAX_CONNECTION_LABEL_UNITS:
            return edge.label[:prefix_end] + "…"
        if units < _MAX_CONNECTION_LABEL_UNITS:
            prefix_end = index + 1  # Leave one unit for the ellipsis.
    return edge.label


def _top_symbol_names(module: ModuleSurface, limit: int = 4) -> str:
    roots: list[str] = []
    for sym in module.symbols:
        head = sym.name.split(".", 1)[0]
        if head not in roots:
            roots.append(head)
        if len(roots) >= limit:
            break
    if not roots:
        return "无公开符号"
    extra = len({s.name.split(".", 1)[0] for s in module.symbols}) - len(roots)
    return ", ".join(roots) + (f" 等 +{extra}" if extra > 0 else "")


def _status_hint(module: ModuleSurface, violated: bool) -> str:
    if violated:
        return "存在违规"
    if "wide_surface" in module.flags:
        return "宽接口"
    if "high_fan_out" in module.flags:
        return "高扇出"
    if module.export_count == 0:
        return "顶层/声明式"
    return "边界清晰"


def _build_boundaries(snapshot: StructuralSnapshot, node_ids: dict[str, str]) -> list[dict]:
    boundaries: list[dict] = []
    if snapshot.layout_kind == "bbx_four_layer":
        groups: list[tuple[str, str, list[str]]] = [
            ("region", "总装层 · Assembly", [m.module_id for m in snapshot.modules if m.layer == "assembly"]),
            (
                "region",
                "主干黑盒层 · Core Boxes",
                [
                    m.module_id for m in snapshot.modules
                    if m.layer == "boxes" and m.module_id not in {"boxes.posthoc_steward", "boxes.arch_atlas"}
                ],
            ),
            (
                "security-group",
                "事后治理层 · Post-hoc（与主流程零互引）",
                [m.module_id for m in snapshot.modules if m.module_id in {"boxes.posthoc_steward", "boxes.arch_atlas"}],
            ),
            (
                "region",
                "共享契约与语汇 · Contracts & Vocab",
                [m.module_id for m in snapshot.modules if m.layer in {"contracts", "vocab"}],
            ),
        ]
        for kind, label, mids in groups:
            wraps = [node_ids[mid] for mid in mids if mid in node_ids]
            if len(wraps) >= 2 or (kind == "security-group" and wraps):
                boundaries.append({"kind": kind, "label": label, "wraps": wraps})
    else:
        by_layer: dict[str, list[str]] = defaultdict(list)
        for m in snapshot.modules:
            by_layer[m.layer].append(node_ids[m.module_id])
        for layer, wraps in sorted(by_layer.items()):
            if len(wraps) >= 2:
                boundaries.append({"kind": "region", "label": f"模块域 · {layer}", "wraps": wraps})
    return boundaries


def _build_views(
    snapshot: StructuralSnapshot,
    node_ids: dict[str, str],
    violated_ids: set[str],
) -> list[dict]:
    all_ids = [node_ids[m.module_id] for m in snapshot.modules]
    if not all_ids:
        return []
    views = [
        {
            "id": "topology-overview",
            "label": "拓扑总览",
            "focus": all_ids,
            "note": f"{len(snapshot.modules)} 个黑盒模块、{len(snapshot.edges)} 条依赖边、{len(snapshot.violations)} 项拓扑违规",
        },
    ]
    seam_ids = [
        node_ids[m.module_id] for m in snapshot.modules
        if m.layer in {"contracts", "vocab"} or m.export_count > 0
    ]
    if seam_ids and seam_ids != all_ids:
        views.append({
            "id": "public-seams",
            "label": "公开接口面",
            "focus": seam_ids,
            "note": "聚焦暴露公开符号或契约协议的模块，审视接口是否收敛",
        })
    risk_ids = [
        node_ids[m.module_id] for m in snapshot.modules
        if m.module_id in violated_ids or any(f in m.flags for f in ("wide_surface", "high_fan_out"))
    ]
    if risk_ids:
        views.append({
            "id": "risk-audit",
            "label": "关注与风险点",
            "focus": risk_ids,
            "note": "高亮拓扑违规、宽接口或高扇出节点",
        })
    posthoc_ids = [
        node_ids[m.module_id] for m in snapshot.modules
        if m.module_id in {"boxes.posthoc_steward", "boxes.arch_atlas", "boxes.observer_ui"}
    ]
    if len(posthoc_ids) >= 2:
        views.append({
            "id": "posthoc-observer",
            "label": "事后治理与只读观测",
            "focus": posthoc_ids,
            "note": "独立事后治理层与零副作用观测侧车边界",
        })
    return views[:5]


def build_ir(
    snapshot: StructuralSnapshot, *, reviews: dict[str, dict[str, str]], changes: dict[str, list[str]],
) -> dict:
    node_ids = {module.module_id: f"module-{digest(module.module_id)[:12]}" for module in snapshot.modules}
    incoming: dict[str, set[str]] = defaultdict(set)
    outgoing: dict[str, set[str]] = defaultdict(set)
    dependency_details: dict[str, list[str]] = defaultdict(list)
    compacted_sources: set[str] = set()
    connection_labels: dict[str, str] = {}
    for edge in snapshot.edges:
        outgoing[edge.source_id].add(edge.target_id)
        incoming[edge.target_id].add(edge.source_id)
        label = _connection_label(edge)
        connection_labels[edge.edge_id] = label
        dependency_details[edge.source_id].append(f"• {edge.target_id}: {edge.label}")
        if label != edge.label:
            compacted_sources.add(edge.source_id)

    violated_ids = {v.subject_id for v in snapshot.violations} | {v.target_id for v in snapshot.violations if v.target_id}
    views = _build_views(snapshot, node_ids, violated_ids)
    meta: dict = {
        "title": f"{snapshot.repo_name or 'Repository'} · 黑盒架构地图",
        "subtitle": f"{len(snapshot.modules)} 个模块 · {len(snapshot.edges)} 条依赖边 · {len(snapshot.violations)} 项拓扑违规",
        "output": ATLAS_HTML_FILENAME,
        "locale": "zh-CN",
        "quality_profile": "standard",
        "feedback_links": False,
        "legend": {"mode": "auto", "entries": {key: {"label": label} for key, label in _LEGEND.items()}},
    }
    if views:
        meta["views"] = views
    if snapshot.has_origin:
        meta["repository"] = _repository(snapshot)

    components = []
    interface_card_items: list[str] = []
    topology_card_items: list[str] = []

    for module in snapshot.modules:
        module_id = module.module_id
        review = reviews.get(module_id)
        is_violated = module_id in violated_ids
        sig_short = digest(sorted(_interface(module)))[:4]
        hint = _status_hint(module, is_violated)

        detail = [f"路径: {module.rel_path} · 公开接口: {module.export_count} 项"]
        if module.flags:
            detail.append("诊断标记: " + " / ".join(_FLAG_LABELS.get(f, f) for f in module.flags))
        if module_id in compacted_sources:
            detail.append("依赖接口:\n" + "\n".join(dependency_details[module_id]))
        if review:
            detail.append(f"定位: {review['verdict']}")
            detail.append(f"接口合理性: {review['interface_comment']}")
            detail.append(f"拓扑合理性: {review['topology_comment']}")
        if module.symbols:
            preview = [f"• {s.name} [{s.kind}]" for s in module.symbols[:10]]
            if len(module.symbols) > 10:
                preview.append(f"… 共 {len(module.symbols)} 个公开符号")
            detail.append("暴露接口:\n" + "\n".join(preview))

        component: dict = {
            "id": node_ids[module_id],
            "type": _COMPONENT_TYPES.get(module_id, "backend"),
            "label": module.label,
            "sublabel": f"{module.export_count} 接口 · {hint}",
            "tag": f"入 {len(incoming[module_id])} 出 {len(outgoing[module_id])} · #{sig_short}",
            "explanation": _explanation(detail),
        }
        if is_violated or "wide_surface" in module.flags:
            component["emphasis"] = True
        if snapshot.has_origin and (sources := _sources(module)):
            component["sources"] = sources
        components.append(component)

        entry_ref = f" [{module.source_file}]" if (not snapshot.has_origin and module.source_file) else ""
        interface_card_items.append(
            f"{module.label}{entry_ref} ({module.export_count} 接口 · {hint}): {_top_symbol_names(module)}"
        )
        if review:
            topology_card_items.append(f"{module.label}: {review['verdict']}")
            if review.get("interface_comment"):
                topology_card_items.append(review["interface_comment"])

    cards: list[dict] = [
        {"dot": "emerald", "title": "黑盒暴露接口体检", "items": interface_card_items[:16]},
    ]
    if topology_card_items:
        cards.append({"dot": "cyan", "title": "模块职责与评注", "items": topology_card_items[:16]})
    if changes:
        diff_lines = []
        for mid, items in sorted(changes.items()):
            for line in items[:6]:
                diff_lines.append(f"{mid}: {line}")
            if len(items) > 6:
                diff_lines.append(f"{mid}: … 共 {len(items)} 项签名变更")
        cards.append({"dot": "amber", "title": "本次接口签名变更", "items": diff_lines[:20]})
    if snapshot.violations:
        cards.append({
            "dot": "rose",
            "title": "拓扑违规告警",
            "items": [
                f"[{v.rule_id}] {v.message}" + (f" ({v.source_path}:{v.line})" if v.source_path else "")
                for v in snapshot.violations[:16]
            ],
        })

    boundaries = _build_boundaries(snapshot, node_ids)
    ir: dict = {
        "schema_version": 1,
        "diagram_type": "architecture",
        "meta": meta,
        "layout": {"mode": "auto"},
        "components": components,
        "connections": [
            {
                "id": edge.edge_id,
                "from": node_ids[edge.source_id],
                "to": node_ids[edge.target_id],
                "label": connection_labels[edge.edge_id],
                **(
                    {"variant": "security", "emphasis": True}
                    if edge.violation_rule
                    else {"variant": "dashed"}
                    if edge.target_id in {"vocab", "boxes.fact_ledger"}
                    else {}
                ),
            }
            for edge in snapshot.edges
        ],
        "cards": cards,
    }
    if boundaries:
        ir["boundaries"] = boundaries
    return ir
