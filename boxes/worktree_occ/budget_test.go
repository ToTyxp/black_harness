package worktree_occ_test

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"strings"
	"testing"

	occ "bbx-go/boxes/worktree_occ"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func budgetPtr[T any](v T) *T { return &v }

func requireBudgetError(t *testing.T, err error, code string) {
	t.Helper()
	var e *vocab.BbxError
	if !errors.As(err, &e) || e.Phase != "budget" || e.Code != code || code == "BUDGET_REJECTED" && e.ExitCode != 2 {
		t.Fatalf("expected budget/%s, got %+v", code, e)
	}
}

func TestOCCBudgetContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Model         string
			Deterministic bool
			Requested     int
			Used          int `json:"attempts_used"`
			Want          runner.BudgetEnvelope
			Error         string
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_budget.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) != 3 {
		t.Fatal("missing budget baseline")
	}
	contract := worktree.BranchContract{FrozenModel: budgetPtr("fixed"), MaxEffort: budgetPtr("medium"), MaxAttempts: budgetPtr(vocab.IntegerOf(3)), MaxParallel: budgetPtr(vocab.IntegerOf(2))}
	limits := map[string]any{"frozen_model": "fixed", "max_effort": "medium", "max_attempts": 3, "max_parallel": 2, "deadline_ts": nil}
	run := map[string]any{"branch_contract": limits, "instance_id": "I", "run_id": "R", "target_ref": "refs/heads/test"}
	for _, tc := range f.Cases {
		item := map[string]any{"attempts_used": tc.Used, "generation": 4, "slice_id": "S", "rounds": []any{map[string]any{}}}
		got, err := occ.Envelope(run, item, &tc.Model, contract.MaxEffort, vocab.IntegerOf(tc.Requested), contract, tc.Deterministic)
		if tc.Error != "" {
			requireBudgetError(t, err, tc.Error)
		} else if err != nil || !reflect.DeepEqual(got, tc.Want) {
			t.Fatalf("got %+v %v, want %+v", got, err, tc.Want)
		}
		if item["attempts_used"] != tc.Used {
			t.Fatal("envelope construction charged an attempt")
		}
	}
}

func TestOCCBudgetHandoff(t *testing.T) {
	model := "fixed"
	deadline := float64(1 << 40)
	contract := worktree.BranchContract{FrozenModel: &model, DeadlineTS: &deadline}
	run := map[string]any{"branch_contract": map[string]any{"frozen_model": model, "deadline_ts": deadline}, "instance_id": "I", "run_id": "R"}
	item := map[string]any{"rounds": []any{}, "slice_id": "S", "generation": 1}
	got, err := occ.Envelope(run, item, nil, nil, vocab.IntegerOf(1), contract, false)
	if err != nil {
		t.Fatal(err)
	}
	model = "changed"
	deadline = 1
	if *got.FrozenModel != "fixed" || *got.DeadlineTS != 1<<40 {
		t.Fatalf("issued budget changed: %+v", got)
	}
}

func TestOCCBudgetPreflight(t *testing.T) {
	levels := modelpolicy.Default().Roles["worker"].AllowedEfforts
	minimum, maximum := levels[0], levels[len(levels)-1]
	c := worktree.BranchContract{MaxEffort: &minimum, MaxAttempts: budgetPtr(vocab.IntegerOf(2)), FrozenModel: budgetPtr("fixed")}
	for _, effort := range []*string{nil, budgetPtr(strings.ToUpper(minimum))} {
		if err := occ.CheckBudget(c, nil, effort, vocab.IntegerOf(1)); err != nil {
			t.Fatal(err)
		}
	}
	for _, err := range []error{
		occ.CheckBudget(c, budgetPtr(""), nil, vocab.IntegerOf(1)), occ.CheckBudget(c, nil, budgetPtr("invalid"), vocab.IntegerOf(1)),
		occ.CheckBudget(c, nil, nil, vocab.IntegerOf(0)), occ.CheckBudget(c, nil, nil, vocab.IntegerOf(3)), occ.CheckBudget(c, budgetPtr("other"), nil, vocab.IntegerOf(1)),
		occ.CheckBudget(c, nil, &maximum, vocab.IntegerOf(1)),
		occ.CheckBudget(worktree.BranchContract{DeadlineTS: budgetPtr(1.0)}, nil, nil, vocab.IntegerOf(1)),
	} {
		requireBudgetError(t, err, "BUDGET_REJECTED")
	}
}

