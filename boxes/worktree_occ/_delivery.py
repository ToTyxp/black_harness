"""Branch instances, replay preparation and recoverable reference publication."""

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import os
from pathlib import Path
import tempfile
from uuid import uuid4

from contracts.worktree_contract import (
    BRANCH_COORDINATORS, DEFAULT_COORDINATOR, REVIEW_ARCHIVE_DIR, BranchContract, BranchInstanceSnapshot,
    BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord, MergeConfirmation,
)
from vocab import BbxError, CHILD_WORKTREES_DIR, parse_branch_ref, parse_commit_oid, parse_run_id

from . import _git as g, _verify
from ._clones import chain, changes, check_tree, cow_sandbox_at
from ._rounds import staged_round
from ._state import directory, read_json, sync_directory, write_json
from .hooks.rules import check_changes, fold, matches, scope_patterns


_REVIEW_EVIDENCE_FIELDS = (
    "gate_only_refresh", "frozen_objective_reviewed", "plan_sha256", "base_ref",
    "parent_instance_id", "parent_contract_version", "parent_plan_sha256",
)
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


def child_ref(branch):
    if isinstance(branch, str) and "/" not in branch and branch.casefold() != "main" and branch != "HEAD":
        branch = f"feat/{branch}"
    target = parse_branch_ref(branch, phase="child")
    if not target.startswith("refs/heads/feat/"):
        raise BbxError("child", "BAD_CHILD_BRANCH", "Child branches use feat/*")
    return target


def normalize_base_ref(base):
    ref = parse_branch_ref(base, forbid_main=False, phase="child")
    if ref != g.MAIN_REF and not ref.startswith("refs/heads/feat/"):
        raise BbxError("child", "BAD_BASE_BRANCH", "Base branches use main or feat/*")
    return ref


def diff_summary(repo, base_sha, head_sha):
    if base_sha == head_sha:
        return {"changed_files": [], "diff_stat": ""}
    names = g.output(repo, "diff", "--no-ext-diff", "--name-only", "-z", base_sha, head_sha, "--")
    stat = g.line(repo, "diff", "--no-ext-diff", "--stat", base_sha, head_sha, "--")
    return {"changed_files": [os.fsdecode(path) for path in names.removesuffix(b"\0").split(b"\0") if path],
            "diff_stat": stat}


def _instance_path(state, target, *, create=False):
    key = sha256(os.fsencode(target)).hexdigest()[:24]
    return state.subdir("instances", create=create) / f"{key}.json"


def _read_branch_snapshot(state, path):
    record = read_json(path)
    if record is None:
        return None
    try:
        target = child_ref(record["target_ref"])
        identity = record["instance_id"]
        if (record["target_ref"] != target or path != _instance_path(state, target)
                or not isinstance(identity, str) or not identity
                or Path(identity).name != identity or identity in (".", "..") or "\0" in identity):
            raise ValueError("Invalid branch instance identity")
        contract = record.get("contract", {})
        coordinator = record.get("coordinator", DEFAULT_COORDINATOR)
        if coordinator not in BRANCH_COORDINATORS:
            raise ValueError("Invalid branch coordinator")
        base = contract.get("base_ref", g.MAIN_REF)
        if normalize_base_ref(base) != base:
            raise ValueError("Invalid branch instance base")
        review_evidence = record.get("review_evidence", {})
        reviews = []
        for review in record.get("reviews", ()):
            evidence = review_evidence.get(str(review["round"]), {})
            # Accept snapshots that carry evidence inline until they are rewritten.
            reviews.append(BranchReviewRecord(**{
                **review,
                **{field: evidence[field] for field in _REVIEW_EVIDENCE_FIELDS if field in evidence},
            }))
        return BranchInstanceSnapshot(
            target, identity, record.get("contract_version", 1),
            BranchContract(**{**contract, "protect": tuple(scope_patterns(contract.get("protect", ())))}),
            tuple(reviews),
            record.get("merged_verified_sha"),
            tuple(MergedChildRecord(**row) for row in record.get("merged_children", ())),
            coordinator=coordinator,
        )
    except (AttributeError, BbxError, KeyError, TypeError, ValueError) as exc:
        raise BbxError("state", "BAD_BRANCH_SNAPSHOT", str(path)) from exc


def load_branch_snapshot(state, target):
    return _read_branch_snapshot(state, _instance_path(state, target))


def save_branch_snapshot(state, snapshot):
    record = asdict(snapshot)
    # Older readers unpack review rows directly and ignore extra snapshot keys.
    record["review_evidence"] = {
        str(review["round"]): {field: review.pop(field) for field in _REVIEW_EVIDENCE_FIELDS}
        for review in record["reviews"]
    }
    write_json(_instance_path(state, snapshot.target_ref, create=True), record)


def branch_snapshots(state):
    for path in sorted(state.subdir("instances").glob("*.json")):
        if snapshot := _read_branch_snapshot(state, path):
            yield snapshot


