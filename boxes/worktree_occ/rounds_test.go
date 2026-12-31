package worktree_occ_test

import (
	"errors"
	"testing"

	occ "bbx-go/boxes/worktree_occ"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

// No dispatch, budget charge or new attempt may precede lease validation.
func TestOCCRoundsContract(t *testing.T) {
	fixture, err := occ.ReadJSON("../../tests/fixtures/occ_rounds.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 1 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing rounds fixture")
	}
	state := occ.NewState(t.TempDir(), t.TempDir())
	rounds := occ.NewSliceRounds(func(runner.TurnRequest) (runner.TurnResult, error) {
		t.Fatal("invalid request reached worker")
		return runner.TurnResult{}, nil
	}, nil, nil, t.TempDir(), nil)
	req := occ.RoundRequest{State: state, RunID: "R", SID: "S"}
	for _, raw := range cases {
		tc := raw.(map[string]any)
		req.MaxAttempts = vocab.IntegerOf(tc["max_attempts"].(int))
		got, err := rounds.Run(req)
		var domain *vocab.BbxError
		if got != nil || !errors.As(err, &domain) || domain.Code != tc["code"] || domain.Message != tc["message"] {
			t.Fatalf("bad request: %+v %v", got, err)
		}
	}
	req.MaxAttempts = vocab.IntegerOf(1)
	stale := "stale"
	req.LeaseID = &stale
	item := map[string]any{"slice_id": "S", "generation": 1, "rounds": []any{}, "attempts_used": 0}
	run := map[string]any{"run_id": "R", "instance_id": "I", "target_ref": "refs/heads/topic", "slices": map[string]any{"S": item}}
	if _, err := occ.SaveRun(state, run); err != nil {
		t.Fatal(err)
	}
	got, err := rounds.Run(req)
	var domain *vocab.BbxError
	if got != nil || !errors.As(err, &domain) || domain.Code != "LEASE_MISMATCH" {
		t.Fatalf("expected lease mismatch, got %v %+v", err, got)
	}
	stored, err := state.Run("R", true)
	if err != nil {
		t.Fatal(err)
	}
	saved := stored["slices"].(map[string]any)["S"].(map[string]any)
	if saved["attempts_used"] != 0 || len(saved["rounds"].([]any)) != 0 {
		t.Fatalf("stale request mutated slice: %+v", saved)
	}
}
