package worktree_occ

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCAttemptsContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_attempts.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 1 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing state fixture")
	}
	for _, raw := range cases {
		tc := raw.(map[string]any)
		attempt := tc["attempt"].(map[string]any)
		keys, err := Authorizations(attempt)
		if err != nil || len(keys) != 5 {
			t.Fatalf("authorizations %v %v", keys, err)
		}
		for i, k := range keys {
			if k != tc["authorizations"].([]any)[i] {
				t.Fatalf("order %v", keys)
			}
		}
		item := map[string]any{"attempts_used": 1}
		for range 2 {
			UpdateUsage(item, attempt)
		}
		states := AllAttemptStates(attempt)
		if item["attempts_used"] != tc["used"] || attempt["attempt_state"] != tc["state"] || states["third"] != "unknown" || states["ticket:ctx2"] != "unknown" {
			t.Fatalf("usage %+v, %+v", item, attempt)
		}
	}
	var keys []string
	var receipts []string
	events := &worktree.WorkerEvents{
		Preflight: func(repo, key string) (string, error) { keys = append(keys, key); return "ok", nil },
		Finish: func(repo string, turn runner.TurnResult, started float64, key *string) (string, error) {
			if repo != "repo" || started <= 0 {
				t.Fatal("missing event identity")
			}
			receipts = append(receipts, *key+"="+turn.Reason)
			return "recorded", nil
		},
	}
	saves := 0
	quota, attempt := attemptBudget(t, func() error { saves++; return nil }, events, false)
	var port worktree.WorkerBudgetPort = quota
	first, err := port.ReserveAttempt(nil)
	if err != nil || first != "test:1" {
		t.Fatalf("first: %s, %v", first, err)
	}
	if _, err := port.ReserveAttempt(nil); err == nil {
		t.Fatal("unlinked retry")
	}
	second, err := port.ReserveAttempt(&first)
	if err != nil || second != "test:1:2" {
		t.Fatalf("retry: %s, %v", second, err)
	}
	if _, err := port.ReserveAttempt(&second); err == nil {
		t.Fatal("exceeded budget")
	}
	if err := port.ConfirmStart(first); err == nil {
		t.Fatal("confirmed previous attempt")
	}
	result, err := port.Settle(runner.TurnResult{ExitCode: 75, Reason: "NO_COMMITS"})
	if err != nil || result.PreflightEventID == nil || *result.PreflightEventID != "recorded" ||
		!slices.Equal(keys, []string{"test:1", "test:1:2"}) || !slices.Equal(receipts, []string{"test:1=tier_retry", "test:1:2=NO_COMMITS"}) || saves != 2 ||
		!slices.Equal(result.Metrics["started_attempt_ids"].([]string), keys) ||
		!slices.Equal(result.Metrics["authorized_attempt_ids"].([]string), keys) || len(result.Metrics["unknown_attempt_ids"].([]string)) != 0 ||
		Charged(attempt) != 2 {
		t.Fatalf("settlement: %+v %v %+v %v", result, err, attempt, receipts)
	}
	if err := port.ConfirmStart(second); err == nil {
		t.Fatal("closed budget")
	}
}

func attemptBudget(t *testing.T, save func() error, events *worktree.WorkerEvents, preflight bool) (*WorkerBudget, map[string]any) {
	t.Helper()
	item := map[string]any{"generation": 1, "attempts_used": 2}
	attempt := map[string]any{"dispatch_kind": "worker", "preflight_reserved": preflight}
	budget := runner.BudgetEnvelope{AttemptID: "test:1", MaxAttempts: vocab.IntegerOf(2), MaxParallel: 1, MaxEffort: "medium"}
	if err := PrepareBudget(item, attempt, budget); err != nil {
		t.Fatal(err)
	}
	q, err := NewWorkerBudget("repo", attempt, save, events)
	if err != nil || attempt["attempt_no"] != 3 || attempt["generation"] != 1 || attempt["attempt_state"] != "pending" {
		t.Fatalf("prepare %+v %v", attempt, err)
	}
	return q, attempt
}

func TestAttemptStateRecovery(t *testing.T) {
	item := map[string]any{"attempts_used": 5}
	UpdateUsage(item, map[string]any{"dispatch_kind": "reverify"})
	if item["attempts_used"] != 5 {
		t.Fatal("reverify charged")
	}
	quota, attempt := attemptBudget(t, func() error { return nil }, nil, false)
	UpdateUsage(item, attempt)
	if attempt["attempt_state"] != "rejected" || item["attempts_used"] != 2 {
		t.Fatal(attempt)
	}
	key, err := quota.ReserveAttempt(nil)
	if err != nil {
		t.Fatal(err)
	}
	UpdateUsage(item, attempt)
	if attempt["attempt_state"] != "reserved" || item["attempts_used"] != 3 {
		t.Fatal(attempt)
	}
	if err := quota.ConfirmStart(key); err != nil {
		t.Fatal(err)
	}
	if AllAttemptStates(attempt)[key] != "started" {
		t.Fatal("missing start")
	}
	for _, tc := range []struct {
		turn runner.TurnResult
		want string
	}{
		{runner.TurnResult{OK: true, Metrics: map[string]any{"turn_started": false}}, "unused"},
		{runner.TurnResult{StartedAttemptIDs: []string{"test:1"}}, "started"},
		{runner.TurnResult{StopUnconfirmed: true}, "unknown"},
	} {
		q, row := attemptBudget(t, func() error { return nil }, nil, false)
		if _, err := q.ReserveAttempt(nil); err != nil {
			t.Fatal(err)
		}
		settled, err := q.Settle(tc.turn)
		if err != nil || AllAttemptStates(row)["test:1"] != tc.want {
			t.Fatalf("expected %s, %+v, %v", tc.want, row, err)
		}
		if tc.want == "unknown" && !slices.Equal(settled.Metrics["unknown_attempt_ids"].([]string), []string{"test:1"}) {
			t.Fatal("unknown ID missing")
		}
	}
}

