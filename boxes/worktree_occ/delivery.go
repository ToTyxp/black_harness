package worktree_occ

import (
	"reflect"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func requireDeliveryReview(repo string, branch worktree.BranchInstanceSnapshot, verified, base string) (*worktree.BranchReviewRecord, error) {
	c := branch.Contract
	if strings.TrimSpace(c.Gate) != "" && ((c.Plan != nil && *c.Plan != "") || strings.TrimSpace(c.Goal) != "") {
		status, err := ReviewStatus(repo, branch, verified, base)
		if err != nil {
			return nil, err
		}
		if status == "FRESH" && len(branch.Reviews) > 0 {
			review := branch.Reviews[len(branch.Reviews)-1]
			if alignedReview(branch, &review) && PlanMatches(c.Plan, review) {
				return &review, nil
			}
		}
	}
	return nil, vocab.NewError("merge", "DELIVERY_REVIEW_REQUIRED", string(branch.TargetRef))
}

func sameDeliveryInstance(a, b worktree.BranchInstanceSnapshot) bool {
	return a.InstanceID == b.InstanceID && a.Coordinator == b.Coordinator && a.ContractVersion == b.ContractVersion && reflect.DeepEqual(a.Contract, b.Contract)
}

func hasNextReview(prior, active []worktree.BranchReviewRecord) bool {
	return len(active) > len(prior) && (len(prior) == 0 || reflect.DeepEqual(active[:len(prior)], prior))
}

// VerifiedDelivery binds the review to the caller's original branch instance.
// Child branches are gated when they are merged into their parent.
func VerifiedDelivery(repo string, state *State, branch worktree.BranchInstanceSnapshot, verifiedSHA string) (*worktree.BranchReviewRecord, error) {
	verified, err := vocab.ParseCommitOID(verifiedSHA, "delivery")
	if err != nil {
		return nil, err
	}
	target, err := ChildRef(string(branch.TargetRef))
	if err != nil {
		return nil, err
	}
	unlock, err := state.Locks().PolicyLock()
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := RequireClear(state, target, "delivery", nil); err != nil {
		return nil, err
	}
	if _, err := RequireActiveBranch(state, target, nil, nil); err != nil {
		return nil, err
	}
	active, err := unsealedBranch(repo, state, target, true)
	if err != nil {
		return nil, err
	}
	if !sameDeliveryInstance(active, branch) {
		return nil, vocab.NewError("delivery", "BRANCH_INSTANCE_MISMATCH", target)
	}
	tip, err := RefOID(repo, target)
	if err != nil {
		return nil, err
	}
	if tip != string(verified) {
		return nil, vocab.NewError("delivery", "CHILD_SHA_MISMATCH", target)
	}
	checkout, err := CleanChildCheckout(repo, state, target, tip)
	if err != nil {
		return nil, err
	}
	if checkout == "" {
		return nil, vocab.NewError("delivery", "CHILD_WORKTREE_REQUIRED", target)
	}
	if active.Contract.BaseRef != vocab.MainRef {
		return nil, nil
	}
	if !hasNextReview(branch.Reviews, active.Reviews) {
		return nil, vocab.NewError("delivery", "NEW_REVIEW_REQUIRED", target)
	}
	base, err := RefOID(repo, active.Contract.BaseRef)
	if err != nil {
		return nil, err
	}
	return requireDeliveryReview(repo, active, tip, base)
}
