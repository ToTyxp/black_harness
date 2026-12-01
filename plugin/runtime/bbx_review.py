"""Read-only review dispatch and branch-instance review records."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

import bbx_git as git
import bbx_ledger as ledger
from bbx_adapters import run_review
from bbx_errors import CommandError, failure_payload
from bbx_pool_home import write_private
from bbx_schema import SchemaError, _git_ref_oid, _repo_common_git, _worktree_records

_REVIEW_EXCERPT_LIMIT = 600


def _review_git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), "-c", "core.fsmonitor=false", *args]
    )


def _review_status(repo):
    status = _review_git(repo, "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames")
    return {os.fsdecode(entry[3:]): entry[:2] for entry in status.split(b"\0") if entry}


def _review_patch_digests(patch):
    entries = map(json.loads, patch.splitlines())
    return {entry["path"]: (entry["staged"], entry["unstaged"]) for entry in entries}


def _changed_paths(repo, before, after, old_patch, new_patch):
    old_head, old_paths = before
    head, new_paths = after
    paths = {path for path in old_paths.keys() | new_paths.keys() if old_paths.get(path) != new_paths.get(path)}
    if old_patch != new_patch:
        old_digests = _review_patch_digests(old_patch)
        new_digests = _review_patch_digests(new_patch)
        paths.update(path for path in old_digests.keys() | new_digests.keys()
                     if old_digests.get(path) != new_digests.get(path))
    if head != old_head:
        if head and old_head:
            names = _review_git(repo, "diff", "--name-only", "--no-renames", "-z", old_head, head, "--")
        else:
            names = _review_git(repo, "ls-tree", "-rz", "--name-only", head or old_head)
        paths.update(os.fsdecode(name) for name in names.split(b"\0") if name)
    return sorted(paths)


def _review_target(repo):
    with suppress(subprocess.CalledProcessError):
        ref = os.fsdecode(_review_git(repo, "symbolic-ref", "-q", "HEAD")).removesuffix("\n")
        if ref.startswith("refs/heads/"):
            return ref
    return None


def _write_review_ref(repo, target, instance_id, head, mode, result, prompt, output):
    with suppress(OSError, ledger.LedgerError, SchemaError):
        ledger.write_review_record(repo, {
            "schema": "bbx.review_ref.v1", "review_id": f"rev_{uuid4().hex[:12]}", "ts": ledger._utc_now(),
            "target_ref": target, "instance_id": instance_id, "head_sha": head or None,
            "mode": mode, "ok": result["ok"], "warning": result.get("warning"),
            "prompt_digest": sha256(prompt.encode("utf-8")).hexdigest(), "prompt_excerpt": prompt[:_REVIEW_EXCERPT_LIMIT],
            "output_digest": sha256(output.encode("utf-8")).hexdigest(), "output_excerpt": output[:_REVIEW_EXCERPT_LIMIT],
        })


def _review(args):
    repo = Path(os.fsdecode(_review_git(args.repo, "rev-parse", "--show-toplevel")).removesuffix("\n"))
    prompt = Path(args.prompt).expanduser().read_text(encoding="utf-8")
    out = Path(args.out).expanduser().resolve() if args.out else None
    if out is not None:
        worktrees = [Path(path) for path, _ in _worktree_records(str(repo))]
        if common := _repo_common_git(str(repo)):
            worktrees.append(Path(common))
        if any(out.is_relative_to(path) for path in worktrees):
            raise CommandError("review", "OUTPUT_INSIDE_REVIEW_TREE", str(out))
    status_before = (_git_ref_oid(str(repo), "HEAD"), _review_status(repo))
    target = _review_target(repo)
    instance_id = None
    if target is not None:
        with suppress(OSError, ledger.LedgerError, SchemaError):
            instance_id = ledger.read_branch_instance(repo, target)
    before = git.review_tracked_snapshot(repo)
    turn = run_review(backend=args.backend, repo_dir=str(repo), prompt_text=prompt,
                      role=args.mode, effort=args.effort, session_id=args.session,
                      **({"model": args.model} if args.model else {}))
    result = asdict(turn)
    if not turn.preflight_event_id:
        result.pop("preflight_event_id")
    try:
        status_after = (_git_ref_oid(str(repo), "HEAD"), _review_status(repo))
        after = git.review_tracked_snapshot(repo)
        if after != before or status_after != status_before:
            result["warning"] = {"reason": "REVIEW_TREE_CHANGED", "paths": _changed_paths(
                repo, status_before, status_after, before[1], after[1],
            )}
    except Exception as exc:
        result["warning"] = {"reason": "REVIEW_SNAPSHOT_FAILED", "detail": str(exc)}
    if out is not None and turn.ok:
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            write_private(out, turn.raw_text.encode("utf-8"))
        except OSError as exc:
            result.update(failure_payload("output", "REVIEW_OUTPUT_WRITE_FAILED", str(exc), out=str(out)))
        else:
            result["out"] = str(out)
    _write_review_ref(repo, target, instance_id, status_before[0], args.mode, result, prompt, turn.raw_text)
    return result
