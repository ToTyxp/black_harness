package integration

import (
	"errors"
	"testing"

	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type fixedReviewPort struct {
	branch  snapshot.BranchInstanceSnapshot
	missing error
}

func (p fixedReviewPort) RunReview(req review.ReviewRequest) (review.ReviewOutcome, error) {
	if req.Branch != string(p.branch.TargetRef) {
		return review.ReviewOutcome{}, p.missing
	}
	return review.NewReviewOutcome(map[string]any{"base_ref": p.branch.Contract.BaseRef, "branch": req.Branch}, 0), nil
}

func TestReviewPortHandoff(t *testing.T) {
	ref, err := vocab.ParseBranchRef("refs/heads/demo", true, "branch")
	if err != nil {
		t.Fatal(err)
	}
	missing := errors.New("missing branch")
	var port review.ReviewPort = fixedReviewPort{snapshot.NewBranchInstanceSnapshot(ref, "i"), missing}
	req := review.NewReviewRequest("/repo", string(ref))
	out, err := port.RunReview(req)
	if err != nil || out.ExitCode != 0 || out.ToDict()["base_ref"] != vocab.MainRef || out.ToDict()["branch"] != req.Branch {
		t.Fatal(out, err)
	}
	req.Branch = "other"
	if _, err := port.RunReview(req); !errors.Is(err, missing) {
		t.Fatalf("lost error: %v", err)
	}
}