def instance(state, target):
    snapshot = load_branch_snapshot(state, target)
    return snapshot.instance_id if snapshot else None


def child_path(state, target):
    key = sha256(os.fsencode(target)).hexdigest()[:16]
    stem = target.rsplit("/", 1)[-1][:48]
    return state.workspace_root / CHILD_WORKTREES_DIR / f"{stem}-{key}"


def registered_child(repo, state, target):
    path = child_path(state, target)
    if (path.is_dir() and path.resolve() == path
            and [entry.path for entry in g.worktrees(repo) if entry.branch == target] == [path]):
        return path
    return None


def _unsealed_branch(repo, state, target):
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", target)
    if snapshot.merged_verified_sha or any(row["instance_id"] == snapshot.instance_id
                                           for _, _, row in _included_pending_merges(repo, state, {target})):
        raise BbxError("child", "BRANCH_INSTANCE_SEALED", target)
    return snapshot


def active_branch(repo, state, target):
    with state.policy_lock():
        snapshot = _unsealed_branch(repo, state, target)
        if not g.ref_oid(repo, target) or registered_child(repo, state, target) is None:
            raise BbxError("child", "CHILD_WORKTREE_REQUIRED", target)
        return snapshot


def child(repo, state, target, *, initial_contract=BranchContract(), coordinator=DEFAULT_COORDINATOR):
    """Open the child while the caller holds branch_policy."""
    path = child_path(state, target)
    short = target.removeprefix("refs/heads/")
    current = g.ref_oid(repo, target)
    directories = [entry.path for entry in g.worktrees(repo) if entry.branch == target]
    if directories and (directories != [path] or not path.is_dir() or path.resolve() != path):
        raise BbxError("child", "CHILD_PATH_OCCUPIED", target)
    if directories and current is None:
        raise BbxError("child", "TARGET_BRANCH_MISSING", target)
    if not directories:
        directory(state.workspace_root, create=True)
        directory(path.parent, create=True)
        if os.path.lexists(path):
            raise BbxError("child", "CHILD_PATH_OCCUPIED", str(path))
        if current is None:
            _delete_branch_snapshot(state, target)
            g.git(repo, "worktree", "add", "--quiet", "-b", short, "--", str(path), initial_contract.base_ref)
        else:
            g.git(repo, "worktree", "add", "--quiet", "--", str(path), short)
        current = g.ref_oid(repo, target)
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None:
        snapshot = BranchInstanceSnapshot(target, f"inst_{uuid4().hex}", contract=initial_contract,
                                          coordinator=coordinator)
        save_branch_snapshot(state, snapshot)
    return str(path), short, current, snapshot


def _resolve_coordinator(state, previous, base, requested, reset):
    parent = load_branch_snapshot(state, base) if base != g.MAIN_REF else None
    if requested is None:
        if parent and (not previous or reset):
            requested = parent.coordinator
        else:
            requested = previous.coordinator if previous else DEFAULT_COORDINATOR
    if requested not in BRANCH_COORDINATORS:
        raise BbxError("child", "BAD_COORDINATOR", str(requested))
    if previous and not reset and requested != previous.coordinator:
        raise BbxError("child", "COORDINATOR_IMMUTABLE", previous.target_ref)
    if parent and parent.coordinator != requested:
        raise BbxError("child", "COORDINATOR_MISMATCH", base)
    if requested == "codex" and base != g.MAIN_REF and not parent:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", base)
    return requested


def branch_configure(repo, state, target, contract, *, reset, base_specified, coordinator):
    try:
        contract = replace(contract, protect=tuple(dict.fromkeys(scope_patterns(contract.protect))))
    except (AttributeError, TypeError, ValueError) as exc:
        raise BbxError("child", "BAD_BRANCH_CONTRACT", str(exc)) from exc
    with branch_policy(repo, state, target):
        previous = load_branch_snapshot(state, target) if g.ref_oid(repo, target) is not None else None
        if base_specified is None:
            base_specified = contract.base_ref != g.MAIN_REF
        base = (previous.contract.base_ref if previous and not base_specified
                else normalize_base_ref(contract.base_ref))
        if previous and not reset and base != previous.contract.base_ref:
            raise BbxError("child", "BASE_BRANCH_IMMUTABLE", target)
        _check_base_chain(repo, state, target, base)
        coordinator = _resolve_coordinator(state, previous, base, coordinator, reset)
        contract = replace(contract, base_ref=base)
        _, _, _, snapshot = child(repo, state, target, initial_contract=contract, coordinator=coordinator)
        if reset:
            snapshot = BranchInstanceSnapshot(target, f"inst_{uuid4().hex}", contract=contract, coordinator=coordinator)
        elif contract == snapshot.contract:
            return snapshot
        else:
            snapshot = replace(snapshot, contract=contract, contract_version=snapshot.contract_version + 1)
        save_branch_snapshot(state, snapshot)
        return snapshot


