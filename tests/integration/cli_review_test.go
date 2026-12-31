package integration

import (
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/primitives/jsonstrict"
)

type failingReviewGate struct{ t *testing.T }

func (p failingReviewGate) RunReview(req review.ReviewRequest) (review.ReviewOutcome, error) {
	if req.Branch != "feat/demo" || req.MultiAgent == nil || *req.MultiAgent || len(req.Protect) != 1 || req.Protect[0] != "docs/**" {
		p.t.Fatalf("lost parsed review options: %+v", req)
	}
	return review.NewReviewOutcome(map[string]any{"ok": false, "instance_id": "i", "reason": "REVIEW_GATE_FAILED", "gate_result": map[string]any{"reason": "FAILED", "exit_code": 3}}, 3), nil
}

func TestCLIReviewEvidence(t *testing.T) {
	parsed, err := grammar.Parse([]string{"bbx", "review", "/repo", "--branch=feat/demo", "--no-multi-agent", `--protect=["docs/**"]`})
	if err != nil {
		t.Fatal(err)
	}
	args, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	rt := &container.RuntimeContainer{Ledger: ledger.New(t.TempDir()), Review: failingReviewGate{t}}
	data, code, err := cli.HandleReview(rt, args)
	if err != nil || code != 3 {
		t.Fatalf("review exit %d: %v", code, err)
	}
	frame, err := receipt.EncodeCLIReceipt(data, "mcp", "review")
	if err != nil {
		t.Fatal(err)
	}
	value, err := jsonstrict.Decode(frame)
	if err != nil {
		t.Fatal(err)
	}
	public := value.(map[string]any)
	if public["preflight_event_id"] == nil || public["gate_result"].(map[string]any)["reason"] != "FAILED" {
		t.Fatalf("lost evidence: %s", frame)
	}
	result, err := rt.Ledger.SummarizeRecent("/repo", 1)
	if err != nil || result.AnomalyCount != 1 || len(result.RecentAnomalies) != 1 || result.RecentAnomalies[0]["action"] != "verify_failed" {
		t.Fatalf("review log: %+v %v", result, err)
	}
}
