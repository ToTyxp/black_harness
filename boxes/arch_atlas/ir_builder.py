"""Project an atlas snapshot into the vendored Archify architecture schema."""

from __future__ import annotations

from collections import defaultdict
import re
from urllib.parse import urlsplit

from contracts.atlas_contract import ATLAS_HTML_FILENAME, ModuleSurface, StructuralSnapshot

from .extractor import digest

_COMPONENT_TYPES = {
    "assembly": "cloud",
    "boxes.conductor": "cloud",
    "boxes.observer_ui": "frontend",
    "boxes.security_guard": "security",
    "boxes.fact_ledger": "database",
    "boxes.posthoc_steward": "external",
    "boxes.arch_atlas": "external",
    "contracts": "messagebus",
    "vocab": "messagebus",
}
_LEGEND = {
    "frontend": "只读观测",
    "cloud": "总装与编排",
    "backend": "实现模块",
    "security": "安全守卫",
    "messagebus": "契约与共享语汇",
    "database": "事实账本",
    "external": "独立事后能力",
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
    # Archify also uses JavaScript string lengths in the delivery pipeline.
    return "\n".join(lines).encode("utf-16-le")[:2400].decode("utf-16-le", errors="ignore")


def build_ir(
    snapshot: StructuralSnapshot, *, reviews: dict[str, dict[str, str]], changes: dict[str, list[str]],
) -> dict:
    meta = {
        "title": f"{snapshot.repo_name or 'Repository'} · 架构图谱",
        "output": ATLAS_HTML_FILENAME,
        "locale": "zh-CN",
        "quality_profile": "standard",
        "feedback_links": False,
        "legend": {"mode": "auto", "entries": {key: {"label": label} for key, label in _LEGEND.items()}},
    }
    if snapshot.has_origin:
        meta["repository"] = _repository(snapshot)
    node_ids = {module.module_id: f"module-{digest(module.module_id)}" for module in snapshot.modules}
    incoming = defaultdict(set)
    outgoing = defaultdict(set)
    for edge in snapshot.edges:
        outgoing[edge.source_id].add(edge.target_id)
        incoming[edge.target_id].add(edge.source_id)

    components = []
    cards = []
    for module in snapshot.modules:
        module_id = module.module_id
        review = reviews.get(module_id)
        detail = [f"路径 {module.rel_path}", f"公开接口 {module.export_count}"]
        if module.flags:
            detail.append("结构诊断 " + ", ".join(module.flags))
        if review:
            detail.extend((f"评审 {review['verdict']}", review["interface_comment"], review["topology_comment"]))
        signature_hash = digest(sorted(_interface(module)))[:10]
        component = {
            "id": node_ids[module_id],
            "type": _COMPONENT_TYPES.get(module_id, "backend"),
            "label": module.label,
            "sublabel": f"{module.export_count} 接口 · {signature_hash}",
            "tag": f"入 {len(incoming[module_id])} · 出 {len(outgoing[module_id])}",
            "explanation": _explanation(detail),
        }
        if snapshot.has_origin and (sources := _sources(module)):
            component["sources"] = sources
        components.append(component)
        items = [f"路径 {module.rel_path}"]
        if module.source_file:
            items.append(f"入口 {module.source_file}")
        items.extend(
            f"{symbol.name} [{symbol.kind}]  {symbol.signature}  ({symbol.rel_path}:{symbol.line}–{symbol.end_line})"
            for symbol in module.symbols
        )
        if review:
            items.extend((f"评审 {review['verdict']}", review["interface_comment"], review["topology_comment"]))
        cards.append({"dot": "cyan", "title": module.label, "items": items})
    for module_id, items in sorted(changes.items()):
        cards.append({"dot": "amber", "title": f"{module_id} · 接口变更", "items": items})
    if snapshot.violations:
        cards.append({
            "dot": "rose", "title": "拓扑诊断", "items": [
                f"[{v.rule_id}] {v.message}" + (f" ({v.source_path}:{v.line})" if v.source_path else "")
                for v in snapshot.violations
            ],
        })

    return {
        "schema_version": 1,
        "diagram_type": "architecture",
        "meta": meta,
        "layout": {"mode": "auto"},
        "components": components,
        "connections": [
            {
                "id": edge.edge_id, "from": node_ids[edge.source_id], "to": node_ids[edge.target_id],
                "label": edge.label, **({"variant": "security"} if edge.violation_rule else {}),
            }
            for edge in snapshot.edges
        ],
        "cards": cards,
    }