def _check_base_chain(repo, state, target, base):
    seen = {target.casefold()}
    while True:
        if base.casefold() in seen:
            raise BbxError("child", "BASE_BRANCH_CYCLE", base)
        if g.ref_oid(repo, base) is None:
            code = "MAIN_BRANCH_MISSING" if base == g.MAIN_REF else "BASE_BRANCH_MISSING"
            raise BbxError("child", code, base)
        if base == g.MAIN_REF:
            return
        seen.add(base.casefold())
        parent = load_branch_snapshot(state, base)
        if parent is None:
            return
        if parent.merged_verified_sha or any(row["instance_id"] == parent.instance_id
                                            for _, _, row in _included_pending_merges(repo, state, {base})):
            raise BbxError("child", "BASE_BRANCH_SEALED", base)
        base = parent.contract.base_ref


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


def _check_instance(state, target, expected):
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None or snapshot.instance_id != expected:
        raise BbxError("land", "BRANCH_INSTANCE_MISMATCH", target)
    if snapshot.merged_verified_sha:
        raise BbxError("land", "RUN_CLOSED", target)
    return snapshot


def _path_group(used, paths):
    files = {fold(path): path for path in paths}
    dirs = {fold(str(parent)): str(parent) for path in paths
            for parent in Path(path).parents if parent != Path(".")}
    for key, path in files.items():
        if key in used and used[key][0] == "directory":
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    for key, path in dirs.items():
        if key in used and used[key] != ("directory", path):
            raise BbxError("land", "BATCH_CONFLICT", f"{path} overlaps {used[key][1]}")
    used.update((key, ("directory", path)) for key, path in dirs.items())
    used.update((key, ("file", path)) for key, path in files.items())


def _replay(repo, tip, parent, commit, scope):
    if tip == parent:
        tree = g.line(repo, "rev-parse", f"{commit}^{{tree}}")
    else:
        merged = g.git(repo, "-c", "merge.renormalize=false", "merge-tree", "--write-tree", "--no-messages",
                       f"--merge-base={parent}", tip, commit, check=False)
        if merged.returncode == 1:
            raise BbxError("land", "BATCH_CONFLICT", os.fsdecode(merged.stderr).strip() or
                           f"Replay of {commit} conflicts with {tip}")
        if merged.returncode:
            raise BbxError("git", "GIT_FAILED", os.fsdecode(merged.stderr).strip() or "merge-tree",
                           exit_code=merged.returncode)
        tree = os.fsdecode(merged.stdout).splitlines()[0]
    try:
        check_changes(changes(repo, tip, tree), scope, lambda *args, **kwargs: g.output(repo, *args, **kwargs))
        check_tree(repo, tree)
    except ValueError as exc:
        raise BbxError("land", "GIT_FENCE_DENY", str(exc)) from exc
    if tip == parent:
        return commit
    raw = g.output(repo, "cat-file", "commit", commit)
    headers, _, message = raw.partition(b"\n\n")
    fields = dict(row.split(b" ", 1) for row in headers.splitlines() if not row.startswith(b" "))
    author, ident = fields[b"author"].rsplit(b" <", 1)
    email, date = ident.rsplit(b"> ", 1)
    env = {"GIT_AUTHOR_NAME": os.fsdecode(author), "GIT_AUTHOR_EMAIL": os.fsdecode(email),
           "GIT_AUTHOR_DATE": os.fsdecode(date), "GIT_COMMITTER_NAME": g.IDENTITY_CONFIG["user.name"],
           "GIT_COMMITTER_EMAIL": g.IDENTITY_CONFIG["user.email"],
           "GIT_COMMITTER_DATE": os.fsdecode(fields[b"committer"].rsplit(b"> ", 1)[1])}
    encoding = os.fsdecode(fields.get(b"encoding", b"UTF-8"))
    return g.line(repo, "-c", f"i18n.commitEncoding={encoding}", "commit-tree",
                  "--no-gpg-sign", tree, "-p", tip, input=message, env=env)


def _staged_attempt(run, sid):
    try:
        return staged_round(run["slices"][sid])
    except StopIteration as exc:
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid) from exc


def _round_chain(repo, run, sid, attempt):
    item = run["slices"][sid]
    base = attempt.get("base_sha") or item.get("base_sha") or run["base_sha"]
    commits = chain(repo, base, item["staged_oid"])
    if not commits or commits != attempt["full_commits"]:
        raise BbxError("land", "STAGED_CHAIN_MISMATCH", sid)
    return list(zip([base, *commits], commits))


def _shared_commands(shared, path_commands):
    return {cmd for path in shared for cmd in path_commands.get(fold(path), ())}


def _shared_failure(repo, tip, commands):
    for cmd in sorted(commands):
        result = _verify.verify(repo, tip, cmd)
        if not result["ok"]:
            return {"code": "SHARED_MERGE_VERIFY_FAILED", "verify": result}
    return None


def _prepare(repo, run, current, *, handoff):
    replay_shared = set()
    while True:
        prepared, discovered = _prepare_pass(repo, run, current, handoff=handoff, replay_shared=replay_shared)
        if prepared is not None:
            return prepared
        replay_shared.update(discovered)


