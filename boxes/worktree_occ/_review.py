"""Freeze, evaluate and archive branch review evidence."""

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import os
from pathlib import Path
import tempfile

from contracts.worktree_contract import REVIEW_ARCHIVE_DIR, BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord
from vocab import BbxError

from . import _git as g, _lease_state as leases
from ._clones import cow_sandbox_at
from ._delivery import _branch_runs, branch_policy, load_branch_snapshot, registered_child, save_branch_snapshot
from ._state import directory, sync_directory, write_json
from .hooks.rules import fold, matches


_REVIEW_PATH_DIFF = ("diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "-z")


def _plan_sha256(plan: str | None) -> str | None:
    if plan is None:
        return None
    try:
        return sha256(Path(plan).read_bytes()).hexdigest()
    except OSError:
        return None


def _parent_objective(parent):
    if parent is None or parent.merged_verified_sha:
        return None
    digest = _plan_sha256(parent.contract.plan)
    if parent.contract.plan and digest is None:
        return None
    return parent.instance_id, parent.contract_version, digest


@dataclass(frozen=True)
class _ReviewSnapshot(BranchReviewSnapshot):
    # Keep the exact merge evidence for the archive CAS inside this box.
    merged_children: tuple[MergedChildRecord, ...] = ()
    parent_objective: tuple[str, int, str | None] | None = None


def review_status(repo, snapshot, head_sha, base_sha):
    if not snapshot.reviews:
        return "UNREVIEWED"
    review = snapshot.reviews[-1]
    if review.contract_version != snapshot.contract_version:
        return "CONTRACT_CHANGED"
    if review.reviewed_sha != head_sha:
        return "HEAD_ADVANCED"
    if (base_sha is None or review.base_ref != snapshot.contract.base_ref
            or review.main_base_sha != base_sha or not g.ancestor(repo, base_sha, head_sha)):
        return "MAIN_DRIFTED"
    return "FRESH"


def _aligned_review(snapshot, last):
    return bool(last and last.contract_version == snapshot.contract_version
                and last.verdict == "PASS" and last.intent_aligned is True
                and last.frozen_objective_reviewed is True
                and last.base_ref == snapshot.contract.base_ref
                and (not snapshot.contract.plan or last.plan_sha256))


def _is_zero_overlap_merge_eligible(repo, last, snapshot, head_sha, base_sha):
    if not _aligned_review(snapshot, last):
        return False
    return _is_zero_overlap_sync(repo, last.main_base_sha, last.reviewed_sha, base_sha, head_sha)


def _is_zero_overlap_sync(repo, old_base, old_head, base_sha, head_sha):
    if old_base == base_sha or not g.ancestor(repo, old_base, base_sha):
        return False
    if head_sha != old_head:
        parents = g.line(repo, "rev-list", "--parents", "-n", "1", head_sha).split()
        if parents != [head_sha, old_head, base_sha]:
            return False
        merged = g.git(repo, "merge-tree", "--write-tree", "--no-messages",
                       old_head, base_sha, check=False)
        if merged.returncode or merged.stdout != g.output(repo, "rev-parse", f"{head_sha}^{{tree}}"):
            return False

    # Treat a rename as a deletion and an addition so both paths enter the comparison.
    raw = (*_REVIEW_PATH_DIFF, "--raw", "--no-abbrev")
    prior_diff = g.output(repo, *raw, f"{old_base}...{old_head}", "--")
    # With rename detection off, raw output alternates metadata and a single path.
    branch_files = prior_diff.split(b"\0")[1::2]
    base_files = g.output(repo, *_REVIEW_PATH_DIFF, "--name-only", f"{old_base}..{base_sha}", "--")
    if not set(branch_files).isdisjoint(base_files.split(b"\0")[:-1]):
        return False

    # A new merge base can change the reviewed delta even when the merge is clean.
    return prior_diff == g.output(repo, *raw, f"{base_sha}...{head_sha}", "--")


def _has_blocking_review(snapshot, head_sha, plan_sha256):
    for row in reversed(snapshot.reviews):
        if row.contract_version != snapshot.contract_version or row.reviewed_sha != head_sha:
            continue
        if row.verdict == "ISSUES_FOUND":
            return True
        if (row.verdict == "PASS" and row.intent_aligned is True and row.frozen_objective_reviewed is True
                and row.base_ref == snapshot.contract.base_ref and row.plan_sha256 == plan_sha256
                and (not snapshot.contract.plan or plan_sha256 is not None)):
            return False
    return False


def _is_aggregated_children_eligible(repo, state, snapshot, head_sha, base_sha, plan_sha256):
    children = snapshot.merged_children
    if (not snapshot.contract.gate.strip() or not children or head_sha == base_sha
            or (snapshot.contract.plan and not plan_sha256)
            or _has_blocking_review(snapshot, head_sha, plan_sha256)):
        return False
    for run in _branch_runs(state, snapshot.target_ref).values():
        if run["instance_id"] != snapshot.instance_id:
            continue
        pending = (run.get("pending_landing") or {}).get("landed_oid")
        if run.get("landed") or run.get("partial_landed") or (pending and g.ancestor(repo, pending, head_sha)):
            return False
    covered_base = tip = children[0].parent_before
    for row in children:
        if (row.review_passed is not True or row.parent_instance_id != snapshot.instance_id
                or row.parent_contract_version != snapshot.contract_version
                or row.parent_plan_sha256 != plan_sha256
                or row.verified_sha != row.parent_after):
            return False
        if row.parent_before != tip:
            # A gap can only be a verified clean sync of the frozen base.
            parents = g.line(repo, "rev-list", "--parents", "-n", "1", row.parent_before).split()
            if (len(parents) != 3 or not g.ancestor(repo, parents[2], base_sha)
                    or not _is_zero_overlap_sync(repo, covered_base, tip, parents[2], row.parent_before)):
                return False
            covered_base = parents[2]
        if not g.ancestor(repo, row.parent_before, row.parent_after):
            return False
        tip = row.parent_after
    covered = ((covered_base == base_sha and tip == head_sha)
               or _is_zero_overlap_sync(repo, covered_base, tip, base_sha, head_sha))
    if not covered or not snapshot.contract.protect:
        return covered

    # Include both endpoints of renames in the same three-dot delta the model reviews.
    names = g.output(repo, *_REVIEW_PATH_DIFF, "--name-only", f"{base_sha}...{head_sha}", "--")
    patterns = tuple(fold(pattern) for pattern in snapshot.contract.protect)
    paths = (fold(os.fsdecode(path)) for path in names.split(b"\0") if path)
    return not any(matches(path, pattern) for path in paths for pattern in patterns)


@contextmanager
def open_branch_review(repo, state, target):
    with branch_policy(repo, state, target):
        leases.require_clear(state, target, "review")
        snapshot = load_branch_snapshot(state, target)
        child_wt = registered_child(repo, state, target)
        if snapshot is None or child_wt is None:
            raise BbxError("review", "CHILD_WORKTREE_REQUIRED", target)
        if snapshot.merged_verified_sha:
            raise BbxError("review", "BRANCH_INSTANCE_SEALED", target)
        head_sha = g.ref_oid(repo, target)
        base_ref = snapshot.contract.base_ref
        base_sha = g.ref_oid(repo, base_ref)
        if base_sha is None:
            code = "MAIN_BRANCH_MISSING" if base_ref == g.MAIN_REF else "BASE_BRANCH_MISSING"
            raise BbxError("review", code, base_ref)
        if head_sha is None or g.head(child_wt) != head_sha or not g.clean(child_wt, expected=head_sha):
            raise BbxError("review", "DIRTY_CHILD_WORKTREE", str(child_wt))
        plan_sha256 = _plan_sha256(snapshot.contract.plan) if snapshot.merged_children else None
        aggregated = _is_aggregated_children_eligible(repo, state, snapshot, head_sha, base_sha, plan_sha256)
        parent_objective = _parent_objective(load_branch_snapshot(state, base_ref)) if base_ref != g.MAIN_REF else None
    last = snapshot.reviews[-1] if snapshot.reviews else None
    blocked = snapshot.merged_children and not aggregated and _has_blocking_review(snapshot, head_sha, plan_sha256)
    base_refresh_only = bool(last and last.reviewed_sha == head_sha
                             and last.contract_version == snapshot.contract_version
                             and last.base_ref == base_ref and last.main_base_sha != base_sha)
    with cow_sandbox_at(child_wt, head_sha, base_sha, base_ref=base_ref) as checkout:
        diff_stat = g.line(checkout, "diff", "--no-ext-diff", "--shortstat", f"{base_sha}...{head_sha}").strip()
        eligible = not blocked and _is_zero_overlap_merge_eligible(checkout, last, snapshot, head_sha, base_sha)
        yield _ReviewSnapshot(
            target.removeprefix("refs/heads/"), target, child_wt, checkout, snapshot.instance_id,
            snapshot.contract_version, snapshot.contract, head_sha, base_sha, diff_stat,
            last.out_path if last else None, base_refresh_only, zero_overlap_eligible=eligible,
            last_passed_round=last.round if eligible else None,
            last_plan_sha256=last.plan_sha256 if eligible else None,
            base_ref=base_ref, aggregated_children_eligible=aggregated,
            aggregated_plan_sha256=plan_sha256 if aggregated else None, merged_children=snapshot.merged_children,
            parent_objective=parent_objective,
        )


def _review_staging_path(archive):
    return archive.with_name(f".{archive.name}.pending")


def _discard_review_staging(archive, *, committed):
    pending = _review_staging_path(archive)
    if pending.exists():
        # An uncommitted archive is ours only if it links to our staging file.
        if not committed and archive.exists() and os.path.samestat(archive.lstat(), pending.lstat()):
            archive.unlink()
        pending.unlink()
        sync_directory(archive.parent)


def commit_branch_review(repo, state, review, report, *, out, agy_session_dir, validate_output,
                         gate_only_refresh=False, frozen_objective_reviewed=False, plan_sha256=None):
    if not isinstance(report, Mapping):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Expected a JSON object")
    report = dict(report)
    verdict, aligned = report.get("verdict"), report.get("intent_aligned")
    if verdict not in ("PASS", "ISSUES_FOUND") or not isinstance(aligned, bool):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Expected verdict and boolean intent_aligned")
    aggregated = review.aggregated_children_eligible
    if gate_only_refresh and (not (review.zero_overlap_eligible or aggregated) or verdict != "PASS" or not aligned):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Gate-only refresh requires an eligible, aligned PASS")
    with branch_policy(repo, state, review.target_ref):
        leases.require_clear(state, review.target_ref, "review")
        snapshot = load_branch_snapshot(state, review.target_ref)
        if snapshot is None or snapshot.instance_id != review.instance_id or snapshot.merged_verified_sha:
            raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
        if gate_only_refresh:
            if (snapshot.contract_version != review.contract_version
                    or snapshot.contract.base_ref != review.base_ref
                    or g.ref_oid(repo, review.target_ref) != review.head_sha
                    or g.ref_oid(repo, review.base_ref) != review.main_base_sha):
                raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
            if aggregated:
                if (snapshot.merged_children != getattr(review, "merged_children", ())
                        or not _is_aggregated_children_eligible(repo, state, snapshot, review.head_sha,
                                                               review.main_base_sha, review.aggregated_plan_sha256)):
                    raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
                if plan_sha256 != review.aggregated_plan_sha256:
                    raise BbxError("review", "INVALID_REVIEW_REPORT", "Aggregate review requires matching plan evidence")
            else:
                if not snapshot.reviews or snapshot.reviews[-1].round != review.last_passed_round:
                    raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
                if snapshot.contract.plan and (not plan_sha256 or plan_sha256 != snapshot.reviews[-1].plan_sha256):
                    raise BbxError("review", "INVALID_REVIEW_REPORT", "Gate-only refresh requires matching plan evidence")
        number = len(snapshot.reviews) + 1
        session = review.contract.agy_session_dir or agy_session_dir
        root = Path(session) / "scratch" if session else Path(tempfile.gettempdir()).resolve()
        archive_dir = root / REVIEW_ARCHIVE_DIR / snapshot.instance_id
        archive = archive_dir / f"r{number}.json"
        if out is not None:
            out = Path(out).resolve()
            if (out.is_relative_to(archive_dir.parent)
                    or any(out == Path(row.out_path) for row in snapshot.reviews)):
                raise BbxError("review", "REVIEW_ARCHIVE_OUTPUT_DENY", str(out))
        if validate_output is not None:
            validate_output(archive, True)
            if out is not None:
                validate_output(out, False)
        parent_identity, parent_version, parent_digest = None, None, None
        if gate_only_refresh and not aggregated:
            # A sync refresh reuses the earlier review and its parent evidence.
            last = snapshot.reviews[-1]
            parent_identity, parent_version, parent_digest = (
                last.parent_instance_id, last.parent_contract_version, last.parent_plan_sha256,
            )
        elif objective := getattr(review, "parent_objective", None):
            if objective == _parent_objective(load_branch_snapshot(state, review.base_ref)):
                parent_identity, parent_version, parent_digest = objective
        leases.require_clear(state, review.target_ref, "review")
        record = BranchReviewRecord(
            number, review.contract_version, review.head_sha, review.main_base_sha, review.diff_stat,
            str(archive), verdict, aligned, review.base_refresh_only, gate_only_refresh=gate_only_refresh,
            frozen_objective_reviewed=gate_only_refresh or frozen_objective_reviewed,
            plan_sha256=plan_sha256, base_ref=review.base_ref, parent_instance_id=parent_identity,
            parent_contract_version=parent_version, parent_plan_sha256=parent_digest,
        )
        directory(root, create=True)
        directory(archive_dir.parent, create=True)
        directory(archive_dir, create=True)
        if snapshot.reviews:
            _discard_review_staging(Path(snapshot.reviews[-1].out_path), committed=True)
        _discard_review_staging(archive, committed=False)
        staged = _review_staging_path(archive)
        try:
            write_json(staged, report)
            staged.chmod(0o400)
            if gate_only_refresh and aggregated and plan_sha256 != _plan_sha256(snapshot.contract.plan):
                raise BbxError("review", "BRANCH_REVIEW_PLAN_CHANGED", review.target_ref)
            os.link(staged, archive)
            sync_directory(archive_dir)
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                write_json(out, report)
            save_branch_snapshot(state, replace(snapshot, reviews=(*snapshot.reviews, record)))
        except BaseException:
            # Keep the archive if replacing the snapshot succeeded before its directory sync failed.
            _discard_review_staging(archive, committed=load_branch_snapshot(state, review.target_ref) != snapshot)
            raise
        _discard_review_staging(archive, committed=True)
        return record
