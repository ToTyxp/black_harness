"""Review changed public surfaces through the read-only BBX execution CLI."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from contracts.atlas_contract import ATLAS_REVIEWS_FILE, StructuralSnapshot

from .extractor import digest

_PROMPT = Path(__file__).resolve().parent / "prompts/atlas_review.md"
_REVIEW_FIELDS = {"verdict", "interface_comment", "topology_comment"}


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate atlas review field {key!r}")
        result[key] = value
    return result


def _review(value: object, *, cached: bool) -> dict[str, str]:
    fields = _REVIEW_FIELDS | ({"module_fingerprint"} if cached else set())
    if not isinstance(value, dict) or value.keys() != fields or any(
        not isinstance(text, str) or not text.strip() or len(text) > 4000 for text in value.values()
    ):
        raise ValueError("Invalid atlas module review")
    return {key: text.strip() for key, text in value.items()}


def collect_reviews(
    snapshot: StructuralSnapshot, atlas_dir: Path, *, bbx_bin: Path, snapshot_dir: Path,
    model: str | None, effort: str,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]], str]:
    cache_path = atlas_dir / ATLAS_REVIEWS_FILE
    try:
        document = json.loads(cache_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except FileNotFoundError:
        document = {}
    if not isinstance(document, dict):
        raise ValueError("Invalid atlas module review cache")
    cache = {module_id: _review(value, cached=True) for module_id, value in document.items()}
    targets = {
        module.module_id: module for module in snapshot.modules
        if cache.get(module.module_id, {}).get("module_fingerprint") != module.module_fingerprint
    }
    if targets:
        payload = {
            "repo_name": snapshot.repo_name,
            "head_oid": snapshot.head_oid,
            "target_modules": [asdict(module) for module in targets.values()],
            "edges": [asdict(edge) for edge in snapshot.edges if edge.source_id in targets or edge.target_id in targets],
            "violations": [
                asdict(violation) for violation in snapshot.violations
                if violation.subject_id in targets or violation.target_id in targets
            ],
        }
        with TemporaryDirectory(prefix=".review-", dir=atlas_dir) as directory:
            prompt = Path(directory) / "payload.json"
            result = Path(directory) / "result.json"
            prompt.write_text(json.dumps(payload, ensure_ascii=True, sort_keys=True), encoding="utf-8")
            command = [str(bbx_bin.resolve()), "exec", str(snapshot_dir.resolve()), "--sandbox", "readonly", "--effort", effort]
            if model:
                command.extend(("--model", model))
            command.extend(("--instructions", str(_PROMPT), "--prompt", str(prompt), "--out", str(result)))
            process = subprocess.run(
                command, capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                errors="replace", timeout=900,
            )
            if process.returncode:
                raise RuntimeError(f"BBX atlas review exited with {process.returncode}: {process.stderr.strip()[:1200]}")
            output = json.loads(result.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        reviews = output.get("reviews") if isinstance(output, dict) and output.keys() == {"reviews"} else None
        if not isinstance(reviews, dict) or reviews.keys() != targets.keys():
            raise ValueError("BBX atlas review must cover exactly the requested modules")
        cache.update({
            module_id: {"module_fingerprint": target.module_fingerprint, **_review(reviews[module_id], cached=False)}
            for module_id, target in targets.items()
        })
    active = {module.module_id: cache[module.module_id] for module in snapshot.modules}
    return cache, active, digest(active)