def _prepare_pass(repo, run, current, *, handoff, replay_shared):
    base = run["base_sha"]
    prior = run.get("partial_landed") or {}
    if not g.ancestor(repo, prior.get("landed_oid", base), current):
        raise BbxError("land", "BATCH_CONFLICT", "Target no longer contains the batch base or prior landing")
    heads = dict(prior.get("slice_heads", {}))
    commit_map = list(prior.get("commit_map", []))
    pending = [sid for sid in run["planned_slices"] if sid not in heads and (
        not run["slices"][sid]["staged_oid"] or run["slices"][sid].get("pending_rebase")
    )]
    if pending and not handoff:
        raise BbxError("land", "SLICES_NOT_STAGED", ", ".join(pending))
    used, path_commands, checks, conflicts, diagnostics = {}, {}, [], [], {}
    shared = set(prior.get("shared_paths_merged", []))
    _path_group(used, {path for path, _, _ in changes(repo, base, current)})
    for row in commit_map:
        cmd = _staged_attempt(run, row["slice_id"])["spec"]["verify_cmd"]
        source = row["source_oid"]
        for path, _, _ in changes(repo, source + "^", source):
            path_commands.setdefault(fold(path), set()).add(cmd)
    tip = current
    for sid in run["planned_slices"]:
        if sid in heads or sid in pending:
            continue
        pinned = run["slices"][sid]["staged_oid"]
        ref = g.staged_ref(run["run_id"], sid)
        if g.ref_oid(repo, ref) != pinned:
            raise BbxError("land", "STAGE_SHA_MISMATCH", ref)
        attempt = _staged_attempt(run, sid)
        history = _round_chain(repo, run, sid, attempt)
        scope, cmd = attempt["spec"]["scope"], attempt["spec"]["verify_cmd"]
        paths = {path for parent, commit in history for path, _, _ in changes(repo, parent, commit)}
        candidate, mapping, candidate_paths = tip, [], dict(used)
        try:
            _path_group(candidate_paths, paths)
            for parent, commit in history:
                candidate = _replay(repo, candidate, parent, commit, scope)
                mapping.append({"slice_id": sid, "source_oid": commit, "landed_oid": candidate})
        except BbxError as exc:
            if not handoff or exc.code != "BATCH_CONFLICT":
                raise
            conflicts.append(sid)
            continue
        overlapping = {path for path in paths if fold(path) in path_commands}
        candidate_shared = shared | overlapping
        if replay_shared:
            # A text conflict can hide a shared path in the optimistic pass.
            discovered = {fold(path) for path in overlapping} - replay_shared
            if discovered:
                return None, discovered
            # Check known shared paths from their first contributor, even before they overlap in replay.
            commands = _shared_commands(replay_shared, path_commands)
            if replay_shared.intersection(map(fold, paths)):
                commands.add(cmd)
            if failure := _shared_failure(repo, candidate, commands):
                conflicts.append(sid)
                diagnostics[sid] = failure
                continue
        # Publish the candidate's paths and commit mapping only when the entire slice replays.
        tip, used = candidate, candidate_paths
        heads[sid] = tip
        commit_map.extend(mapping)
        checks.append([ref, pinned])
        shared = candidate_shared
        for path in paths:
            path_commands.setdefault(fold(path), set()).add(cmd)
    partial = bool(pending or conflicts)
    advanced = tip != current
    if advanced and shared and not replay_shared:
        if failure := _shared_failure(repo, tip, _shared_commands(shared, path_commands)):
            if handoff:
                return None, {fold(path) for path in shared}
            result = failure["verify"]
            raise BbxError("land", failure["code"], f"{result['command']}: {result['reason']}\n{result['output_tail']}")
    return {"target_ref": run["target_ref"], "current_tip": current, "landed_oid": tip if advanced else None,
            "mode": "handoff" if handoff else "full", "commit_map": commit_map, "slice_heads": heads,
            "shared_paths_merged": sorted(shared), "partial": partial, "advanced": advanced,
            "pending_slices": pending, "conflicted_slices": conflicts, "staged_checks": checks,
            **({"conflict_diagnostics": diagnostics} if diagnostics else {})}, None


def prepared_ref(run):
    return f"{g.REF_ROOT}/prepared/{run['run_id']}"


def prepared_oid(run):
    last = run["landed"] or run.get("partial_landed") or {}
    return run.get("prepared_oid") or last.get("landed_oid")


def _clear_prepared(repo, run):
    ref, oid = prepared_ref(run), prepared_oid(run)
    if oid and g.ref_oid(repo, ref) == oid:
        g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)


def _finish_landing(repo, state, run, prepared):
    if prepared.get("partial"):
        run["partial_landed"] = prepared
    else:
        run.update(landed=prepared, partial_landed=None)
    run["pending_landing"] = None
    state.save_run(run)
    _clear_prepared(repo, run)


