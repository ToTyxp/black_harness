package worktree_occ

import (
	"crypto/sha256"
	"fmt"
	"os"

	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func planSHA256(plan *string) *string {
	if plan == nil {
		return nil
	}
	data, err := os.ReadFile(*plan)
	if err != nil {
		return nil
	}
	sum := fmt.Sprintf("%x", sha256.Sum256(data))
	return &sum
}

func PlanMatches(plan *string, record worktree.BranchReviewRecord) bool {
	if plan == nil || *plan == "" {
		return true
	}
	hash := planSHA256(plan)
	return hash != nil && record.PlanSHA256 != nil && *record.PlanSHA256 == *hash
}

func ReviewStatus(repo string, b worktree.BranchInstanceSnapshot, headSHA, baseSHA string) (string, error) {
	if b.Contract.BaseRef != vocab.MainRef || len(b.Reviews) == 0 {
		return "UNREVIEWED", nil
	}
	last := b.Reviews[len(b.Reviews)-1]
	if last.ContractVersion != b.ContractVersion {
		return "CONTRACT_CHANGED", nil
	}
	if string(last.ReviewedSHA) != headSHA {
		return "HEAD_ADVANCED", nil
	}
	if last.MergedChildCount != len(b.MergedChildren) || !PlanMatches(b.Contract.Plan, last) || !review.HasFrozenObjectiveEvidence(b.Contract, last, b.Reviews, false) {
		return "UNREVIEWED", nil
	}
	if baseSHA == "" || string(last.MainBaseSHA) != baseSHA {
		return "MAIN_DRIFTED", nil
	}
	ok, err := Ancestor(repo, baseSHA, headSHA)
	if err != nil {
		return "", err
	}
	if !ok {
		return "MAIN_DRIFTED", nil
	}
	return "FRESH", nil
}

func alignedReview(b worktree.BranchInstanceSnapshot, last *worktree.BranchReviewRecord) bool {
	return last != nil && last.ContractVersion == b.ContractVersion && last.Verdict == "PASS" && last.IntentAligned &&
		review.HasFrozenObjectiveEvidence(b.Contract, *last, b.Reviews, false) && string(last.BaseRef) == b.Contract.BaseRef &&
		(b.Contract.Plan == nil || *b.Contract.Plan == "" || last.PlanSHA256 != nil && *last.PlanSHA256 != "")
}
