"""Build a single JSON review request with pinned ranges and primary-source paths."""

from contracts.ports.review_contract import ReviewEnvelope, ReviewPreflightResult
from contracts.ports.worktree_contract import BranchReviewSnapshot
from vocab import MAIN_REF

from .modes import Route


def build_envelope(review: BranchReviewSnapshot, route: Route, checks: ReviewPreflightResult, *,
                   plan: str | None, prior: str | None, focus: str, multi_agent: bool) -> ReviewEnvelope:
    mode = route.mode
    objective = {"objective_binding": mode.objective_binding}
    if review.contract.goal.strip():
        objective["branch_goal"] = review.contract.goal
    if plan:
        objective["plan"] = plan
        background = review.base_ref != MAIN_REF and "branch_goal" in objective
        objective["plan_role"] = "background_only" if background else "primary"
    if focus:
        objective["focus"] = focus

    scope = {"diff_scope": mode.diff_scope, "diff_range": f"{review.main_base_sha}...{review.head_sha}",
             "changed_files": review.changed_files}
    if prior:
        scope["prior_review"] = prior
    if mode.name == "incremental":
        scope.update(prior_reviewed_sha=route.prior_sha, diff_range=f"{route.prior_sha}..{review.head_sha}",
                     changed_files=review.incremental_changed_files)
    elif mode.name in ("trunk_seam", "trunk_final"):
        scope["trunk_direct_commit_files"] = review.trunk_direct_commit_files
        scope["merged_children"] = [
            {"child_ref": item.child.child_ref, "verified_sha": item.child.verified_sha,
             "parent_before": item.child.parent_before, "parent_after": item.child.parent_after,
             "changed_files": item.child.changed_files, "review_passed": item.reviewed,
             "assumptions": item.assumptions, "open_items": item.open_items}
            for item in route.children
        ]
        scope["reviewed_children_assumptions"] = [note for item in route.children for note in item.assumptions]
        scope["reviewed_children_open_items"] = [note for item in route.children for note in item.open_items]
        if mode.name == "trunk_seam":
            scope["changed_files"] = review.trunk_direct_commit_files
        else:
            scope["unreviewed_children"] = [item.child.child_ref for item in route.children if not item.reviewed]

    return ReviewEnvelope(
        review_mode=mode.name, multi_agent=multi_agent, branch=review.branch, head_sha=review.head_sha,
        base_ref=review.base_ref, base_sha=review.main_base_sha, diff_stat=review.diff_stat,
        base_refresh_only=review.base_refresh_only, preflight_checks=checks, objective=objective, scope=scope,
    )