def _check_landing_protection(repo, run, prepared, protect):
    if not protect:
        return
    patterns = tuple(map(fold, protect))
    prior_count = len((run.get("partial_landed") or {}).get("commit_map", ()))
    for row in prepared["commit_map"][prior_count:]:
        for oid in dict.fromkeys((row["source_oid"], row["landed_oid"])):
            for path, _, _ in changes(repo, oid + "^", oid):
                if any(matches(fold(path), pattern) for pattern in patterns):
                    raise BbxError("land", "GIT_FENCE_DENY",
                                   f"Protected path: {path}. Redispatch slice {row['slice_id']} with current protection.")


def land(repo, state, run_id, *, handoff=False):
    with state.run_lock(run_id):
        run = state.run(run_id)
        if run["landed"] is not None:
            _clear_prepared(repo, run)
            return run["landed"]
        if run.get("merged_verified_sha"):
            raise BbxError("land", "RUN_CLOSED", run_id)
        target = run["target_ref"]
        prepared = run["pending_landing"]
        if prepared:
            handoff = prepared.get("mode") == "handoff"
        for _ in range(3):
            with state.policy_lock():
                protect = _check_instance(state, target, run["instance_id"]).contract.protect
                current = g.ref_oid(repo, target)
                if current is None:
                    raise BbxError("land", "TARGET_BRANCH_MISSING", target)
                if prepared and g.ancestor(repo, prepared["landed_oid"], current):
                    _finish_landing(repo, state, run, prepared)
                    return prepared
            recovering = prepared is not None and prepared["current_tip"] == current
            if not recovering:
                prepared = _prepare(repo, run, current, handoff=handoff)
            _check_landing_protection(repo, run, prepared, protect)

            def record():
                run.update(pending_landing=prepared, prepared_oid=prepared["landed_oid"])
                state.save_run(run)
                g.publish_ref(repo, prepared_ref(run), prepared["landed_oid"])

            try:
                with state.policy_lock():
                    latest_protect = _check_instance(state, target, run["instance_id"]).contract.protect
                    if latest_protect != protect:
                        prepared = run["pending_landing"]
                        continue
                    if g.ref_oid(repo, target) != current:
                        raise BbxError("land", "BRANCH_CAS_FAILED", target)
                    if prepared["landed_oid"] is None:
                        if run["pending_landing"] is not None:
                            run["pending_landing"] = None
                            state.save_run(run)
                        _clear_prepared(repo, run)
                        return prepared
                    checks = prepared.get("staged_checks")
                    if checks is None:
                        checks = [(g.staged_ref(run_id, sid), item["staged_oid"])
                                  for sid, item in run["slices"].items()]
                    g.advance(repo, target, current, prepared["landed_oid"], verify=checks, recovering=recovering,
                              record=None if recovering else record)
                    _finish_landing(repo, state, run, prepared)
                    return prepared
            except BbxError as exc:
                if exc.code != "BRANCH_CAS_FAILED" or g.ref_oid(repo, target) == current:
                    raise
                prepared = run["pending_landing"]
        raise BbxError("land", "BRANCH_CAS_FAILED", target)


def _branch_runs(state, target):
    return {run["run_id"]: run for run in state.records("runs") if run["target_ref"] == target}


@contextmanager
def branch_policy(repo, state, target, *, run_id=None):
    """Recover included merges before allowing changes to the branch snapshot."""
    run_ids = {run_id} if run_id is not None else set()
    while True:
        with ExitStack() as locks:
            for locked_id in sorted(run_ids):
                locks.enter_context(state.run_lock(locked_id))
            with state.policy_lock():
                pending = list(_included_pending_merges(repo, state, {target}, destinations={target}))
                needed = {parse_run_id(owner, phase="merge") for _, _, record in pending for owner in record["run_ids"]}
                if not needed.issubset(run_ids):
                    run_ids.update(needed)
                    continue
                for path, pending_path, record in pending:
                    _finish_merge(repo, state, path, pending_path, record)
                yield
                return


def merge(repo, state, branch, verified_sha, *, cleanup=False, confirm=None):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=False, confirm=confirm)


def merge_branch(repo, state, branch, verified_sha, *, cleanup=False):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=True)


