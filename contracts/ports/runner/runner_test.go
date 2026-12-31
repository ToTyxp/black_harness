package runner

import (
	"context"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func ptr[T any](v T) *T { return &v }

func TestBudgetEnvelopeIntegers(t *testing.T) {
	for _, digits := range []string{"9007199254740993", "9223372036854775808", strings.Repeat("9", vocab.MaxIntegerDigits)} {
		var envelope BudgetEnvelope
		must(t, json.Unmarshal([]byte(`{"max_attempts":`+digits+`,"max_parallel":3}`), &envelope))
		data, err := json.Marshal(envelope)
		must(t, err)
		var fields map[string]json.RawMessage
		must(t, json.Unmarshal(data, &fields))
		if envelope.MaxAttempts.String() != digits || string(fields["max_attempts"]) != digits || envelope.MaxParallel != 3 {
			t.Fatalf("budget changed in transit: %s", data)
		}
	}
	for _, bad := range []string{`"2"`, "false", "1.5", strings.Repeat("1", vocab.MaxIntegerDigits+1)} {
		var envelope BudgetEnvelope
		if err := json.Unmarshal([]byte(`{"max_attempts":`+bad+`}`), &envelope); err == nil {
			t.Fatal("accepted invalid max_attempts")
		}
	}
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func assertOutput(t *testing.T, got any, want any) {
	t.Helper()
	body, err := json.Marshal(got)
	must(t, err)
	actual, err := jsonstrict.Decode(body)
	must(t, err)
	if !reflect.DeepEqual(actual, want) {
		t.Fatalf("result %s disagrees with Python %+v", body, want)
	}
}

func workerFixture(t *testing.T, fields map[string]any) map[string]any {
	t.Helper()
	explicit, spec, effective := fields["explicit"].(string), fields["spec"].(string), fields["effective"].(string)
	normalized, err := ValidateWorkerEffort(&explicit)
	must(t, err)
	resolved, err := ResolveWorkerEffort(&explicit, &spec)
	must(t, err)
	escalated, err := EscalateEffort(&effective, nil)
	must(t, err)
	tools := ValidToolKinds()
	slices.Sort(tools)
	return map[string]any{"normalized": normalized, "resolved": resolved, "escalated": escalated,
		"tools": tools, "ops": ValidDeliverableOps(), "budget": NewBudgetEnvelope(), "schema": WorkerReceiptSchema()}
}

func TestRunnerPortContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runnerport.json")
	must(t, err)
	frozen, err := jsonstrict.Decode(data)
	must(t, err)
	byName := map[string]map[string]any{}
	for _, raw := range frozen.(map[string]any)["cases"].([]any) {
		c := raw.(map[string]any)
		byName[c["name"].(string)] = c
	}
	for _, name := range []string{"worker", "pool", "retry", "authority", "deliverables", "parent", "duplicate", "turn"} {
		t.Run(name, func(t *testing.T) {
			c := byName[name]
			if c == nil {
				t.Fatalf("missing Python case %s", name)
			}
			raw, want := c["input"], c["output"]
			fields, _ := raw.(map[string]any)
			switch name {
			case "worker":
				assertOutput(t, workerFixture(t, fields), want)
			case "pool":
				s := NewPoolLiveSnapshot(fields["running"].(bool))
				s.ActiveTurns = fields["active_turns"].(int)
				s.PID = ptr(fields["pid"].(int))
				s.SnapshotRoot = fields["snapshot_root"].(string)
				s.RecentTokPerSec = ptr(fields["recent_tok_per_sec"].(float64))
				s.CacheHitRate = ptr(fields["cache_hit_rate"].(float64))
				for _, row := range fields["live_turns"].([]any) {
					s.LiveTurns = append(s.LiveTurns, row.(map[string]any))
				}
				got, err := s.ToPublic()
				must(t, err)
				assertOutput(t, got, want)
			case "retry":
				got, err := NextAttemptID(fields["base"].(string), fields["started"].(int))
				must(t, err)
				assertOutput(t, got, want)
			case "authority":
				assertOutput(t, RunnerAuthorityFor(raw.(string)), want)
			case "deliverables", "parent", "duplicate":
				items, err := ParseDeliverables(raw, false)
				if message, ok := c["error"]; ok {
					if err == nil || err.Error() != message || items != nil {
						t.Fatalf("got %+v and %v, want %v", items, err, message)
					}
					return
				}
				must(t, err)
				assertOutput(t, items, want)
			case "turn":
				body, err := json.Marshal(raw)
				must(t, err)
				var result TurnResult
				must(t, json.Unmarshal(body, &result))
				got, err := NewTurnResult(result)
				must(t, err)
				assertOutput(t, got, want)
			}
		})
	}
}

func TestRejectDeliverables(t *testing.T) {
	for _, tc := range []struct {
		raw    any
		reason string
	}{
		{nil, "list of deliverable objects"},
		{[]any{}, "non-empty list"},
		{[]any{true}, "[0] must be an object"},
		{[]any{map[string]any{"op": "write"}}, "one of"},
		{[]any{map[string]any{"op": "add", "from_path": "src"}}, "invalid keys"},
		{[]any{map[string]any{"op": "add", "extra": nil}}, "invalid keys"},
		{[]any{map[string]any{"op": "delete", "path": " "}}, "non-empty relative"},
		{[]any{map[string]any{"op": "add", "path": "."}}, "invalid path segment"},
		{[]any{map[string]any{"op": "modify", "path": "d//f"}}, "normalized relative"},
		{[]any{map[string]any{"op": "add", "path": "x\\y"}}, "relative POSIX"},
		{[]any{map[string]any{"op": "add", "path": "x\x00y"}}, `'x\x00y'`},
		{[]any{map[string]any{"op": "delete", "path": "/it's"}}, `"/it's"`},
		{[]any{map[string]any{"op": "rename", "path": "target"}}, "from_path must be"},
		{[]any{map[string]any{"op": "rename", "path": "a", "from_path": "a"}}, "must differ"},
	} {
		items, err := ParseDeliverables(tc.raw, false)
		if err == nil || !strings.Contains(err.Error(), tc.reason) || items != nil {
			t.Errorf("%v: got %+v, %v", tc.raw, items, err)
		}
	}
	items, err := ParseDeliverables([]any{}, true)
	if err != nil || items == nil || len(items) != 0 {
		t.Fatalf("allowed empty: %v %v", items, err)
	}
}

func TestPoolBoundaries(t *testing.T) {
	for _, raw := range []any{math.NaN(), math.Inf(1), json.Number("NaN"), json.Number("bad"), false, "0", -1} {
		if row := LiveTurnFromMapping(map[string]any{"elapsed_sec": raw}); row != nil {
			t.Errorf("leaked %v", raw)
		}
	}
	row := LiveTurnFromMapping(map[string]any{
		"session_id": strings.Repeat("a", 120), "turn_id": strings.Repeat("b", 121), "tok_per_sec": json.Number("10000000000000000000"),
		"step_count": 1<<53 - 1, "subagent_spawns": 1.0, "effort": "_invalid", "last_tool_kind": "x\n",
	})
	if row == nil || *row.SessionID != strings.Repeat("a", 120) || row.TurnID != nil || *row.TokPerSec != 1e19 || *row.StepCount != 1<<53-1 ||
		row.SubagentSpawns != nil || row.Effort != nil || row.LastToolKind != nil {
		t.Fatalf("bad projection %+v", row)
	}
	for _, s := range []PoolLiveSnapshot{
		{ActiveTurns: -1}, {ActiveTurns: 1 << 53}, {CacheHitRate: ptr(1.01)}, {CacheHitRate: ptr(-0.2)}, {RecentTokPerSec: ptr(math.Inf(1))},
	} {
		if _, err := s.ToPublic(); err == nil {
			t.Errorf("bad pool accepted %+v", s)
		}
	}
	idle := NewPoolLiveSnapshot(false)
	idle.CacheHitRate = ptr(1.0)
	public, err := idle.ToPublic()
	must(t, err)
	if !idle.Reachable || public.LiveTurns == nil || len(public.LiveTurns) != 0 || *public.CacheHitRate != 1 {
		t.Fatalf("incorrect idle pool %+v", public)
	}
}

func TestTurnPolicyAndRelease(t *testing.T) {
	ctx := WithTurnCancelCheck(t.Context(), func() bool { return true })
	req := NewTurnRequest(ctx, "dir", "repo", "prompt")
	if req.CWD != "dir" || req.Repo != "repo" || req.Prompt != "prompt" || req.Sandbox != DefaultExecSandbox || req.Role != ExecRole || !req.CancelCheck() ||
		NewTurnRequest(context.Background(), "d", "r", "p").CancelCheck != nil {
		t.Fatalf("incorrect request %+v", req)
	}
	bad := "not-an-effort"
	if _, err := ResolveWorkerEffort(&bad, nil); err == nil {
		t.Error("invalid effort accepted")
	}
	if _, err := ValidateWorkerEffort(&bad); err == nil {
		t.Error("invalid effort validated")
	}
	schema := WorkerReceiptSchema()
	delete(schema, "properties")
	if WorkerReceiptSchema()["properties"] == nil {
		t.Error("schema shared across turns")
	}
	result, err := NewTurnResult(TurnResult{OK: true})
	must(t, err)
	if !result.CanReleaseCheckout() || result.Reads == nil || result.Edits == nil || result.Metrics == nil || result.Phase != "turn" {
		t.Fatalf("bad result defaults %+v", result)
	}
	for _, r := range []TurnResult{{PoolExited: true}, {StopUnconfirmed: true}, {StartUnknown: true}} {
		if r.CanReleaseCheckout() {
			t.Fatalf("unsafe checkout release %+v", r)
		}
	}
	if _, err := NewTurnResult(TurnResult{Edits: []batchedits.BatchEdit{{Op: "invalid", Path: "a"}}}); err == nil {
		t.Error("invalid edit accepted")
	}
}

func TestStopIdentity(t *testing.T) {
	if id, err := NextAttemptID(" first ", 0); err != nil || id != " first " {
		t.Errorf("nonopaque attempt %q, %v", id, err)
	}
	if _, err := NextAttemptID(" ", 0); err == nil {
		t.Error("blank attempt")
	}
	if _, err := NextAttemptID("attempt", -1); err == nil {
		t.Error("negative count")
	}
	for _, invalid := range []AttemptIdentity{
		{" ", "a", "l", 1}, {"r", "", "l", 1}, {"r", "a", "", 1}, {"r", "a", "l", 0},
	} {
		if _, err := NewAttemptIdentity(invalid.RequestID, invalid.AttemptID, invalid.LeaseID, invalid.Generation); err == nil {
			t.Errorf("invalid attempt %+v", invalid)
		}
	}
	id, err := NewAttemptIdentity("request", "attempt", "lease", 1)
	must(t, err)
	binding := NewPoolBinding("pool")
	if binding.Generation != 1 || binding.PoolInstanceID != "pool" {
		t.Fatalf("bad binding %+v", binding)
	}
	c := StopConfirmation{Confirmed: true, Reason: "not_started", PoolInstanceID: &binding.PoolInstanceID, Unstarted: &id}
	if !c.ProvesUnstarted(id) {
		t.Fatal("unstarted attempt not recognized")
	}
	other := id
	other.Generation++
	if c.ProvesUnstarted(other) {
		t.Fatal("old proof accepted")
	}
	for _, change := range []func(*StopConfirmation){
		func(p *StopConfirmation) { p.Confirmed = false }, func(p *StopConfirmation) { p.Reason = "stopped" },
		func(p *StopConfirmation) { p.PoolInstanceID = nil }, func(p *StopConfirmation) { p.PoolInstanceID = ptr(" ") },
		func(p *StopConfirmation) { p.ThreadID = ptr("") }, func(p *StopConfirmation) { p.TurnID = ptr("t") },
		func(p *StopConfirmation) { p.Unstarted = nil },
	} {
		proof := c
		change(&proof)
		if proof.ProvesUnstarted(id) {
			t.Errorf("accepted incomplete proof %+v", proof)
		}
	}
	root := t.TempDir()
	must(t, os.Symlink(root, filepath.Join(root, "alias")))
	if !reflect.DeepEqual(RunnerAuthorityFor(filepath.Join(root, "alias", "new")), RunnerAuthorityFor(filepath.Join(root, "new"))) {
		t.Error("authority must reflect canonical path")
	}
}
