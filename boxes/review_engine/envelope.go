package reviewengine

import (
	"fmt"

	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/worktree"
)

// BuildEnvelope includes pinned facts and source paths only. The model receives
// the selected range, never the prior archive's unrelated private metadata.
func BuildEnvelope(r worktree.BranchReviewSnapshot, route Route, checks review.ReviewPreflightResult, plan, prior, focus string, multiAgent bool) review.ReviewEnvelope {
	mode := route.Mode
	objective := map[string]any{"objective_binding": mode.ObjectiveBinding}
	if nonblank(r.Contract.Goal) {
		objective["branch_goal"] = r.Contract.Goal
	}
	if plan != "" {
		objective["plan"] = plan
		objective["plan_role"] = "primary"
	}
	if focus != "" {
		objective["focus"] = focus
	}
	scope := map[string]any{
		"diff_scope": mode.DiffScope, "diff_range": fmt.Sprintf("%s...%s", r.MainBaseSHA, r.HeadSHA),
		"changed_files": append([]string{}, r.ChangedFiles...),
	}
	if prior != "" {
		scope["prior_review"] = prior
	}
	switch mode.Name {
	case incremental:
		scope["prior_reviewed_sha"] = string(*route.PriorSHA)
		scope["diff_range"] = fmt.Sprintf("%s..%s", *route.PriorSHA, r.HeadSHA)
		scope["changed_files"] = append([]string{}, r.IncrementalChangedFiles...)
	case trunkFinal:
		scope["trunk_direct_commit_files"] = append([]string{}, r.TrunkDirectCommitFiles...)
		children := make([]map[string]any, len(route.Children))
		for i, child := range route.Children {
			children[i] = map[string]any{"child_ref": string(child.ChildRef), "verified_sha": string(child.VerifiedSHA),
				"parent_before": string(child.ParentBefore), "parent_after": string(child.ParentAfter), "changed_files": append([]string{}, child.ChangedFiles...)}
		}
		scope["merged_children"] = children
	}
	return review.NewReviewEnvelope(mode.Name, r.Branch, string(r.HeadSHA), string(r.BaseRef), string(r.MainBaseSHA), r.DiffStat, r.BaseRefreshOnly, checks, objective, scope, multiAgent)
}