func TestAttemptSaveAndReceiptFailures(t *testing.T) {
	for _, rollbackErr := range []error{nil, os.ErrPermission} {
		count := 0
		q, row := attemptBudget(t, func() error {
			count++
			if count == 1 {
				return os.ErrInvalid
			}
			return rollbackErr
		}, nil, false)
		key, err := q.ReserveAttempt(nil)
		if key != "" || !errors.Is(err, os.ErrInvalid) || rollbackErr != nil && !errors.Is(err, rollbackErr) || count != 2 || Charged(row) != 0 {
			t.Fatalf("save error: %v %+v", err, row)
		}
		if _, err = q.ReserveAttempt(nil); err == nil {
			t.Fatal("failed budget reopened")
		}
	}
	count := 0
	q, _ := attemptBudget(t, func() error {
		count++
		if count > 1 {
			return os.ErrPermission
		}
		return nil
	}, nil, false)
	key, err := q.ReserveAttempt(nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := q.ConfirmStart(key); !errors.Is(err, os.ErrPermission) {
		t.Fatalf("confirmation: %v", err)
	}
	got, err := q.Settle(runner.TurnResult{OK: true})
	if err != nil || got.OK || !got.StartUnknown || got.Reason != "BUDGET_WRITE_FAILED" || got.Phase != "budget" {
		t.Fatalf("failed confirmation: %+v %v", got, err)
	}
	events := &worktree.WorkerEvents{
		Preflight: func(string, string) (string, error) { return "", nil },
		Finish:    func(string, runner.TurnResult, float64, *string) (string, error) { return "", os.ErrClosed },
	}
	q, _ = attemptBudget(t, func() error { return nil }, events, false)
	var domain *vocab.BbxError
	if _, err = q.ReserveAttempt(nil); !errors.As(err, &domain) || domain.Code != "LEDGER_WRITE_FAILED" {
		t.Fatalf("preflight: %v", err)
	}
	q, _ = attemptBudget(t, func() error { return nil }, events, true)
	if _, err = q.Settle(runner.TurnResult{}); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("reserved event not settled: %v", err)
	}
	q, _ = attemptBudget(t, func() error { return nil }, events, true)
	key, err = q.ReserveAttempt(nil)
	if err != nil {
		t.Fatal(err)
	}
	events.Preflight = func(string, string) (string, error) { return "reserved", nil }
	if _, err = q.ReserveAttempt(&key); err != nil {
		t.Fatal(err)
	}
	if _, err = q.Settle(runner.TurnResult{}); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("tier event not settled: %v", err)
	}
}

func TestMalformedAttempt(t *testing.T) {
	invalid := math.Inf(1)
	if err := PrepareBudget(nil, nil, runner.BudgetEnvelope{DeadlineTS: &invalid}); err == nil {
		t.Fatal("non-finite budget")
	}
	bad := map[string]any{"budget": map[string]any{"max_attempts": "wrong"}}
	if _, err := NewWorkerBudget("", bad, nil, nil); err == nil {
		t.Fatal("malformed record")
	}
	bad = map[string]any{"budget": map[string]any{"max_attempts": 1, "attempt_id": ""}, "attempt_states": map[string]any{"bad": "started"}}
	if _, err := NewWorkerBudget("", bad, nil, nil); err == nil {
		t.Fatal("malformed stored identity")
	}
	bad["attempt_states"] = map[string]any{}
	q, err := NewWorkerBudget("", bad, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = q.ReserveAttempt(nil); err == nil {
		t.Fatal("malformed new identity")
	}
}

func TestOCCReservationRoundTrip(t *testing.T) {
	for _, decimal := range []string{"1", "9223372036854775808", "1" + strings.Repeat("0", 309)} {
		value, err := vocab.ParseInteger(decimal)
		leaseOK(t, err)
		budget := runner.BudgetEnvelope{AttemptID: "worker", MaxAttempts: value, MaxParallel: 1, MaxEffort: "medium"}
		attempt := map[string]any{"dispatch_kind": "worker"}
		leaseOK(t, PrepareBudget(map[string]any{"generation": 1, "attempts_used": 0}, attempt, budget))
		var want any = json.Number(decimal)
		if decimal == "1" {
			want = 1
		}
		if raw := leaseObject(attempt["budget"])["max_attempts"]; raw != want {
			t.Fatalf("wire budget %T %v, want %T %v", raw, raw, want, want)
		}
		saves := 0
		quota, err := NewWorkerBudget("", attempt, func() error { saves++; return nil }, nil)
		leaseOK(t, err)
		if quota.budget.MaxAttempts != value {
			t.Fatal("lost budget", quota.budget)
		}
		// Reserve metadata once. No worker call is issued by this test.
		key, err := quota.ReserveAttempt(nil)
		if err != nil || key != "worker" || saves != 1 || len(quota.order) != 1 {
			t.Fatal(key, err, saves)
		}
	}
}
