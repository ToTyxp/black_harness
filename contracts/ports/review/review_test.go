package review_test

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestReviewPortContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/reviewport.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Record      snapshot.BranchReviewRecord
			History     []snapshot.BranchReviewRecord
			PassingRoot bool `json:"passing_root"`
			Accepted    bool
		}
		OK, Bad, Request, Envelope, Outcome map[string]any
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	contract := snapshot.DefaultBranchContract()
	for i, tc := range fixture.Cases {
		if got := review.HasFrozenObjectiveEvidence(contract, tc.Record, tc.History, tc.PassingRoot); got != tc.Accepted {
			t.Errorf("case %d evidence=%v, want %v", i, got, tc.Accepted)
		}
	}
	check := func(value any, want map[string]any) {
		t.Helper()
		b, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		var got map[string]any
		if err = json.Unmarshal(b, &got); err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("wire %s, %v, want %v", b, err, want)
		}
	}
	check(review.NewReviewRequest("/r", "b"), fixture.Request)
	rows := []map[string]any{{"text": "ok"}}
	ok := review.NewReviewPreflightResult(true, map[string]any{"ok": false, "exit_code": 2, "reason": "stale", "rows": rows}, 0, nil)
	rows[0]["text"] = "updated"
	check(ok.ToDict(), fixture.OK)
	bad := review.NewReviewPreflightResult(false, map[string]any{"ok": true, "exit_code": 0, "reason": "bad"}, 2, nil)
	check(bad.ToDict(), fixture.Bad)
	goal := []string{"g"}
	envelope := review.NewReviewEnvelope("trunk_final", "b", "head", vocab.MainRef, "base", "stat", false, ok, map[string]any{"goal": goal}, map[string]any{"paths": []any{"scope"}}, true)
	goal[0] = "changed"
	envelope.Scope()["paths"].([]any)[0] = "changed"
	check(envelope.ToDict(), fixture.Envelope)
	items := []any{map[string]any{"message": "verified"}}
	outcome := review.NewReviewOutcome(map[string]any{"verdict": "PASS", "items": items}, 0)
	items[0] = nil
	outcome.Receipt()["items"].([]any)[0] = nil
	check(outcome.ToDict(), fixture.Outcome)
}

func TestReviewFreeze(t *testing.T) {
	reason := "failed"
	checks := review.NewReviewPreflightResult(false, map[string]any{"extra": nil, "list": []string(nil)}, 3, &reason)
	reason = "changed"
	env := review.NewReviewEnvelope("trunk_final", "b", "h", vocab.MainRef, "base", "stat", false, checks, nil, nil, false)
	*checks.Reason = "updated"
	got := env.PreflightChecks.ToDict()
	want := map[string]any{"extra": nil, "list": []string(nil), "ok": false, "reason": "failed", "exit_code": 3}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("detached checks %v, want %v", got, want)
	}
}

func TestReviewHistoryDrift(t *testing.T) {
	base, mode := "trunk_final", "incremental"
	root := snapshot.BranchReviewRecord{Round: 1, ReviewedSHA: "a", IntentAligned: true, FrozenObjectiveReviewed: true, ReviewMode: &base, Verdict: "PASS", BaseRef: vocab.MainRef}
	next := root
	next.Round = 2
	next.ReviewMode = &mode
	next.PriorReviewedSHA = &root.ReviewedSHA
	branch := snapshot.DefaultBranchContract()
	check := func(prev, current snapshot.BranchReviewRecord, want bool) {
		t.Helper()
		history := []snapshot.BranchReviewRecord{prev, current}
		if got := review.HasFrozenObjectiveEvidence(branch, current, history, false); got != want {
			t.Fatalf("inheritance %+v -> %+v = %v, want %v", prev, current, got, want)
		}
	}
	check(root, next, true)
	for _, mutate := range []func(*snapshot.BranchReviewRecord){
		func(p *snapshot.BranchReviewRecord) { p.Round++ },
		func(p *snapshot.BranchReviewRecord) { p.ReviewedSHA = "different" },
		func(p *snapshot.BranchReviewRecord) { p.BaseRef = "refs/heads/other" },
		func(p *snapshot.BranchReviewRecord) { p.IntentAligned = false },
		func(p *snapshot.BranchReviewRecord) { p.ContractVersion++ },
		func(p *snapshot.BranchReviewRecord) { p.PlanSHA256 = &base },
		func(p *snapshot.BranchReviewRecord) { p.MergedChildCount++ },
		func(p *snapshot.BranchReviewRecord) { p.GateOnlyRefresh = true },
		func(p *snapshot.BranchReviewRecord) { p.ReviewMode = nil },
	} {
		prev := root
		mutate(&prev)
		check(prev, next, false)
	}
	short := next
	short.Round = 3
	check(root, short, false)
	short = next
	short.PriorReviewedSHA = nil
	check(root, short, false)
	short = next
	short.FrozenObjectiveReviewed = false
	check(root, short, false)
	bad := root
	bad.Verdict = "ISSUES_FOUND"
	next.GateOnlyRefresh = true
	check(bad, next, false)
	next.IntentAligned = false
	check(root, next, false)
	branch.BaseRef = "refs/heads/feature"
	check(root, root, false)
}
