"""Build a single JSON review request with pinned ranges and primary-source paths."""

from contracts.ports.review_contract import ReviewEnvelope, ReviewPreflightResult
from contracts.ports.worktree_contract import BranchReviewSnapshot

from .modes import Route


def build_envelope(review: BranchReviewSnapshot, route: Route, checks: ReviewPreflightResult, *,
                   plan: str | None, prior: str | None, focus: str, multi_agent: bool) -> ReviewEnvelope:
    mode = route.mode
    objective = {"objective_binding": mode.objective_binding}
    if review.contract.goal.strip():
        objective["branch_goal"] = review.contract.goal
    if plan:
        objective["plan"] = plan
        objective["plan_role"] = "primary"
    if focus:
        objective["focus"] = focus

    scope = {"diff_scope": mode.diff_scope, "diff_range": f"{review.main_base_sha}...{review.head_sha}",
             "changed_files": review.changed_files}
    if prior:
        scope["prior_review"] = prior
    if mode.name == "incremental":
        scope.update(prior_reviewed_sha=route.prior_sha, diff_range=f"{route.prior_sha}..{review.head_sha}",
                     changed_files=review.incremental_changed_files)
    elif mode.name == "trunk_final":
        scope["trunk_direct_commit_files"] = review.trunk_direct_commit_files
        scope["merged_children"] = [
            {"child_ref": child.child_ref, "verified_sha": child.verified_sha,
             "parent_before": child.parent_before, "parent_after": child.parent_after,
             "changed_files": child.changed_files}
            for child in route.children
        ]

    return ReviewEnvelope(
        review_mode=mode.name, multi_agent=multi_agent, branch=review.branch, head_sha=review.head_sha,
        base_ref=review.base_ref, base_sha=review.main_base_sha, diff_stat=review.diff_stat,
        base_refresh_only=review.base_refresh_only, preflight_checks=checks, objective=objective, scope=scope,
    )