func TestOCCDispatchBounds(t *testing.T) {
	limits := map[string]any{}
	run := map[string]any{"branch_contract": limits, "target_ref": "test", "instance_id": "I", "run_id": "R"}
	item := map[string]any{"attempts_used": 2, "rounds": []any{}, "generation": 2, "slice_id": "S"}
	c := worktree.BranchContract{}
	got, err := occ.Envelope(run, item, nil, nil, vocab.IntegerOf(2), c, false)
	if err != nil || got.MaxParallel != worktree.F3MaxParallelSlots || got.MaxAttempts != vocab.IntegerOf(2) ||
		got.MaxEffort != modelpolicy.AutoEscalateMaxEffort() || got.AttemptID != "I:R:S:2:1" {
		t.Fatalf("unexpected default envelope %+v %v", got, err)
	}
	c.MaxAttempts = budgetPtr(vocab.IntegerOf(2))
	_, _, err = occ.CheckDispatch(run, item, c, false, nil, nil)
	requireBudgetError(t, err, "BRANCH_BUDGET_CHANGED")
	limits["max_attempts"] = 2
	_, _, err = occ.CheckDispatch(run, item, c, false, nil, nil)
	requireBudgetError(t, err, "BUDGET_ATTEMPTS_EXHAUSTED")
	levels := modelpolicy.Default().Roles["worker"].AllowedEfforts
	c.MaxEffort = &levels[0]
	limits["max_effort"] = levels[0]
	_, _, err = occ.CheckDispatch(run, item, c, true, nil, &levels[len(levels)-1])
	requireBudgetError(t, err, "BUDGET_EFFORT_EXCEEDED")
	c.DeadlineTS = budgetPtr(1.0)
	limits["deadline_ts"] = 1
	_, _, err = occ.CheckDispatch(run, item, c, true, nil, nil)
	requireBudgetError(t, err, "BUDGET_DEADLINE_EXCEEDED")
}

// Original _budget.envelope keeps the request for deterministic replay;
// worker reservations subtract previously charged attempts without rounding.
func TestOCCExactBudgetRemainders(t *testing.T) {
	for _, tc := range []struct {
		limit     string
		used      int
		remaining string
	}{
		{"9223372036854775808", 1, "9223372036854775807"},
		{"9223372036854775808", 9223372036854775807, "1"},
		{"1" + strings.Repeat("0", 309), 1, strings.Repeat("9", 309)},
	} {
		limit, err := vocab.ParseInteger(tc.limit)
		if err != nil {
			t.Fatal(err)
		}
		contract := worktree.BranchContract{MaxAttempts: &limit, MaxParallel: &limit}
		limits := map[string]any{"max_attempts": json.Number(tc.limit), "max_parallel": json.Number(tc.limit)}
		run := map[string]any{"branch_contract": limits, "target_ref": "refs/heads/feat/topic", "instance_id": "I", "run_id": "R"}
		item := map[string]any{"slice_id": "s", "generation": 1, "rounds": []any{}, "attempts_used": tc.used}
		for _, deterministic := range []bool{false, true} {
			got, err := occ.Envelope(run, item, nil, nil, limit, contract, deterministic)
			want := tc.remaining
			if deterministic {
				want = tc.limit
			}
			if err != nil || got.MaxAttempts.String() != want || got.MaxParallel != worktree.F3MaxParallelSlots || item["attempts_used"] != tc.used {
				t.Fatalf("deterministic=%v got %+v %v, want %s", deterministic, got, err, want)
			}
		}
		if err := occ.CheckBudget(contract, nil, nil, limit); err != nil {
			t.Fatal(err)
		}
		greater, err := vocab.ParseInteger(tc.limit + "0")
		if err != nil {
			t.Fatal(err)
		}
		requireBudgetError(t, occ.CheckBudget(contract, nil, nil, greater), "BUDGET_REJECTED")
		limits["max_parallel"] = json.Number(greater.String())
		_, _, err = occ.CheckDispatch(run, item, contract, false, nil, nil)
		requireBudgetError(t, err, "BRANCH_BUDGET_CHANGED")
	}
}

func TestOCCInvalidSlotLimit(t *testing.T) {
	invalid, err := vocab.ParseInteger("-9223372036854775809")
	if err != nil {
		t.Fatal(err)
	}
	contract := worktree.BranchContract{MaxParallel: &invalid}
	run := map[string]any{"branch_contract": map[string]any{"max_parallel": json.Number(invalid.String())}}
	_, err = occ.Envelope(run, nil, nil, nil, vocab.IntegerOf(1), contract, false)
	requireBudgetError(t, err, "BUDGET_REJECTED")
}
