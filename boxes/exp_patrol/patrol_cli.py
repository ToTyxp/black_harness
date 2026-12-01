"""Run local QA patrol with python3 -B patrol_cli.py <repo> {run,list,recover}."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from patrol_store import CLOSED, PatrolStore, PatrolStoreError, stable_fingerprint

HERE = Path(__file__).resolve().parent
_CANDIDATE_FIELDS = ("norm_rel_path", "symbol_or_route", "kind", "stable_rule_id", "title", "summary", "evidence")


def _git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    return subprocess.run(
        ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15, env=env,
    ).stdout


def _review(repo, workspace, stage, instructions, request):
    prompt = workspace / f"{stage}.json"
    output = workspace / f"{stage}-result.json"
    prompt.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    runtime_bin = Path(os.environ.get("BBX_RUNTIME_BIN") or "~/.gemini/config/plugins/bbx-runtime/bin/bbx")
    subprocess.run(
        [str(runtime_bin.expanduser()), "exec", str(repo), "--sandbox", "readonly",
         "--instructions", str(HERE / instructions), "--prompt", str(prompt), "--out", str(output)],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=600,
    )
    try:
        result = json.loads(output.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise PatrolStoreError(f"{stage} returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise PatrolStoreError(f"{stage} must return an object")
    return result


def _text_fields(row, fields):
    return (
        isinstance(row, dict)
        and row.keys() == set(fields)
        and all(isinstance(row[field], str) and len(row[field]) <= 4096 for field in fields)
        and all(value.strip() for key, value in row.items() if key != "symbol_or_route")
    )


def _content_hash(repo, oid, path):
    record = _git(repo, "ls-tree", "-z", oid, "--", path)
    metadata, separator, name = record.partition(b"\t")
    if not separator or name != os.fsencode(path) + b"\0":
        return None
    mode, kind, digest = metadata.split()
    if kind != b"blob" or mode not in (b"100644", b"100755"):
        return None
    return digest.decode("ascii")


def _candidates(repo, oid, store, rows):
    if not isinstance(rows, list) or len(rows) > store.max_issues_per_run:
        raise PatrolStoreError("Explorer exceeded the candidate budget")
    known = {issue["fingerprint"] for issue in store.read_issues() if issue["status"] != CLOSED}
    candidates = {}
    for row in rows:
        if not _text_fields(row, _CANDIDATE_FIELDS):
            raise PatrolStoreError("Invalid explorer candidate")
        path = row["norm_rel_path"]
        fp = stable_fingerprint(path, row["symbol_or_route"], row["kind"], row["stable_rule_id"])
        if fp in candidates or fp in known:
            continue
        digest = _content_hash(repo, oid, path)
        if digest is None or store.is_suppressed(stable_rule_id=row["stable_rule_id"], norm_rel_path=path,
                                                 target_content_hash=digest):
            continue
        candidates[fp] = {**row, "target_content_hash": digest}
    return candidates


def _confirmed(candidates, rows):
    if not isinstance(rows, list) or len(rows) != len(candidates):
        raise PatrolStoreError("Skeptic must return one verdict per candidate")
    verdicts = {}
    for row in rows:
        if not _text_fields(row, ("fingerprint", "verdict", "evidence")):
            raise PatrolStoreError("Invalid skeptic verdict")
        fp = row["fingerprint"]
        if fp not in candidates or fp in verdicts or row["verdict"] not in {"confirmed", "rejected", "insufficient"}:
            raise PatrolStoreError("Invalid or duplicate skeptic verdict")
        verdicts[fp] = row
    return [fp for fp, row in verdicts.items() if row["verdict"] == "confirmed"], verdicts


def _run(repo, store, focus):
    oid = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    run_id = f"patrol_{uuid4().hex}"
    run = {"pinned_oid": oid, "started_at": datetime.now(timezone.utc).isoformat(), "status": "STARTED"}
    store.record_run(run_id, run)
    try:
        scratch_dir = store.root / "runs"
        with TemporaryDirectory(prefix="review-", dir=scratch_dir) as scratch:
            workspace = Path(scratch)
            context = {"pinned_oid": oid, "focus": focus}
            explored = _review(repo, workspace, "explorer", "PATROL_EXPLORER_PROMPT.md",
                               {**context, "max_candidates": store.max_issues_per_run})
            candidates = _candidates(repo, oid, store, explored.get("candidates"))
            confirmed, verdicts = [], {}
            if candidates:
                checked = _review(repo, workspace, "skeptic", "PATROL_SKEPTIC_PROMPT.md",
                                  {**context, "candidates": candidates})
                confirmed, verdicts = _confirmed(candidates, checked.get("verdicts"))

        # Preserve evidence before writing the issue projections.
        run.update(candidates=candidates, verdicts=verdicts)
        store.record_run(run_id, run)
        outcomes = [store.add_draft(run_id, candidates[fp]) for fp in confirmed]
        run.update(status="COMPLETED", issue_ids=[
            item["issue"]["issue_id"] for item in outcomes if "issue" in item
        ])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        run.update(status="FAILED", error=str(exc))
    return store.record_run(run_id, run)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--log-dir", type=Path, help="patrol state parent, outside the repository")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="list local issue drafts")
    commands.add_parser("recover", help="rebuild local projections from journals")
    run = commands.add_parser("run", help="run an explorer and skeptic in readonly mode")
    run.add_argument("--focus", default="", help="limit the review to this behavior")
    args = parser.parse_args(argv)

    try:
        start = args.repo.expanduser().resolve()
        repo = Path(os.fsdecode(_git(start, "rev-parse", "--show-toplevel")).removesuffix("\n"))
        store = PatrolStore(repo, log_dir=args.log_dir)
        if args.action == "run":
            result = _run(repo, store, args.focus)
        elif args.action == "list":
            result = {"issues": store.read_issues()}
        else:
            result = store.recover()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"patrol: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return int(result.get("status") == "FAILED")


if __name__ == "__main__":
    raise SystemExit(main())