def _merge_branch_to_base(repo, state, branch, verified_sha, *, cleanup, subbranch, confirm=None):
    target = child_ref(branch)
    verified = parse_commit_oid(verified_sha, phase="merge")
    recovery_runs = set()
    approved = None
    while True:
        with ExitStack() as locks:
            run_ids = set(_branch_runs(state, target)) | recovery_runs
            for run_id in sorted(run_ids):
                locks.enter_context(state.run_lock(run_id))
            with state.policy_lock():
                runs = _branch_runs(state, target)
                # Run creation can add a run while merge acquires its locks.
                if not runs.keys() <= run_ids:
                    continue
                snapshot = load_branch_snapshot(state, target)
                records = state.subdir("merges", create=True)
                paths = _merge_records(records, target, snapshot.instance_id if snapshot else None,
                                       verified, g.ref_oid(repo, target))
                prior = paths[2] or paths[3] or {}
                dest = snapshot.contract.base_ref if snapshot else prior.get("dest_ref", g.MAIN_REF)
                if subbranch and not dest.startswith("refs/heads/feat/"):
                    raise BbxError("merge", "NOT_A_SUBBRANCH", target)
                if not subbranch and dest != g.MAIN_REF:
                    raise BbxError("merge", "SUBBRANCH_USE_MERGE_BRANCH", target)
                # Finish included child journals before taking their parent as a source or destination.
                pending = list(_included_pending_merges(repo, state, {dest}, destinations={target, dest}))
                needed = {parse_run_id(owner, phase="merge") for _, _, row in pending for owner in row["run_ids"]}
                if not needed <= run_ids:
                    recovery_runs.update(needed)
                    continue
                for path, pending_path, row in pending:
                    if pending_path != paths[1]:
                        _finish_merge(repo, state, path, pending_path, row)
                snapshot = load_branch_snapshot(state, target)
                if approved is not None and approved != snapshot:
                    raise BbxError("merge", "MERGE_CONFIRMATION_STALE", target)
                result = _merge_into(repo, state, target, dest, verified, runs, paths=paths, cleanup=cleanup,
                                     snapshot=snapshot, confirmed=approved is not None)
                if not isinstance(result, MergeConfirmation):
                    return result
        # No run, policy, or Git ref locks are held while waiting for a person.
        if confirm is None or confirm(result) is not True:
            raise BbxError("merge", "MERGE_CONFIRMATION_REQUIRED", target)
        approved = snapshot


def _merge_owner(record):
    return record["target_ref"], record["instance_id"], record["verified_sha"]


def _merge_records(records, target, identity, verified, tip):
    def read_pair(key):
        path, pending_path = records / f"{key}.json", records / f".{key}.pending"
        return path, pending_path, read_json(path), read_json(pending_path)

    expected = (target, identity, verified)
    legacy = read_pair(verified)
    if identity is None and tip is None:
        # A cleanup retry has only the target and SHA to locate its most recent receipt.
        history = [
            (candidate.stat().st_mtime_ns, candidate, record)
            for candidate in records.glob(f"{verified}*.json")
            if (record := read_json(candidate)) and record["target_ref"] == target
            and record["verified_sha"] == verified
        ]
        if history:
            _, path, previous = max(history)
            expected = _merge_owner(previous)
            legacy = read_pair(path.stem)
        elif legacy[3] is not None and legacy[3]["target_ref"] == target:
            expected = _merge_owner(legacy[3])
    selected = legacy
    owners = {_merge_owner(row) for row in legacy[2:] if row is not None}
    if identity is not None or (tip is not None and owners - {expected}):
        if identity is None and any(owner[0] != target for owner in owners):
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
        instance_key = sha256(os.fsencode(f"{target}\0{identity or ''}")).hexdigest()[:24]
        qualified = read_pair(f"{verified}.{instance_key}")
        if any(row is not None for row in qualified[2:]) or owners - {expected}:
            selected = qualified
    for row in selected[2:]:
        if row is None:
            continue
        owner = _merge_owner(row)
        if owner[0] != target or owner[2] != verified:
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
        if owner != expected:
            raise BbxError("merge", "BRANCH_INSTANCE_MISMATCH", target)
    return selected


def _registered_parent(repo, state, snapshot, dest_ref):
    parent = load_branch_snapshot(state, dest_ref)
    if parent is None or registered_child(repo, state, dest_ref) is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", dest_ref)
    if parent.merged_verified_sha:
        raise BbxError("merge", "BASE_BRANCH_SEALED", dest_ref)
    if not snapshot or snapshot.coordinator != parent.coordinator:
        raise BbxError("merge", "COORDINATOR_MISMATCH", dest_ref)
    return parent


def _reviewed_parent(last):
    if last is None:
        return None, None, None
    return last.parent_instance_id, last.parent_contract_version, last.parent_plan_sha256


def _can_credit_child_review(repo, snapshot, parent, verified, current):
    """Allow existing AGY deliveries to carry review evidence across a verified clean synchronization."""
    last = snapshot.reviews[-1] if snapshot.reviews else None
    if not _aligned_review(snapshot, last):
        return False
    objective = _parent_objective(parent)
    if objective != _reviewed_parent(last):
        return False
    plan = snapshot.contract.plan
    digest = objective[2] if plan == parent.contract.plan else _plan_sha256(plan)
    return (not plan or digest == last.plan_sha256) and (
        (last.reviewed_sha == verified and last.main_base_sha == current)
        or _is_zero_overlap_merge_eligible(repo, last, snapshot, verified, current)
    )


def _require_delivery_review(repo, state, snapshot, verified, current, parent):
    contract = snapshot.contract
    if _clean_child_checkout(repo, state, snapshot.target_ref, verified) is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", snapshot.target_ref)
    last = snapshot.reviews[-1] if snapshot.reviews else None
    if (not contract.gate.strip() or not (contract.plan or contract.goal.strip())
            or review_status(repo, snapshot, verified, current) != "FRESH"
            or not _aligned_review(snapshot, last)
            or last.plan_sha256 != _plan_sha256(contract.plan)
            or (parent and _reviewed_parent(last) != _parent_objective(parent))):
        raise BbxError("merge", "DELIVERY_REVIEW_REQUIRED", snapshot.target_ref)
    return last


