"""Two-stage Explorer -> Skeptic read-only active subtraction and defect patrol."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from .snapshot import blob_oid_at_commit, materialize_commit_tree, resolve_default_branch_oid, resolve_git_toplevel
from .store import CLOSED, PatrolStore, PatrolStoreError, stable_fingerprint

HERE = Path(__file__).resolve().parent
PROMPTS_DIR = HERE / "prompts"
_CANDIDATE_FIELDS = ("norm_rel_path", "symbol_or_route", "kind", "stable_rule_id", "title", "summary", "evidence")


def resolve_runtime_bbx_bin() -> Path:
    env_bin = os.environ.get("BBX_RUNTIME_BIN", "").strip()
    if env_bin:
        return Path(env_bin).expanduser()
    # Prefer sibling bundle in immutable release snapshot: <releases>/<sha>/bbx-steward/boxes/posthoc_steward
    release_candidate = HERE.parents[2] / "bbx-runtime" / "bin" / "bbx"
    if release_candidate.is_file():
        return release_candidate
    current_candidate = Path("~/.gemini-codex-runs/releases/current/bbx-runtime/bin/bbx").expanduser()
    if current_candidate.is_file():
        return current_candidate
    plugin_candidate = Path("~/.gemini/config/plugins/bbx-runtime/bin/bbx").expanduser()
    if plugin_candidate.is_file():
        return plugin_candidate
    repo_fallback = HERE.parents[1] / "assembly" / "bbx_cli.py"
    return repo_fallback


def _invoke_runtime_bbx(bbx_bin: Path, *args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    first_line = b""
    try:
        with bbx_bin.open("rb") as stream:
            first_line = stream.readline(128)
    except OSError:
        pass
    if bbx_bin.suffix == ".py" or b"python" in first_line:
        cmd = [sys.executable, "-B", str(bbx_bin), *args]
    else:
        cmd = [str(bbx_bin), *args]
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def check_codex_runtime_ready(bbx_bin: Path | None = None) -> tuple[bool, str]:
    """Run zero-turn bbx probe so missing codex/proxy skips cleanly without polluting FactLedger."""
    target = bbx_bin or resolve_runtime_bbx_bin()
    if not target.is_file():
        return False, f"bbx runtime binary not found: {target}"
    try:
        proc = _invoke_runtime_bbx(target, "probe", timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            return False, str(payload.get("errors") or payload.get("error") or "bbx probe failed")
        except Exception:
            return False, (proc.stderr or proc.stdout or "bbx probe failed").strip()
    return True, ""


def _text_fields(row: Any, fields: tuple[str, ...]) -> bool:
    return (
        isinstance(row, dict)
        and row.keys() == set(fields)
        and all(isinstance(row[field], str) and len(row[field]) <= 4096 for field in fields)
        and all(value.strip() for key, value in row.items() if key != "symbol_or_route")
    )


def _review_stage(
    bbx_bin: Path,
    target_cwd: Path,
    scratch: Path,
    stage: str,
    instructions_name: str,
    request_payload: dict[str, Any],
) -> dict[str, Any]:
    prompt_file = scratch / f"{stage}.json"
    output_file = scratch / f"{stage}-result.json"
    prompt_file.write_text(json.dumps(request_payload, ensure_ascii=False), encoding="utf-8")
    proc = _invoke_runtime_bbx(
        bbx_bin,
        "exec",
        str(target_cwd),
        "--sandbox",
        "readonly",
        "--instructions",
        str(PROMPTS_DIR / instructions_name),
        "--prompt",
        str(prompt_file),
        "--out",
        str(output_file),
        timeout=600,
    )
    if proc.returncode != 0 or not output_file.is_file():
        raise PatrolStoreError(f"{stage} exec failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}")
    try:
        result = json.loads(output_file.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise PatrolStoreError(f"{stage} returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise PatrolStoreError(f"{stage} must return a JSON object")
    return result


def _collect_candidates(repo: Path, oid: str, store: PatrolStore, rows: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(rows, list) or len(rows) > store.max_issues_per_run:
        raise PatrolStoreError("Explorer exceeded the candidate budget")
    known = {issue["fingerprint"] for issue in store.read_issues() if issue["status"] != CLOSED}
    candidates: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not _text_fields(row, _CANDIDATE_FIELDS):
            raise PatrolStoreError("Invalid explorer candidate")
        path = row["norm_rel_path"]
        fp = stable_fingerprint(path, row["symbol_or_route"], row["kind"], row["stable_rule_id"])
        if fp in candidates or fp in known:
            continue
        digest = blob_oid_at_commit(repo, oid, path)
        if digest is None or store.is_suppressed(stable_rule_id=row["stable_rule_id"], norm_rel_path=path, target_content_hash=digest):
            continue
        candidates[fp] = {**row, "target_content_hash": digest}
    return candidates


def _confirm_verdicts(candidates: dict[str, dict[str, Any]], rows: Any) -> tuple[list[str], dict[str, dict[str, Any]]]:
    if not isinstance(rows, list) or len(rows) != len(candidates):
        raise PatrolStoreError("Skeptic must return one verdict per candidate")
    verdicts: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not _text_fields(row, ("fingerprint", "verdict", "evidence")):
            raise PatrolStoreError("Invalid skeptic verdict")
        fp = row["fingerprint"]
        if fp not in candidates or fp in verdicts or row["verdict"] not in {"confirmed", "rejected", "insufficient"}:
            raise PatrolStoreError("Invalid or duplicate skeptic verdict")
        verdicts[fp] = row
    return [fp for fp, row in verdicts.items() if row["verdict"] == "confirmed"], verdicts


def run_patrol(
    repo: Path,
    store: PatrolStore,
    *,
    pinned_oid: str = "",
    snapshot_dir: Path | None = None,
    mode: str = "simplification",
    focus: str = "",
    bbx_bin: Path | None = None,
) -> dict[str, Any]:
    """Execute Explorer -> Skeptic read-only patrol against a clean snapshot tree (or materialize one)."""
    canon_repo = resolve_git_toplevel(repo)
    oid = pinned_oid or resolve_default_branch_oid(canon_repo)[1]
    runtime = bbx_bin or resolve_runtime_bbx_bin()
    run_id = f"patrol_{uuid4().hex}"
    run: dict[str, Any] = {
        "pinned_oid": oid,
        "mode": mode,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "STARTED",
    }
    store.record_run(run_id, run)
    try:
        with TemporaryDirectory(prefix="bbx-patrol-review-") as scratch_str:
            scratch = Path(scratch_str).resolve()
            if snapshot_dir is not None:
                target_cwd = snapshot_dir
            else:
                snap_tree = scratch / "clean-tree"
                materialize_commit_tree(canon_repo, oid, snap_tree, init_git=True)
                target_cwd = snap_tree

            context = {"pinned_oid": oid, "mode": mode, "focus": focus}
            explored = _review_stage(
                runtime,
                target_cwd,
                scratch,
                "explorer",
                "PATROL_EXPLORER_PROMPT.md",
                {**context, "max_candidates": store.max_issues_per_run},
            )
            candidates = _collect_candidates(canon_repo, oid, store, explored.get("candidates"))
            confirmed: list[str] = []
            verdicts: dict[str, dict[str, Any]] = {}
            if candidates:
                checked = _review_stage(
                    runtime,
                    target_cwd,
                    scratch,
                    "skeptic",
                    "PATROL_SKEPTIC_PROMPT.md",
                    {**context, "candidates": candidates},
                )
                confirmed, verdicts = _confirm_verdicts(candidates, checked.get("verdicts"))

        run.update(candidates=candidates, verdicts=verdicts)
        store.record_run(run_id, run)
        outcomes = [store.add_draft(run_id, candidates[fp]) for fp in confirmed]
        run.update(
            status="COMPLETED",
            issue_ids=[item["issue"]["issue_id"] for item in outcomes if "issue" in item],
            created_issue_ids=[item["issue"]["issue_id"] for item in outcomes if item.get("outcome") == "created"],
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        run.update(status="FAILED", error=str(exc))
    return store.record_run(run_id, run)
