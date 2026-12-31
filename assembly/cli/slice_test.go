package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type sliceRecord = map[string]any

func sliceFixture(t *testing.T, id string) sliceRecord {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + id + ".json")
	if err != nil {
		t.Fatal(err)
	}
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	return raw.(sliceRecord)
}
func sliceArgs(t *testing.T, cmd string, options ...string) grammar.Namespace {
	t.Helper()
	parsed, err := grammar.Parse(append([]string{"bbx", cmd, ".", "batch", "one"}, options...))
	if err != nil {
		t.Fatal(err)
	}
	ns, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	return ns
}
func assertSliceError(t *testing.T, err error, phase, code string) {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Phase != phase || failure.Code != code || failure.ExitCode != 2 {
		t.Fatalf("want %s/%s, got %v", phase, code, err)
	}
}

type sliceExecution struct {
	worktree.WorktreeOccPort
	calls                              []string
	contract                           any
	result                             sliceRecord
	statusErr, budgetErr, executionErr error
	repo, runID, sliceID               string
	options                            worktree.RunSliceOptions
	retry                              worktree.ReverifySliceOptions
	budget                             worktree.BranchContract
	attempts                           vocab.Integer
}

func (s *sliceExecution) Status(repo string, options worktree.StatusOptions) (sliceRecord, error) {
	s.calls = append(s.calls, "status")
	if options.RunID == nil || *options.RunID != "batch" || options.SliceID != nil || repo == "" {
		return nil, errors.New("wrong status identity")
	}
	return sliceRecord{"run": sliceRecord{"branch_contract": s.contract}}, s.statusErr
}
func (s *sliceExecution) CheckBudget(c worktree.BranchContract, model, effort *string, attempts vocab.Integer) error {
	s.calls = append(s.calls, "budget")
	s.budget, s.attempts = c, attempts
	return s.budgetErr
}
func (s *sliceExecution) RunSlice(repo, runID, sliceID string, options worktree.RunSliceOptions) (sliceRecord, error) {
	s.calls = append(s.calls, "run")
	s.repo, s.runID, s.sliceID, s.options = repo, runID, sliceID, options
	return s.result, s.executionErr
}
func (s *sliceExecution) ReverifySlice(repo, runID, sliceID string, options worktree.ReverifySliceOptions) (sliceRecord, error) {
	s.calls = append(s.calls, "reverify")
	s.repo, s.runID, s.sliceID, s.retry = repo, runID, sliceID, options
	return s.result, s.executionErr
}

func TestSliceRunContract(t *testing.T) {
	fixture := sliceFixture(t, "slicerun")
	for _, value := range fixture["numbers"].([]any) {
		pair := value.([]any)
		got, err := ParseExpectRound(pair[0])
		if err != nil || roundJSONValue(t, got) != pair[1] {
			t.Errorf("parse %v -> %v %v", pair, got, err)
		}
	}
	for _, raw := range []string{" ", "r", "R1", "+1", "-1", "r 1", "1_2", "１２", strings.Repeat("1", vocab.MaxIntegerDigits+1)} {
		_, err := ParseExpectRound(raw)
		assertSliceError(t, err, "cli", "INVALID_EXPECT_ROUND")
	}
	args := sliceArgs(t, "run", "--expect-round", " r02 ", "--model", "frozen", "--effort", "high", "--auto-stage", "--continue", "--max-attempts", "2", "--note", "brief", "--findings", `[{"title":"a"}]`, "--rebase-target")
	for _, sample := range fixture["cases"].([]any) {
		row := sample.(sliceRecord)
		port := &sliceExecution{result: row["result"].(sliceRecord), contract: sliceRecord{"max_attempts": 3}}
		before := maps.Clone(port.result)
		payload, code, err := HandleRun(&container.RuntimeContainer{OCC: port}, args)
		if err != nil || code != row["exit"] || !reflect.DeepEqual(payload, row["receipt"]) {
			t.Fatalf("run %v %d: %v, expected %v", payload, code, err, row)
		}
		if !reflect.DeepEqual(port.result, before) {
			t.Fatal("mutated OCC evidence")
		}
		opt := port.options
		actual := sliceRecord{"model": *opt.Model, "effort": *opt.Effort, "auto_stage": opt.AutoStage, "continue_turn": opt.ContinueTurn, "note": opt.Note, "findings": *opt.Findings, "expect_round": roundJSONValue(t, opt.ExpectRound), "max_attempts": jsonstrict.WireInteger(*opt.MaxAttempts), "fresh_session": opt.FreshSession, "rebase_target": opt.RebaseTarget}
		if !reflect.DeepEqual(actual, row["options"]) {
			t.Errorf("options %v, want %v", actual, row["options"])
		}
	}
	retry := sliceArgs(t, "reverify", "--expect-round", " r02 ", "--auto-stage", "--note", "brief")
	for _, sample := range fixture["reverify"].([]any) {
		row := sample.(sliceRecord)
		port := &sliceExecution{result: row["result"].(sliceRecord)}
		payload, code, err := HandleReverify(&container.RuntimeContainer{OCC: port}, retry)
		if err != nil || code != row["exit"] || !reflect.DeepEqual(payload, row["receipt"]) {
			t.Fatalf("reverify %v %d: %v", payload, code, err)
		}
		opt := port.retry
		if !slices.Equal(port.calls, []string{"reverify"}) || !reflect.DeepEqual(row["options"], sliceRecord{"auto_stage": opt.AutoStage, "note": opt.Note, "expect_round": roundJSONValue(t, opt.ExpectRound)}) {
			t.Fatalf("unexpected reverify %v %+v", port.calls, opt)
		}
	}
}