def verified_delivery(repo, state, snapshot, verified_sha):
    verified = parse_commit_oid(verified_sha, phase="delivery")
    target = child_ref(snapshot.target_ref)
    with state.policy_lock():
        active = _unsealed_branch(repo, state, target)
        if (active.instance_id != snapshot.instance_id or active.coordinator != snapshot.coordinator
                or active.contract_version != snapshot.contract_version or active.contract != snapshot.contract):
            raise BbxError("delivery", "BRANCH_INSTANCE_MISMATCH", target)
        prior = len(snapshot.reviews)
        if len(active.reviews) <= prior or active.reviews[:prior] != snapshot.reviews:
            raise BbxError("delivery", "NEW_REVIEW_REQUIRED", target)
        if g.ref_oid(repo, target) != verified:
            raise BbxError("delivery", "CHILD_SHA_MISMATCH", target)
        base = active.contract.base_ref
        parent = _registered_parent(repo, state, active, base) if base != g.MAIN_REF else None
        return _require_delivery_review(repo, state, active, verified, g.ref_oid(repo, base), parent)


def _merge_into(repo, state, target, dest_ref, verified, runs, *, paths, cleanup, snapshot, confirmed):
    identity = snapshot.instance_id if snapshot else None
    tip = g.ref_oid(repo, target)
    path, pending_path, previous, pending = paths
    cleanup = cleanup or bool(pending and pending.get("cleanup"))
    record = previous or pending
    if record and record.get("dest_ref", g.MAIN_REF) != dest_ref:
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    if snapshot and snapshot.merged_verified_sha and snapshot.merged_verified_sha != verified:
        raise BbxError("merge", "BRANCH_INSTANCE_SEALED", target)
    current = g.ref_oid(repo, dest_ref)
    subbranch = dest_ref != g.MAIN_REF
    if current is None:
        if subbranch and previous and (main := g.ref_oid(repo, g.MAIN_REF)) and g.ancestor(repo, verified, main):
            return _finish_merge(repo, state, path, pending_path, previous, cleanup=cleanup)
        code = "BASE_BRANCH_MISSING" if subbranch else "MAIN_BRANCH_MISSING"
        raise BbxError("merge", code, dest_ref)
    included = g.ancestor(repo, verified, current)
    if previous and not included:
        raise BbxError("merge", "BASE_MOVED" if subbranch else "MAIN_MOVED", verified)
    if not record or not included:
        if tip != verified:
            raise BbxError("merge", "CHILD_SHA_MISMATCH", target)
        if not included and not g.ancestor(repo, current, verified):
            raise BbxError("merge", "NON_FAST_FORWARD", verified)
        recovering = bool(pending and pending["main_before"] == current)
        parent = _registered_parent(repo, state, snapshot, dest_ref) if subbranch else None
        accepted_review = None
        if snapshot and snapshot.coordinator == "codex":
            accepted_review = _require_delivery_review(repo, state, snapshot, verified, current, parent)
            if not subbranch and not confirmed:
                checkout = g.checkout_for_update(repo, dest_ref, required=True)
                g.needs_checkout_update(checkout, dest_ref, current, verified, recovering=recovering)
                return MergeConfirmation(repo, target.removeprefix("refs/heads/"), identity, snapshot.contract_version,
                                         current, verified, accepted_review.diff_stat, cleanup)
        elif cleanup:
            _clean_child_checkout(repo, state, target, verified)
        if not record or record["main_before"] != current or subbranch:
            dispositions = {}
            for run_id, run in runs.items():
                if run["instance_id"] != identity:
                    continue
                interrupted = run["pending_landing"]
                if interrupted and g.ancestor(repo, interrupted["landed_oid"], verified):
                    _finish_landing(repo, state, run, interrupted)
                landed = run["landed"] or run.get("partial_landed")
                if landed and landed.get("landed_oid") and g.ancestor(repo, landed["landed_oid"], verified):
                    dispositions[run_id] = {
                        sid: "engine_landed" if sid in landed["slice_heads"] else "coordinator_resolved"
                        for sid in run["planned_slices"]
                    }
            record = {"target_ref": target, "instance_id": identity, "main_before": current,
                      "main_after": verified, "verified_sha": verified, "run_ids": sorted(dispositions),
                      "slice_dispositions": dispositions, "dest_ref": dest_ref}
            if subbranch:
                last = snapshot.reviews[-1] if snapshot.reviews else None
                parent_identity, parent_version, parent_digest = _reviewed_parent(last)
                passed = accepted_review is not None or _can_credit_child_review(repo, snapshot, parent, verified, current)
                record.update(parent_instance_id=parent.instance_id, merged_child=asdict(MergedChildRecord(
                    target, identity, verified, current, current if included else verified, passed,
                    parent_instance_id=parent_identity, parent_contract_version=parent_version,
                    parent_plan_sha256=parent_digest,
                )))
        journal = {**record, "cleanup": cleanup}
        if not included or current == verified:
            g.advance(repo, dest_ref, current, verified, verify=((target, verified),),
                      recovering=recovering, require_checkout=True,
                      record=lambda: write_json(pending_path, journal))
        else:
            write_json(pending_path, journal)
    return _finish_merge(repo, state, path, pending_path, record, cleanup=cleanup)


