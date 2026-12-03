"""Read-only black-box architecture atlas contract exposed to the post-hoc steward state machine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol, Tuple

from vocab import CommitOid

ATLAS_SCHEMA_VERSION = 1
ATLAS_CURRENT_MANIFEST = "current.json"
ATLAS_BUILDS_SUBDIR = "builds"
ATLAS_REVIEWS_FILE = "module_reviews.json"
ATLAS_AUDIT_FILENAME = "atlas.audit.json"
ATLAS_IR_FILENAME = "atlas.ir.json"
ATLAS_HTML_FILENAME = "atlas.html"
ATLAS_DELTA_HTML_FILENAME = "atlas.delta.html"


@dataclass(frozen=True)
class ExportedSymbol:
    name: str
    kind: str
    signature: str
    rel_path: str
    line: int
    end_line: int


@dataclass(frozen=True)
class ModuleSurface:
    module_id: str
    label: str
    layer: str
    rel_path: str
    symbols: Tuple[ExportedSymbol, ...]
    source_file: str
    line: int
    end_line: int
    export_count: int
    module_fingerprint: str
    flags: Tuple[str, ...] = ()


@dataclass(frozen=True)
class DependencyEdge:
    edge_id: str
    source_id: str
    target_id: str
    label: str
    kind: str
    line: int = 0
    violation_rule: str = ""


@dataclass(frozen=True)
class TopologyViolation:
    rule_id: str
    severity: str
    subject_id: str
    target_id: str
    message: str
    source_path: str = ""
    line: int = 0


@dataclass(frozen=True)
class StructuralSnapshot:
    head_oid: CommitOid
    repo_name: str
    repo_url: str
    has_origin: bool
    layout_kind: str
    language_mode: str
    fingerprint: str
    path_hash: str
    modules: Tuple[ModuleSurface, ...]
    edges: Tuple[DependencyEdge, ...]
    violations: Tuple[TopologyViolation, ...]


@dataclass(frozen=True)
class AtlasBuildResult:
    status: str
    mode: str
    version_id: str
    head_oid: str
    base_oid: str
    fingerprint: str
    llm_fingerprint: str
    manifest_path: Optional[Path] = None
    audit_path: Optional[Path] = None
    ir_path: Optional[Path] = None
    html_path: Optional[Path] = None
    delta_html_path: Optional[Path] = None
    warnings: Tuple[str, ...] = ()
    error: str = ""


class AtlasPort(Protocol):
    """Pure black-box capability seam for structural extraction, deterministic rendering, and incremental review."""

    def extract_structural_snapshot(
        self,
        snapshot_dir: Path,
        *,
        repo_root: Path,
        head_oid: str,
    ) -> StructuralSnapshot: ...

    def build_deterministic_atlas(
        self,
        snapshot: StructuralSnapshot,
        atlas_dir: Path,
        *,
        repo_root: Path,
        checked_oid: Optional[str] = None,
    ) -> AtlasBuildResult: ...

    def enrich_atlas_with_llm(
        self,
        snapshot: StructuralSnapshot,
        atlas_dir: Path,
        *,
        bbx_bin: Path,
        repo_root: Path,
        snapshot_dir: Path,
        model: Optional[str] = None,
        effort: str = "low",
    ) -> AtlasBuildResult: ...

    def mark_checked_oid(
        self,
        atlas_dir: Path,
        *,
        checked_oid: str,
    ) -> bool: ...