func TestSliceRunHandoff(t *testing.T) {
	args := sliceArgs(t, "run", "--fresh-session")
	port := &sliceExecution{contract: sliceRecord{"max_attempts": 2, "goal": "frozen"}, result: sliceRecord{"ok": true}}
	_, status, err := HandleRun(&container.RuntimeContainer{OCC: port}, args)
	if err != nil || status != 0 || !slices.Equal(port.calls, []string{"status", "budget", "run"}) {
		t.Fatalf("calls %v status %d: %v", port.calls, status, err)
	}
	if port.budget.Goal != "frozen" || *port.budget.MaxAttempts != vocab.IntegerOf(2) || port.attempts != vocab.IntegerOf(min(worktree.DefaultSliceMaxAttempts, 2)) || port.attempts != *port.options.MaxAttempts || !port.options.FreshSession || port.options.ExpectRound != nil || port.runID != "batch" || port.sliceID != "one" || port.repo != args.Values["repo"] {
		t.Fatalf("bad run handoff %+v", port)
	}
	for _, tt := range []struct{ key, raw, code string }{{"expect_round", "r-3", "INVALID_EXPECT_ROUND"}, {"max_attempts", "0", "INVALID_ARGUMENTS"}} {
		args := sliceArgs(t, "run")
		args.Values[tt.key] = tt.raw
		_, _, err := HandleRun(nil, args)
		assertSliceError(t, err, "cli", tt.code)
	}
	_, _, err = HandleReverify(nil, sliceArgs(t, "reverify", "--expect-round", "bad"))
	assertSliceError(t, err, "cli", "INVALID_EXPECT_ROUND")
	for _, invalid := range []any{nil, sliceRecord{"unknown": 1}, sliceRecord{"goal": make(chan int)}} {
		_, _, err := HandleRun(&container.RuntimeContainer{OCC: &sliceExecution{contract: invalid}}, args)
		if err == nil {
			t.Fatalf("invalid contract accepted %v", invalid)
		}
	}
	cause := errors.New("port failure")
	for _, s := range []*sliceExecution{{statusErr: cause}, {contract: sliceRecord{}, budgetErr: cause}, {contract: sliceRecord{}, executionErr: cause}} {
		if _, _, err := HandleRun(&container.RuntimeContainer{OCC: s}, args); !errors.Is(err, cause) {
			t.Fatalf("lost error %v", err)
		}
	}
	if _, _, err := HandleReverify(&container.RuntimeContainer{OCC: &sliceExecution{executionErr: cause}}, sliceArgs(t, "reverify")); !errors.Is(err, cause) {
		t.Fatalf("reverify failure %v", err)
	}
}

type sliceAuditLog struct {
	ledger.FactLedgerPort
	events []ledger.FactEventInput
}

func (log *sliceAuditLog) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	log.events = append(log.events, event)
	return "audit-event", nil
}

