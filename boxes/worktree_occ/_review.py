"""Freeze Git facts and archive branch review evidence."""

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import re
import stat

from contracts.ports.review_contract import has_frozen_objective_evidence
from contracts.ports.worktree_contract import (
    REVIEW_ARCHIVE_DIR, BranchReviewRecord, BranchReviewSnapshot, ReviewDiffCheck,
)
from contracts.primitives.json_strict import dumps_strict
from contracts.primitives.runtime_env import resolve_cache_dir
from vocab import short_branch_name, BbxError

from . import _git as g, _lease_state as leases
from ._clones import cow_sandbox_at
from ._snapshots import load_branch_snapshot, registered_child, save_branch_snapshot
from ._journals import _branch_runs, branch_policy
from ._records import utc_now
from ._state import directory, pending_landing, sync_directory, write_json


_REVIEW_PATH_DIFF = ("diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "-z")


def _plan_sha256(plan: str | None) -> str | None:
    if plan is None:
        return None
    try:
        return sha256(Path(plan).read_bytes()).hexdigest()
    except OSError:
        return None


def plan_matches(plan, review):
    return not plan or bool(review.plan_sha256 and review.plan_sha256 == _plan_sha256(plan))


def review_status(repo, snapshot, head_sha, base_sha):
    if snapshot.contract.base_ref != g.MAIN_REF or not snapshot.reviews:
        return "UNREVIEWED"
    review = snapshot.reviews[-1]
    if review.contract_version != snapshot.contract_version:
        return "CONTRACT_CHANGED"
    if review.reviewed_sha != head_sha:
        return "HEAD_ADVANCED"
    # A child can append evidence without advancing its parent's tip at any level.
    if review.merged_child_count != len(snapshot.merged_children) or not plan_matches(snapshot.contract.plan, review):
        return "UNREVIEWED"
    if not has_frozen_objective_evidence(snapshot.contract, review, snapshot.reviews):
        return "UNREVIEWED"
    if base_sha is None or review.main_base_sha != base_sha or not g.ancestor(repo, base_sha, head_sha):
        return "MAIN_DRIFTED"
    return "FRESH"


def _aligned_review(snapshot, last):
    return bool(last and last.contract_version == snapshot.contract_version
                and last.verdict == "PASS" and last.intent_aligned is True
                and has_frozen_objective_evidence(snapshot.contract, last, snapshot.reviews)
                and last.base_ref == snapshot.contract.base_ref
                and (not snapshot.contract.plan or last.plan_sha256))


def _unique_merge_base(repo, base, head):
    # Missing history or multiple best ancestors cannot prove a stable three-dot range.
    result = g.git(repo, "merge-base", "--all", base, head, check=False)
    bases = result.stdout.splitlines()
    return os.fsdecode(bases[0]) if not result.returncode and len(bases) == 1 else None


class _ReviewGitCache:
    """Request-local memo for immutable commit-OID queries inside one frozen CoW checkout."""

    def __init__(self, checkout):
        self.checkout = checkout
        self._exists = {}
        self._ancestors = {}
        self._merge_bases = {}

    def commit_exists(self, oid):
        if oid not in self._exists:
            self._exists[oid] = g.commit_exists(self.checkout, oid)
        return self._exists[oid]

    def ancestor(self, older, newer):
        key = (older, newer)
        if key not in self._ancestors:
            self._ancestors[key] = g.ancestor(self.checkout, older, newer)
        return self._ancestors[key]

    def optional_ancestor(self, older, newer):
        return self.commit_exists(older) and self.commit_exists(newer) and self.ancestor(older, newer)

    def unique_merge_base(self, base, head):
        key = (base, head) if base <= head else (head, base)
        if key not in self._merge_bases:
            self._merge_bases[key] = _unique_merge_base(self.checkout, base, head)
        return self._merge_bases[key]


def _is_zero_overlap_sync(repo, old_base, old_head, base_sha, head_sha, *, cache=None):
    opt_anc = cache.optional_ancestor if cache else (lambda a, b: g.optional_ancestor(repo, a, b))
    umb = cache.unique_merge_base if cache else (lambda a, b: _unique_merge_base(repo, a, b))
    if old_base == base_sha or not opt_anc(old_base, base_sha):
        return False
    if head_sha != old_head:
        parents = g.line(repo, "rev-list", "--parents", "-n", "1", head_sha).split()
        if parents != [head_sha, old_head, base_sha]:
            return False
    prior_base = umb(old_base, old_head)
    current_base = umb(base_sha, head_sha)
    if not prior_base or not current_base or not umb(old_head, base_sha):
        return False

    # Treat a rename as a deletion and an addition so both paths enter the comparison.
    raw = (*_REVIEW_PATH_DIFF, "--raw", "--no-abbrev")
    prior_diff = g.output(repo, *raw, prior_base, old_head, "--")
    # With rename detection off, raw output alternates metadata and a single path.
    branch_files = prior_diff.split(b"\0")[1::2]
    base_files = g.output(repo, *_REVIEW_PATH_DIFF, "--name-only", f"{old_base}..{base_sha}", "--")
    if not set(branch_files).isdisjoint(base_files.split(b"\0")[:-1]):
        return False

    merged = g.merge_tree(repo, old_head, base_sha)
    if merged.returncode or (head_sha != old_head and
                             merged.stdout != g.output(repo, "rev-parse", f"{head_sha}^{{tree}}")):
        return False
    # A new merge base can change the reviewed delta even when the merge is clean.
    return prior_diff == g.output(repo, *raw, current_base, head_sha, "--")


def _has_direct_runs(repo, state, snapshot, head_sha):
    for run in _branch_runs(state, snapshot.target_ref).values():
        if run["instance_id"] != snapshot.instance_id:
            continue
        pending = (pending_landing(run) or {}).get("landed_oid")
        if run.get("landed") or run.get("partial_landed") or (pending and g.optional_ancestor(repo, pending, head_sha)):
            return True
    return False


def _diff_check(repo, revisions):
    result = g.git(repo, "diff", "--check", "--no-ext-diff", "--no-color", revisions, "--",
                   check=False, env={"LC_ALL": "C"})
    if result.returncode not in (0, 2):
        raise BbxError("git", "GIT_FAILED", os.fsdecode(result.stderr).strip() or "diff --check",
                       exit_code=result.returncode)
    conflicts, warnings = [], []
    expect_body = False
    for line in os.fsdecode(result.stdout).split("\n"):
        # Only line-level whitespace errors echo the added source with a '+' prefix.
        # A diagnostic path can itself start with '+'.
        if expect_body and line.startswith("+"):
            expect_body = False
            continue
        expect_body = False
        if re.search(r":\d+: leftover conflict marker$", line):
            conflicts.append(line)
        elif re.search(r":\d+: ", line):
            warnings.append(line)
            expect_body = not line.endswith(": new blank line at EOF.")
    return ReviewDiffCheck(tuple(conflicts), tuple(warnings))


def _child_facts(repo, row, *, cache=None):
    anc = cache.ancestor if cache else (lambda a, b: g.ancestor(repo, a, b))
    umb = cache.unique_merge_base if cache else (lambda a, b: _unique_merge_base(repo, a, b))
    before, after, source = row.parent_before, row.parent_after, row.verified_sha
    if not anc(before, after) or not anc(source, after):
        return row, False
    base = umb(before, source)
    if not base:
        return row, False
    files = g.diff_paths(repo, base, source)
    parents = ()
    if source != after:
        parents = tuple(g.line(repo, "show", "-s", "--format=%P", after).split())
        if parents != (before, source):
            return row, False
        if not set(files).isdisjoint(g.diff_paths(repo, base, before)):
            return row, False
        merged = g.merge_tree(repo, before, source)
        if merged.returncode or merged.stdout != g.output(repo, "rev-parse", f"{after}^{{tree}}"):
            return row, False
    valid = (not row.merge_parents or row.merge_parents == parents) and (
        not row.changed_files or row.changed_files == files)
    return replace(row, changed_files=files, merge_parents=parents), valid


def _trunk_facts(repo, rows, base, head, changed, *, cache=None):
    if not rows:
        return (), False, tuple(sorted(_interval_paths(repo, base, base, head, cache=cache)))
    exists = cache.commit_exists if cache else (lambda oid: g.commit_exists(repo, oid))
    opt_anc = cache.optional_ancestor if cache else (lambda a, b: g.optional_ancestor(repo, a, b))
    children = []
    direct = set()
    tip = None
    valid = True
    for row in rows:
        if all(exists(oid) for oid in (row.parent_before, row.parent_after, row.verified_sha)):
            child, node_valid = _child_facts(repo, row, cache=cache)
        else:
            child, node_valid = row, False
        children.append(child)
        valid &= node_valid
        if not valid:
            continue
        if tip is None:
            direct.update(_interval_paths(repo, base, base, row.parent_before, cache=cache))
        elif tip != row.parent_before:
            if not opt_anc(tip, row.parent_before):
                valid = False
            else:
                direct.update(_interval_paths(repo, base, tip, row.parent_before, cache=cache))
        tip = row.parent_after
    if not valid or not opt_anc(tip, head):
        return tuple(children), False, changed
    if tip != head:
        direct.update(_interval_paths(repo, base, tip, head, cache=cache))
    return tuple(children), True, tuple(sorted(direct))


def _interval_paths(repo, base, start, end, *, cache=None):
    if start == end:
        return set()
    anc = cache.ancestor if cache else (lambda a, b: g.ancestor(repo, a, b))
    umb = cache.unique_merge_base if cache else (lambda a, b: _unique_merge_base(repo, a, b))
    # A sync and a later direct edit can cancel in the endpoint diff. Collect
    # ordinary commits in one walk, excluding history already on the base.
    revisions = (end, f"^{start}", f"^{base}", "--")
    names = g.output(repo, "log", "--format=", "--no-merges", "--name-only",
                     "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "-z", *revisions)
    paths = {os.fsdecode(path) for path in names.split(b"\0") if path}
    for line in g.line(repo, "rev-list", "--merges", "--parents", *revisions).splitlines():
        commit, first, *others = line.split()
        upstream = [parent for parent in others if anc(parent, base)]
        if len(others) == 1 and upstream:
            common = umb(first, upstream[0])
            if common and _is_zero_overlap_sync(repo, common, first, upstream[0], commit, cache=cache):
                continue
        paths.update(g.diff_paths(repo, first, commit))
        # A manual resolution can discard upstream changes without changing the first parent.
        for parent in upstream:
            common = umb(first, parent)
            paths.update(g.diff_paths(repo, common or first, parent))
    return paths


@contextmanager
def open_branch_review(repo, state, target):
    with branch_policy(repo, state, target):
        leases.require_clear(state, target, "review")
        snapshot = load_branch_snapshot(state, target)
        child_wt = registered_child(repo, state, target)
        if snapshot is None or child_wt is None:
            raise BbxError("review", "CHILD_WORKTREE_REQUIRED", target)
        _recover_review_links(snapshot)
        if snapshot.contract.delegation_id:
            raise BbxError("review", "DELEGATION_REVIEW_DENIED", target)
        if snapshot.contract.base_ref != g.MAIN_REF:
            raise BbxError("review", "SUBBRANCH_REVIEW_DISALLOWED", target, exit_code=2)
        if snapshot.merged_verified_sha:
            raise BbxError("review", "BRANCH_INSTANCE_SEALED", target)
        head_sha = g.ref_oid(repo, target)
        base_ref = snapshot.contract.base_ref
        base_sha = g.ref_oid(repo, base_ref)
        if base_sha is None:
            raise BbxError("review", "MAIN_BRANCH_MISSING", base_ref)
        if head_sha is None or g.head(child_wt) != head_sha or not g.clean(child_wt, expected=head_sha):
            raise BbxError("review", "DIRTY_CHILD_WORKTREE", str(child_wt))
        plan_sha256 = _plan_sha256(snapshot.contract.plan)
        direct_runs = _has_direct_runs(repo, state, snapshot, head_sha)
    last = snapshot.reviews[-1] if snapshot.reviews else None
    base_refresh_only = bool(last and last.reviewed_sha == head_sha
                             and last.contract_version == snapshot.contract_version
                             and last.base_ref == base_ref and last.main_base_sha != base_sha)
    with cow_sandbox_at(child_wt, head_sha, base_sha, base_ref=base_ref) as handle, ExitStack() as cleanup:
        # Only synchronous Git reads and isolated preflight checks use this snapshot.
        checkout = handle.checkout
        cleanup.callback(handle.mark_stopped)
        git_cache = _ReviewGitCache(checkout)
        revisions = f"{base_sha}...{head_sha}"
        diff_stat = g.line(checkout, "diff", "--no-ext-diff", "--shortstat", revisions).strip()
        changed = g.diff_paths(checkout, revisions)
        check = _diff_check(checkout, revisions)
        children, valid, direct = _trunk_facts(
            checkout, snapshot.merged_children, base_sha, head_sha, changed, cache=git_cache,
        )
        prior = last.reviewed_sha if last and last.contract_version == snapshot.contract_version else None
        ancestor = bool(prior and git_cache.optional_ancestor(prior, head_sha))
        merge_base = git_cache.unique_merge_base(base_sha, head_sha)
        prior_base = git_cache.unique_merge_base(last.main_base_sha, prior) if ancestor else None
        covered = tuple(row.parent_after for row in children
                        if valid and ancestor and git_cache.optional_ancestor(row.parent_after, prior))
        sync = bool(ancestor and _is_zero_overlap_sync(
            checkout, last.main_base_sha, prior, base_sha, head_sha, cache=git_cache,
        ))
        incremental = g.diff_paths(checkout, prior, head_sha) if ancestor else ()
        yield BranchReviewSnapshot(
            short_branch_name(target), target, child_wt, checkout, snapshot.instance_id,
            snapshot.contract_version, snapshot.contract, head_sha, base_sha, diff_stat,
            last.out_path if last else None, base_refresh_only, base_ref=base_ref,
            base_sources=g.base_sources(checkout, base_sha, changed), started_at=utc_now(),
            changed_files=changed, diff_check=check, reviews=snapshot.reviews, prior_reviewed_sha=prior,
            incremental_ancestor_valid=ancestor, incremental_changed_files=incremental,
            zero_overlap_sync_proven=sync, has_direct_branch_runs=direct_runs,
            merged_children=children, merged_children_chain_valid=valid, trunk_direct_commit_files=direct,
            plan_sha256=plan_sha256,
            merge_base_sha=merge_base, prior_merge_base_sha=prior_base, prior_covered_landings=covered,
        )


def _review_staging_path(archive):
    return archive.with_name(f".{archive.name}.pending")


def _recover_review_links(snapshot):
    for review in snapshot.reviews:
        archive = Path(review.out_path)
        if (archive.name != f"r{review.round}.json" or archive.parent.name != snapshot.instance_id
                or archive.parent.parent.name != REVIEW_ARCHIVE_DIR or archive.parent.resolve() != archive.parent):
            continue
        pending = _review_staging_path(archive)
        try:
            staged = pending.lstat()
            committed = archive.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(staged.st_mode) and staged.st_nlink == 2 and os.path.samestat(staged, committed):
            pending.unlink()
            sync_directory(archive.parent)


def _discard_review_staging(archive, *, committed):
    pending = _review_staging_path(archive)
    if pending.exists():
        # An uncommitted archive is ours only if it links to our staging file.
        if not committed and archive.exists() and os.path.samestat(archive.lstat(), pending.lstat()):
            archive.unlink()
        pending.unlink()
        sync_directory(archive.parent)


def commit_branch_review(repo, state, review, report, *, out, agy_session_dir, validate_output,
                         gate_only_refresh=False, frozen_objective_reviewed=False, plan_sha256=None,
                         prior_reviewed_sha=None, review_mode=None, write_user_output=None,
                         preflight_gate_ms: int | None = None, review_llm_ms: int | None = None):
    if (not isinstance(review, BranchReviewSnapshot)
            or not isinstance(review.started_at, str) or not review.started_at.strip()):
        raise BbxError("review", "INVALID_REVIEW_HANDLE", "Expected a review snapshot with a start time")
    if not isinstance(report, Mapping):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Expected a JSON object")
    report = dict(report)
    verdict, aligned = report.get("verdict"), report.get("intent_aligned")
    if verdict not in ("PASS", "ISSUES_FOUND") or not isinstance(aligned, bool):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Expected verdict and boolean intent_aligned")
    if gate_only_refresh and (not review_mode or verdict != "PASS" or not aligned):
        raise BbxError("review", "INVALID_REVIEW_REPORT", "Refresh requires a review mode and aligned PASS")
    with branch_policy(repo, state, review.target_ref):
        leases.require_clear(state, review.target_ref, "review")
        snapshot = load_branch_snapshot(state, review.target_ref)
        if review.base_ref != g.MAIN_REF or (snapshot and snapshot.contract.base_ref != g.MAIN_REF):
            raise BbxError("review", "SUBBRANCH_REVIEW_DISALLOWED", review.target_ref, exit_code=2)
        if (snapshot is None or snapshot.instance_id != review.instance_id or snapshot.merged_verified_sha
                or snapshot.contract.delegation_id):
            raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
        if (snapshot.contract_version != review.contract_version
                or snapshot.reviews != review.reviews
                or (prior_reviewed_sha is not None and prior_reviewed_sha != review.prior_reviewed_sha)
                or g.ref_oid(repo, review.target_ref) != review.head_sha
                or g.ref_oid(repo, review.base_ref) != review.main_base_sha):
            raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
        children = snapshot.merged_children
        if children != review.merged_children:
            # A rollback writer can omit derived fields. Compare the same Git facts in that case.
            children = tuple(_child_facts(repo, row)[0] for row in children)
        if (children != review.merged_children
                or _has_direct_runs(repo, state, snapshot, review.head_sha) != review.has_direct_branch_runs):
            raise BbxError("review", "BRANCH_REVIEW_CAS_FAILED", review.target_ref)
        number = len(snapshot.reviews) + 1
        session = review.contract.agy_session_dir or agy_session_dir
        archives = Path(session) / "scratch" / REVIEW_ARCHIVE_DIR if session else resolve_cache_dir(REVIEW_ARCHIVE_DIR)
        archive_dir = archives / snapshot.instance_id
        archive = archive_dir / f"r{number}.json"
        raw_out_path = Path(out) if out is not None else None
        if raw_out_path is not None:
            resolved_out = raw_out_path.resolve()
            if (resolved_out.is_relative_to(archives.resolve())
                    or any(resolved_out == Path(row.out_path).resolve() for row in snapshot.reviews)):
                raise BbxError("review", "REVIEW_ARCHIVE_OUTPUT_DENY", str(resolved_out))
        if validate_output is not None:
            validate_output(archive, True)
            if raw_out_path is not None:
                validate_output(resolved_out, False)
        leases.require_clear(state, review.target_ref, "review")
        record = BranchReviewRecord(
            number, review.contract_version, review.head_sha, review.main_base_sha, review.diff_stat,
            str(archive), verdict, aligned, review.base_refresh_only, gate_only_refresh=gate_only_refresh,
            frozen_objective_reviewed=gate_only_refresh or frozen_objective_reviewed,
            plan_sha256=plan_sha256, base_ref=review.base_ref,
            prior_reviewed_sha=prior_reviewed_sha, review_mode=review_mode,
            merged_child_count=len(children),
        )
        if session:
            directory(archives.parent, create=True)
        else:
            archives.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory(archives, create=True)
        directory(archive_dir, create=True)
        _recover_review_links(snapshot)
        _discard_review_staging(archive, committed=False)
        staged = _review_staging_path(archive)
        try:
            write_json(staged, report)
            staged.chmod(0o400)
            if snapshot.contract.plan:
                # A refresh reuses the opening plan. A full review can bind a newer plan on the same checkout.
                if (not plan_sha256 or (gate_only_refresh and plan_sha256 != review.plan_sha256)
                        or plan_sha256 != _plan_sha256(snapshot.contract.plan)):
                    raise BbxError("review", "BRANCH_REVIEW_PLAN_CHANGED", review.target_ref)
            os.link(staged, archive)
            sync_directory(archive_dir)
            if raw_out_path is not None:
                if write_user_output is None:
                    raw_out_path.parent.mkdir(parents=True, exist_ok=True)
                    write_json(raw_out_path, report)
                else:
                    content = dumps_strict(report, sort_keys=True, ensure_ascii=True, indent=None) + "\n"
                    write_user_output(raw_out_path, content, phase="review")
            save_branch_snapshot(state, replace(snapshot, reviews=(*snapshot.reviews, record)),
                                 review_started_at=review.started_at, preflight_gate_ms=preflight_gate_ms,
                                 review_llm_ms=review_llm_ms)
        except BaseException:
            # Keep the archive if replacing the snapshot succeeded before its directory sync failed.
            _discard_review_staging(archive, committed=load_branch_snapshot(state, review.target_ref) != snapshot)
            raise
        _discard_review_staging(archive, committed=True)
        return record
