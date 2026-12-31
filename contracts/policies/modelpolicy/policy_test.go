package modelpolicy

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
)

func str(s string) *string { return &s }

func TestModelPolicyContract(t *testing.T) {
	p := Default()
	if p.MaxTurnSec() != 2400 || p.MaxWorkerTurnSec() != 1200 || p.Timeouts["lead_wall_timeout_sec"] != 18000 {
		t.Fatalf("wrong deadlines: %+v", p)
	}
	if GetPoolPolicy() != (PoolConcurrencyPolicy{12, 1, 16, 12, 4096}) || GetMaxParallelVerifies() != 2 ||
		GetWorkerContextPolicy() != (WorkerContextPolicy{65536, 196608, 8, 65536, 196608, 4}) {
		t.Fatalf("wrong limits: %+v", p)
	}
	for _, tc := range []struct {
		role          string
		model, effort *string
		max           string
	}{
		{"worker", nil, str("medium"), "high"},
		{"review", nil, str("high"), "max"},
		{"exec", nil, nil, "max"},
		{"plan_audit", str("gpt-6.3-astra"), str("xhigh"), "max"},
	} {
		role, err := GetRolePolicy(tc.role)
		if err != nil || !reflect.DeepEqual(role.Model, tc.model) || !reflect.DeepEqual(role.Effort, tc.effort) ||
			role.AllowedEfforts[len(role.AllowedEfforts)-1] != tc.max || !slices.Equal(role.ServiceTierPreference, []string{"ultrafast", "fast"}) {
			t.Fatalf("%s: %+v %v", tc.role, role, err)
		}
	}
	p.Roles["worker"].AllowedEfforts[0] = "bad"
	*p.Roles["worker"].Effort = "bad"
	if p.ReasoningEfforts[0] != "low" || *Default().Roles["worker"].Effort != "medium" || AutoEscalateMaxEffort() != "high" {
		t.Fatal("role edits leaked to another policy")
	}
}

func TestLoadModelPolicy(t *testing.T) {
	path := filepath.Join(t.TempDir(), "model-policy.json")
	if _, err := LoadModelPolicy(path); err == nil {
		t.Fatal("missing policy accepted")
	}
	if err := os.WriteFile(path, []byte(DefaultJSON), 0600); err != nil {
		t.Fatal(err)
	}
	p, err := LoadModelPolicy(path)
	if err != nil || !reflect.DeepEqual(p, Default()) {
		t.Fatalf("%+v %v", p, err)
	}
	if _, err := Parse([]byte(`{"schema_version":1,"schema_version":1}`)); err == nil || !strings.Contains(err.Error(), "Duplicate") {
		t.Fatalf("duplicate keys: %v", err)
	}
	defer func() {
		if recover() == nil {
			t.Fatal("invalid embedded data accepted")
		}
	}()
	mustParse("{")
}