func TestSliceWorkerAudit(t *testing.T) {
	result := sliceRecord{
		"dispatch_kind": "worker", "lease_id": "l", "ok": false,
		"failure": sliceRecord{"phase": "audit", "code": "GIT_FENCE_DENY"},
		"turn":    sliceRecord{"ok": true, "preflight_event_id": "p"},
	}
	log := &sliceAuditLog{}
	rt := &container.RuntimeContainer{OCC: &sliceExecution{contract: sliceRecord{}, result: result}, Ledger: log}
	receipt, code, err := HandleRun(rt, sliceArgs(t, "run"))
	if err != nil || code != 1 || receipt["preflight_event_id"] != nil || len(log.events) != 1 {
		t.Fatalf("receipt %v code %d err %v, events %+v", receipt, code, err, log.events)
	}
	event := log.events[0]
	if event.Component != "worktree_occ" || event.Action != "verify_failed" || event.AnomalyType != "GIT_FENCE_DENY" || event.CorrelationID == nil || *event.CorrelationID != "l" || event.ExitCode != 1 {
		t.Fatalf("wrong audit event %+v", event)
	}
}

// Use the same numeric representation as the frozen JSON samples.
func roundJSONValue(t *testing.T, n *json.Number) any {
	t.Helper()
	if n == nil {
		return nil
	}
	value, err := jsonstrict.Decode([]byte(n.String()))
	if err != nil {
		t.Fatal(err)
	}
	return value
}

func TestExpectRoundDecimalBoundary(t *testing.T) {
	const large = "9223372036854775808"
	full := strings.Repeat("9", vocab.MaxIntegerDigits)
	for _, tc := range []struct{ raw, want string }{
		{large, large}, {"r000" + large, large}, {"18446744073709551616", "18446744073709551616"},
		{"r" + full, full}, {strings.Repeat("0", vocab.MaxIntegerDigits), "0"},
		{"\x1cr" + strings.Repeat("0", vocab.MaxIntegerDigits-1) + "1\x1f", "1"},
	} {
		n, err := ParseExpectRound(tc.raw)
		if err != nil || n == nil || n.String() != tc.want {
			t.Fatalf("expect %q got %v (%v)", tc.want, n, err)
		}
	}
	over := "r" + strings.Repeat("0", vocab.MaxIntegerDigits) + "1"
	_, err := ParseExpectRound(over)
	assertSliceError(t, err, "cli", "INVALID_EXPECT_ROUND")
	want := fmt.Sprintf("Exceeds the limit (%d digits) for integer string conversion: value has %d digits; use sys.set_int_max_str_digits() to increase the limit", vocab.MaxIntegerDigits, vocab.MaxIntegerDigits+1)
	if err.Error() != want {
		t.Fatalf("digit limit: %v", err)
	}
	for _, raw := range []string{"1_0", "١", "r 2", "R3"} {
		_, err := ParseExpectRound(raw)
		assertSliceError(t, err, "cli", "INVALID_EXPECT_ROUND")
		if err.Error() != "Invalid --expect-round value: "+vocab.QuoteDiagnostic(raw) {
			t.Fatalf("invalid format: %v", err)
		}
	}
}

func TestExpectRoundPortHandoff(t *testing.T) {
	const large = "9223372036854775808"
	port := &sliceExecution{contract: sliceRecord{}, result: sliceRecord{"ok": true}}
	rt := &container.RuntimeContainer{OCC: port}
	args := sliceArgs(t, "run", "--expect-round", "r000"+large)
	if _, _, err := HandleRun(rt, args); err != nil || port.options.ExpectRound == nil || port.options.ExpectRound.String() != large {
		t.Fatalf("run: %+v %v", port.options, err)
	}
	if _, _, err := HandleReverify(rt, sliceArgs(t, "reverify", "--expect-round", large)); err != nil || port.retry.ExpectRound == nil || port.retry.ExpectRound.String() != large {
		t.Fatalf("reverify: %+v %v", port.retry, err)
	}
	port.statusErr = errors.New("status unavailable")
	if _, _, err := HandleRun(rt, args); !errors.Is(err, port.statusErr) {
		t.Fatalf("round preempted status: %v", err)
	}
	port.statusErr = nil
	port.budgetErr = errors.New("budget unavailable")
	if _, _, err := HandleRun(rt, args); !errors.Is(err, port.budgetErr) {
		t.Fatalf("round preempted budget: %v", err)
	}
}
