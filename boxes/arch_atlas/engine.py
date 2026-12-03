"""Publish verified, versioned architecture atlas artifacts through AtlasPort."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, mkdtemp
import time
from typing import Iterator
from uuid import uuid4

from contracts.atlas_contract import (
    ATLAS_AUDIT_FILENAME, ATLAS_BUILDS_SUBDIR, ATLAS_CURRENT_MANIFEST, ATLAS_DELTA_HTML_FILENAME,
    ATLAS_HTML_FILENAME, ATLAS_IR_FILENAME, ATLAS_REVIEWS_FILE, ATLAS_SCHEMA_VERSION, AtlasBuildResult,
    AtlasPort, StructuralSnapshot,
)
from vocab import BbxError, parse_commit_oid

from .archify_runner import render_atlas
from .extractor import extract_structural_snapshot
from .ir_builder import build_ir, signature_changes
from .llm_enricher import collect_reviews

_VERSION = re.compile(r"[0-9]{20}-[a-f0-9]{12}")


@contextmanager
def _locked(atlas_dir: Path) -> Iterator[None]:
    fd = os.open(atlas_dir / ".atlas.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path.name}")
    return value


def _current(atlas_dir: Path) -> dict:
    try:
        manifest = _read_json(atlas_dir / ATLAS_CURRENT_MANIFEST)
        version = manifest.get("version_id")
        if isinstance(version, str) and _VERSION.fullmatch(version):
            return manifest
    except (FileNotFoundError, ValueError):
        pass
    return {}


@contextmanager
def _stage_json(path: Path, value: dict) -> Iterator[Path]:
    with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=f".{path.name}-", dir=path.parent, delete=False) as stream:
        candidate = Path(stream.name)
        try:
            json.dump(value, stream, sort_keys=True, ensure_ascii=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            yield candidate
        finally:
            candidate.unlink(missing_ok=True)


def _write_json(path: Path, value: dict) -> None:
    with _stage_json(path, value) as candidate:
        os.replace(candidate, path)


def _prune(builds: Path, version_id: str, previous_id: str) -> None:
    versions = []
    for path in builds.iterdir():
        if path.is_symlink() or not path.is_dir():
            continue
        if _VERSION.fullmatch(path.name):
            versions.append(path)
        elif re.fullmatch(r"\.build-[a-z0-9_]{8}", path.name):
            shutil.rmtree(path)
    keep = {version_id}
    if any(path.name == previous_id for path in versions):
        keep.add(previous_id)
    else:
        last = max((path.name for path in versions if path.name != version_id), default="")
        keep.add(last)
    for path in versions:
        if path.name not in keep:
            shutil.rmtree(path)


def _publish_manifest(path: Path, manifest: dict, cache: dict | None) -> None:
    if cache is None:
        _write_json(path, manifest)
        return
    cache_path = path.parent / ATLAS_REVIEWS_FILE
    try:
        previous_cache = _read_json(cache_path)
    except FileNotFoundError:
        previous_cache = None
    with _stage_json(path, manifest) as candidate:
        _write_json(cache_path, cache)
        try:
            os.replace(candidate, path)
        except OSError:
            if previous_cache is None:
                cache_path.unlink(missing_ok=True)
            else:
                _write_json(cache_path, previous_cache)
            raise


class ArchAtlasEngine(AtlasPort):
    """Extract, render, and incrementally review clean repository snapshots."""

    extract_structural_snapshot = staticmethod(extract_structural_snapshot)

    def build_deterministic_atlas(
        self, snapshot: StructuralSnapshot, atlas_dir: Path, *, repo_root: Path, checked_oid: str | None = None,
    ) -> AtlasBuildResult:
        return self._build(snapshot, atlas_dir, repo_root=repo_root, checked_oid=checked_oid)

    def enrich_atlas_with_llm(
        self, snapshot: StructuralSnapshot, atlas_dir: Path, *, bbx_bin: Path, repo_root: Path,
        snapshot_dir: Path, model: str | None = None, effort: str = "low",
    ) -> AtlasBuildResult:
        return self._build(
            snapshot, atlas_dir, repo_root=repo_root, bbx_bin=bbx_bin, snapshot_dir=snapshot_dir, model=model, effort=effort,
        )

    def _build(
        self, snapshot: StructuralSnapshot, atlas_dir: Path, *, repo_root: Path, checked_oid: str | None = None,
        bbx_bin: Path | None = None, snapshot_dir: Path | None = None, model: str | None = None, effort: str = "low",
    ) -> AtlasBuildResult:
        mode = "llm_enriched" if bbx_bin is not None else "deterministic"
        base_oid = ""
        llm_fingerprint = ""
        try:
            atlas_dir = atlas_dir.resolve()
            atlas_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _locked(atlas_dir):
                previous = _current(atlas_dir)
                base_oid = previous.get("head_oid", "")
                cache = None
                reviews = {}
                if bbx_bin is not None and snapshot_dir is not None:
                    cache, reviews, llm_fingerprint = collect_reviews(
                        snapshot, atlas_dir, bbx_bin=bbx_bin, snapshot_dir=snapshot_dir, model=model, effort=effort,
                    )
                    if previous.get("head_oid") == snapshot.head_oid:
                        checked_oid = previous.get("checked_oid")
                checked = parse_commit_oid(checked_oid if checked_oid is not None else snapshot.head_oid, phase="atlas")
                return self._publish(
                    snapshot, atlas_dir, repo_root.resolve(), previous, checked, mode, cache, reviews, llm_fingerprint,
                )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, BbxError) as error:
            return AtlasBuildResult(
                "failed", mode, "", snapshot.head_oid, base_oid, snapshot.fingerprint, llm_fingerprint, error=str(error),
            )

    def _publish(
        self, snapshot: StructuralSnapshot, atlas_dir: Path, repo_root: Path, previous: dict, checked_oid: str,
        mode: str, cache: dict | None, reviews: dict[str, dict[str, str]], llm_fingerprint: str,
    ) -> AtlasBuildResult:
        builds = atlas_dir / ATLAS_BUILDS_SUBDIR
        builds.mkdir(mode=0o700, exist_ok=True)
        previous_id = previous.get("version_id", "")
        previous_dir = builds / previous_id
        changed = bool(previous and previous.get("fingerprint") != snapshot.fingerprint)
        same_head = previous.get("head_oid") == snapshot.head_oid and not changed
        base_oid = previous.get("head_oid", "") if changed else previous.get("base_oid", "") if same_head else ""
        prev_ir = previous_dir / ATLAS_IR_FILENAME
        prev_ir_path = prev_ir if changed and prev_ir.is_file() else None
        changes = {}
        warnings: tuple[str, ...] = ()
        if changed or same_head:
            try:
                previous_audit = _read_json(previous_dir / ATLAS_AUDIT_FILENAME)
                changes = signature_changes(snapshot, previous_audit) if changed else previous_audit.get("signature_changes", {})
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                warnings = ("Previous atlas signature inventory is unavailable.",)

        version_id = f"{time.time_ns():020d}-{uuid4().hex[:12]}"
        final = builds / version_id
        manifest_path = atlas_dir / ATLAS_CURRENT_MANIFEST
        pending = Path(mkdtemp(prefix=".build-", dir=builds))
        moved = False
        try:
            ir = build_ir(snapshot, reviews=reviews, changes=changes)
            _write_json(pending / ATLAS_IR_FILENAME, ir)
            delta = pending / ATLAS_DELTA_HTML_FILENAME
            warnings += render_atlas(
                pending / ATLAS_IR_FILENAME, pending / ATLAS_HTML_FILENAME, delta, repo_root=repo_root,
                has_repository="repository" in ir["meta"], prev_ir_path=prev_ir_path,
            )
            previous_delta = previous_dir / ATLAS_DELTA_HTML_FILENAME
            if same_head and previous_delta.is_file():
                shutil.copyfile(previous_delta, delta)
            artifacts = [ATLAS_AUDIT_FILENAME, ATLAS_IR_FILENAME, ATLAS_HTML_FILENAME]
            if delta.is_file():
                artifacts.append(ATLAS_DELTA_HTML_FILENAME)
            manifest = {
                "schema_version": ATLAS_SCHEMA_VERSION,
                "version_id": version_id,
                "head_oid": snapshot.head_oid,
                "checked_oid": checked_oid,
                "base_oid": base_oid,
                "fingerprint": snapshot.fingerprint,
                "llm_fingerprint": llm_fingerprint,
                "mode": mode,
                **{
                    key: (final / name).relative_to(atlas_dir).as_posix() if name in artifacts else None
                    for key, name in (
                        ("audit_rel", ATLAS_AUDIT_FILENAME), ("ir_rel", ATLAS_IR_FILENAME),
                        ("html_rel", ATLAS_HTML_FILENAME), ("delta_html_rel", ATLAS_DELTA_HTML_FILENAME),
                    )
                },
            }
            summary = {
                "module_count": len(snapshot.modules),
                "edge_count": len(snapshot.edges),
                "violation_count": len(snapshot.violations),
                "wide_surface_count": sum(1 for m in snapshot.modules if "wide_surface" in m.flags),
            }
            audit = {
                **asdict(snapshot), **manifest, "summary": summary,
                "reviews": reviews, "signature_changes": changes, "warnings": warnings,
            }
            _write_json(pending / ATLAS_AUDIT_FILENAME, audit)
            for name in artifacts:
                (pending / name).chmod(0o600)
            # Archify's delivery and compare receipts bind to the staging paths.
            for child in pending.iterdir():
                if child.name not in artifacts:
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
            os.replace(pending, final)
            moved = True
            _publish_manifest(manifest_path, manifest, cache)
        except BaseException:
            shutil.rmtree(final if moved else pending, ignore_errors=True)
            raise
        try:
            _prune(builds, version_id, previous_id)
        except OSError as error:
            warnings = (*warnings, f"Atlas build retention: {error}")
        return AtlasBuildResult(
            "ok", mode, version_id, snapshot.head_oid, base_oid, snapshot.fingerprint, llm_fingerprint, manifest_path,
            final / ATLAS_AUDIT_FILENAME, final / ATLAS_IR_FILENAME, final / ATLAS_HTML_FILENAME,
            final / ATLAS_DELTA_HTML_FILENAME if manifest["delta_html_rel"] else None, warnings,
        )

    def mark_checked_oid(self, atlas_dir: Path, *, checked_oid: str) -> bool:
        atlas_dir = atlas_dir.resolve()
        if not atlas_dir.is_dir():
            return False
        try:
            checked = parse_commit_oid(checked_oid, phase="atlas")
            with _locked(atlas_dir):
                manifest_path = atlas_dir / ATLAS_CURRENT_MANIFEST
                manifest = _current(atlas_dir)
                if not manifest:
                    return False
                audit_path = atlas_dir / ATLAS_BUILDS_SUBDIR / manifest["version_id"] / ATLAS_AUDIT_FILENAME
                audit = _read_json(audit_path)
                if manifest.get("checked_oid") == checked and audit.get("checked_oid") == checked:
                    return True
                updated = {**manifest, "checked_oid": checked}
                with _stage_json(manifest_path, updated) as next_manifest:
                    _write_json(audit_path, {**audit, "checked_oid": checked})
                    try:
                        os.replace(next_manifest, manifest_path)
                    except OSError:
                        _write_json(audit_path, audit)
                        raise
                return True
        except (OSError, ValueError, BbxError):
            return False