def _finish_merge(repo, state, path, pending_path, record, *, cleanup=False):
    receipt = {key: value for key, value in record.items() if key != "cleanup"}
    target, verified = record["target_ref"], record["verified_sha"]
    previous = read_json(path)
    if previous is not None and _merge_owner(previous) != _merge_owner(record):
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    if "merged_child" in record:
        parent = load_branch_snapshot(state, record["dest_ref"])
        if parent is not None and parent.instance_id == record["parent_instance_id"]:
            child_merge = MergedChildRecord(**record["merged_child"])
            if child_merge not in parent.merged_children:
                save_branch_snapshot(state, replace(parent, merged_children=(*parent.merged_children, child_merge)))
    for run_id in record["run_ids"]:
        run = state.run(run_id, required=False)
        if (run is not None and run["target_ref"] == target and run["instance_id"] == record["instance_id"]
                and not run.get("merged_verified_sha")):
            run["merged_verified_sha"] = verified
            state.save_run(run)
    if previous is None:
        write_json(path, receipt)
    snapshot = load_branch_snapshot(state, target)
    identity = snapshot.instance_id if snapshot else None
    if identity == record["instance_id"]:
        tip = g.ref_oid(repo, target)
        if (cleanup or record.get("cleanup")) and tip == verified:
            if cleanup and not (read_json(pending_path) or {}).get("cleanup"):
                write_json(pending_path, {**receipt, "cleanup": True})
            _cleanup_child(repo, state, target, verified)
            snapshot = None
        elif (cleanup or record.get("cleanup")) and tip is None and registered_child(repo, state, target) is None:
            _delete_branch_snapshot(state, target)
            snapshot = None
        if snapshot and snapshot.merged_verified_sha != verified:
            save_branch_snapshot(state, replace(snapshot, merged_verified_sha=verified))
    if pending_path.exists():
        pending_path.unlink()
        sync_directory(path.parent)
    return {**receipt, "merge_record": str(path)}


def _included_pending_merges(repo, state, targets, *, destinations=()):
    records = state.subdir("merges")
    tips = {}
    for pending_path in sorted(records.glob(".*.pending")):
        record = read_json(pending_path)
        if not record:
            continue
        dest = record.get("dest_ref", g.MAIN_REF)
        incoming = dest != g.MAIN_REF and dest in destinations
        if record["target_ref"] not in targets and not incoming:
            continue
        if dest not in tips:
            tips[dest] = g.ref_oid(repo, dest)
        if tips[dest] and g.ancestor(repo, record["verified_sha"], tips[dest]):
            path = records / f"{pending_path.name[1:-len('.pending')]}.json"
            yield path, pending_path, record


def _clean_child_checkout(repo, state, target, tip):
    checkouts = [entry for entry in g.worktrees(repo) if entry.branch == target]
    if checkouts:
        expected = child_path(state, target)
        entry = checkouts[0]
        if len(checkouts) == 1 and entry.path == expected and not expected.is_symlink():
            if entry.locked:
                raise BbxError("merge", "CHILD_WORKTREE_LOCKED", str(entry.path))
            if g.clean(expected, expected=tip):
                return expected
        raise BbxError("merge", "DIRTY_CHILD_WORKTREE", str(entry.path))
    return None


def _cleanup_child(repo, state, target, tip):
    if path := _clean_child_checkout(repo, state, target, tip):
        g.git(repo, "worktree", "remove", "--", str(path))
    g.git(repo, "update-ref", "--no-deref", "-d", target, tip)
    _delete_branch_snapshot(state, target)


def _delete_branch_snapshot(state, target):
    path = _instance_path(state, target)
    if path.exists():
        path.unlink()
        sync_directory(path.parent)


def collect_branch_snapshots(repo, state, inventory, *, apply):
    def orphaned(target):
        return g.ref_oid(repo, target) is None and all(entry.branch != target for entry in g.worktrees(repo))

    for snapshot in branch_snapshots(state):
        target = snapshot.target_ref
        reclaimable = orphaned(target)
        inventory["branches"].append({"target_ref": target, "instance_id": snapshot.instance_id,
                                      "reclaimable": reclaimable})
        if apply and reclaimable:
            with state.policy_lock():
                if load_branch_snapshot(state, target) == snapshot and orphaned(target):
                    _delete_branch_snapshot(state, target)
                    inventory["removed_branches"].append(target)