func edited(t *testing.T, key string, v any) []byte {
	t.Helper()
	var root map[string]any
	if err := json.Unmarshal([]byte(DefaultJSON), &root); err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(key, ".")
	target := root
	for _, part := range parts[:len(parts)-1] {
		target = target[part].(map[string]any)
	}
	target[parts[len(parts)-1]] = v
	b, err := json.Marshal(root)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestMalformedPolicies(t *testing.T) {
	for _, tc := range []struct {
		key    string
		val    any
		reason string
	}{
		{"extra", 1, "root"}, {"schema_version", true, "schema_version"},
		{"reasoning_efforts", []string{"medium"}, "reasoning_efforts"},
		{"worker_max_effort", "low", "worker effort"}, {"worker_max_effort", "bad", "worker_max_effort"},
		{"pool", nil, "pool"}, {"pool.max_active_worker_turns", 17, "exceeds"},
		{"worker_context", nil, "worker_context"}, {"worker_context.max_initial_bytes", 1, "max_inline_bytes"},
		{"worker_context.max_total_read_bytes", 1, "max_read_bytes_per_round"},
		{"timeouts", nil, "timeouts"}, {"timeouts.idle_sec", 601, "idle_sec"},
		{"timeouts.overtime_idle_sec", 181, "overtime_idle_sec"}, {"timeouts.detach_sec", 31, "stalled_detach_sec"},
		{"timeouts.lead_wall_timeout_sec", false, "lead_wall_timeout_sec"},
		{"effort_turn_timeouts", nil, "effort_turn_timeouts"},
		{"effort_turn_timeouts.low", nil, "effort_turn_timeouts.low"},
		{"effort_turn_timeouts.low.soft_sec", 0, "soft_sec"}, {"effort_turn_timeouts.low.max_sec", true, "max_sec"},
		{"effort_turn_timeouts.low.max_sec", 599, "soft_sec"}, {"effort_turn_timeouts.medium.soft_sec", 599, "Decreasing"},
		{"effort_turn_timeouts.medium.max_sec", 1199, "Decreasing"},
		{"service_tiers", nil, "service_tiers"}, {"service_tier_preference", []string{"fast", "fast"}, "service_tier_preference"},
		{"service_tier_preference", []string{"unknown"}, "service_tier_preference"},
		{"roles", nil, "roles"}, {"roles.worker.typo", 1, "worker"}, {"roles.review.effort", nil, "review effort"},
		{"roles.exec.model", " ", "model"}, {"roles.plan_audit.model", nil, "Missing"},
	} {
		_, err := Parse(edited(t, tc.key, tc.val))
		if err == nil || !strings.Contains(err.Error(), tc.reason) {
			t.Errorf("changed %s to %v: %v, want %s", tc.key, tc.val, err, tc.reason)
		}
	}
	for _, field := range []string{"pool.max_depth", "worker_context.max_context_rounds", "max_parallel_verifies"} {
		for _, v := range []any{nil, true, 0, -1, "1", json.Number("1.0")} {
			if _, err := Parse(edited(t, field, v)); err == nil {
				t.Errorf("accepted %s=%v", field, v)
			}
		}
	}
	if _, err := Parse(edited(t, "max_parallel_verifies", 17)); err == nil {
		t.Fatal("accepted verifies beyond pool")
	}
	for _, n := range []int{1, 16} {
		p, err := Parse(edited(t, "max_parallel_verifies", n))
		if err != nil || p.MaxParallelVerifies != n {
			t.Fatalf("limit %d: %v", n, err)
		}
	}
	if _, err := seconds(json.Number("1"+strings.Repeat("0", 400)), "timeout"); err == nil {
		t.Fatal("accepted infinite timeout")
	}
}

func TestEscalation(t *testing.T) {
	for _, tc := range []struct {
		role         string
		current, cap *string
		want         string
	}{
		{"worker", nil, nil, "high"}, {"worker", str("high"), nil, "high"}, {"review", nil, nil, "xhigh"},
		{"plan_audit", nil, nil, "max"}, {"worker", str("medium"), str("medium"), "medium"},
		{"worker", str("high"), str("low"), ""}, {"worker", nil, str("max"), ""}, {"exec", nil, nil, ""},
		{"worker", str("max"), nil, ""},
	} {
		got, err := EscalateRoleEffort(tc.role, tc.current, tc.cap)
		if got != tc.want || (err != nil) != (tc.want == "") {
			t.Errorf("%+v: %s %v", tc, got, err)
		}
	}
}

func TestOverrides(t *testing.T) {
	if _, err := ValidateRoleEffort("other", nil); err == nil {
		t.Fatal("unknown role accepted")
	}
	if v, err := ValidateRoleEffort("worker", nil); v != nil || err != nil {
		t.Fatal(v, err)
	}
	if v, err := ValidateRoleEffort("worker", str(" LOW ")); err != nil || *v != "low" {
		t.Fatal(v, err)
	}
	got, err := ResolveRoleTurnPolicy("worker", Overrides{Model: str("custom"), Effort: str(" HIGH "), SpecEffort: str("low"), ServiceTier: str(" FLEX ")})
	if err != nil || *got.Model != "custom" || *got.Effort != "high" || !slices.Equal(got.ServiceTierPreference, []string{"flex"}) {
		t.Fatalf("explicit override %+v %v", got, err)
	}
	got, err = ResolveRoleTurnPolicy("worker", Overrides{SpecEffort: str("low")})
	if err != nil || *got.Effort != "low" {
		t.Fatalf("spec override %+v %v", got, err)
	}
	for _, tc := range []struct {
		role string
		opts Overrides
	}{
		{"unknown", Overrides{}}, {"exec", Overrides{ServiceTier: str("bad")}},
		{"worker", Overrides{Model: str(" ")}}, {"worker", Overrides{SpecEffort: str("max")}},
		{"review", Overrides{SpecEffort: str("low")}}, {"review", Overrides{Effort: str("")}},
	} {
		if _, err := ResolveRoleTurnPolicy(tc.role, tc.opts); err == nil {
			t.Fatalf("accepted %+v", tc)
		}
	}
	if _, err := ResolveTurnTimeouts("worker", str("max")); err == nil {
		t.Fatal("invalid worker effort accepted")
	}
	for _, tc := range []struct {
		role    string
		timeout EffortTurnTimeout
	}{
		{"exec", EffortTurnTimeout{600, 1200}}, {"plan_audit", EffortTurnTimeout{900, 1800}},
	} {
		got, err := ResolveTurnTimeouts(tc.role, nil)
		if err != nil || got != tc.timeout {
			t.Fatalf("%s: %v %v", tc.role, got, err)
		}
	}
}

func TestExecTimeoutDoesNotSetEffort(t *testing.T) {
	// The reference gives low, medium and high identical durations. Check
	// the delegated lookup key independently of those coincident values.
	if delegatedExecTimeoutEffort != "high" {
		t.Fatalf("unexpected delegated timeout level %q", delegatedExecTimeoutEffort)
	}
	for _, tc := range []struct {
		effort  *string
		timeout EffortTurnTimeout
	}{
		{nil, EffortTurnTimeout{600, 1200}},
		{str("xhigh"), EffortTurnTimeout{900, 1800}},
		{str("max"), EffortTurnTimeout{1200, 2400}},
	} {
		timeout, err := ResolveTurnTimeouts("exec", tc.effort)
		if err != nil || timeout != tc.timeout {
			t.Fatalf("exec timeout %v, want %v: %v", timeout, tc.timeout, err)
		}
		turn, err := ResolveRoleTurnPolicy("exec", Overrides{Effort: tc.effort})
		if err != nil || !reflect.DeepEqual(turn.Effort, tc.effort) {
			t.Fatalf("unexpected exec role %+v: %v", turn, err)
		}
	}
}
