package reviewpolicy

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestReviewPolicyContract(t *testing.T) {
	p := GetReviewPolicy()
	if p.RepairBudget != (RepairBudget{2, 8}) || GetGateExecutionPolicy() != (GateExecutionPolicy{300, 1200, 1800, 1}) {
		t.Fatalf("limits: %+v", p)
	}
	full := p.Modes["trunk_final"]
	if p.Modes["gate_only_skip"].LLMRequired || !p.Modes["incremental"].LLMRequired || !full.LLMRequired ||
		full.DiffScope != "full_plan_grouped_by_children" || full.ObjectiveBinding != "full_plan" ||
		*full.AutoMultiAgentMinFiles != 12 || *full.AutoMultiAgentMinChildren != 2 {
		t.Fatalf("modes: %+v", p.Modes)
	}
	if p.Preflight.WhitespaceIssues != "warn" || p.Preflight.ProtectViolation != "block" || p.Preflight.ConflictMarkers != "block" ||
		p.Preflight.HotspotAdvisory != (HotspotAdvisoryPolicy{500, 30, 5}) || !p.Preflight.ForbidRedundantTestsWhenFullSuite {
		t.Fatalf("preflight: %+v", p.Preflight)
	}
	if !slices.Equal(p.ReportSchema.RequiredFields, []string{"verdict", "intent_aligned", "problem_summary", "issues", "assumptions", "open_items"}) ||
		!slices.Equal(p.ReportSchema.BlockingSeverities, []string{"P0", "P1"}) {
		t.Fatalf("report schema: %+v", p.ReportSchema)
	}
	p.ReportSchema.BlockingSeverities[0] = "bad"
	if Default().ReportSchema.BlockingSeverities[0] != "P0" {
		t.Fatal("caller mutated shared policy")
	}
}

func edited(t *testing.T, key string, value any) []byte {
	t.Helper()
	var root map[string]any
	if err := json.Unmarshal([]byte(DefaultJSON), &root); err != nil {
		t.Fatal(err)
	}
	dst := root
	keys := strings.Split(key, ".")
	for _, part := range keys[:len(keys)-1] {
		dst = dst[part].(map[string]any)
	}
	dst[keys[len(keys)-1]] = value
	data, err := json.Marshal(root)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestInvalidReviewPolicy(t *testing.T) {
	for _, tc := range []struct {
		key   string
		value any
		field string
	}{
		{"extra", true, "root"}, {"schema_version", true, "schema_version"},
		{"repair_budget", nil, "repair_budget"}, {"repair_budget.window_rounds", true, "window_rounds"},
		{"repair_budget.branch_max_rounds", json.Number("8.0"), "branch_max_rounds"},
		{"repair_budget.window_rounds", 9, "repair_budget"},
		{"preflight", nil, "preflight"}, {"preflight.hotspot_advisory", nil, "hotspot_advisory"},
		{"preflight.hotspot_advisory.max_items", 0, "max_items"},
		{"preflight.gate_execution.extra", 1, "gate_execution"},
		{"preflight.gate_execution.idle_timeout_sec", 1201, "idle timeout"},
		{"preflight.forbid_redundant_tests_when_full_suite", 1, "forbid_redundant"},
		{"preflight.full_suite_gate_commands", nil, "full_suite_gate_commands"},
		{"preflight.full_suite_gate_commands", []string{"run\nsuite"}, "full_suite_gate_commands"},
		{"modes", nil, "modes"}, {"modes.incremental.extra", 1, "incremental"},
		{"modes.gate_only_skip.llm_required", nil, "llm_required"},
		{"modes.incremental.auto_multi_agent_min_files", 0, "min_files"},
		{"modes.incremental.auto_multi_agent_min_children", nil, "min_children"},
		{"modes.incremental.diff_scope", " ", "diff_scope"},
		{"modes.trunk_final.objective_binding", 1, "objective_binding"},
		{"report_schema", nil, "report_schema"}, {"report_schema.required_fields", []string{"a", "a"}, "required_fields"},
		{"report_schema.blocking_severities", nil, "blocking_severities"},
	} {
		if _, err := Parse(edited(t, tc.key, tc.value)); err == nil || !strings.Contains(err.Error(), tc.field) {
			t.Errorf("%s=%v: got %v, want %s", tc.key, tc.value, err, tc.field)
		}
	}
	for _, field := range []string{"idle_timeout_sec", "wall_timeout_sec", "queue_timeout_sec", "max_host_slots"} {
		for _, bad := range []any{true, 0, -1, 1.5, "1"} {
			if _, err := Parse(edited(t, "preflight.gate_execution."+field, bad)); err == nil || !strings.Contains(err.Error(), field) {
				t.Errorf("%s=%v: %v", field, bad, err)
			}
		}
	}
	for _, field := range []string{"protect_violation", "conflict_markers", "whitespace_issues"} {
		for _, bad := range []any{[]string{}, map[string]any{}, nil, true, 1, "allow"} {
			if _, err := Parse(edited(t, "preflight."+field, bad)); err == nil || !strings.Contains(err.Error(), field) {
				t.Errorf("%s=%v: %v", field, bad, err)
			}
		}
	}
	if err := ValidateGateExecutionPolicy(GateExecutionPolicy{5, 5, 17, 2}); err != nil {
		t.Fatal(err)
	}
}

func TestFullSuiteGates(t *testing.T) {
	if !IsFullSuiteGate("\t make \t  check\t", nil) {
		t.Fatal("space and tab separators should match")
	}
	for _, sep := range []string{"\n", "\r", "\x00", "\v", "\f", "\x1c", "\x7f", "\u0085", "\u00a0", "\u2028", "\u2029"} {
		for _, cmd := range []string{"make" + sep + "check", sep + "make check", "make check" + sep} {
			if IsFullSuiteGate(cmd, nil) {
				t.Errorf("matched %q", cmd)
			}
		}
	}
	path := filepath.Join(t.TempDir(), "policy.json")
	if _, err := LoadReviewPolicy(path); err == nil || !strings.Contains(err.Error(), path) {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, edited(t, "preflight.full_suite_gate_commands", []string{"run\t  suite"}), 0600); err != nil {
		t.Fatal(err)
	}
	p, err := LoadReviewPolicy(path)
	if err != nil || !IsFullSuiteGate("run suite", &p) || IsFullSuiteGate("make check", &p) {
		t.Fatal(p, err)
	}
	if _, err := Parse([]byte(`{"schema_version":1,"schema_version":1}`)); err == nil || !strings.Contains(err.Error(), "Duplicate") {
		t.Fatal(err)
	}
	defer func() {
		if recover() == nil {
			t.Fatal("invalid embedded policy accepted")
		}
	}()
	mustParse("{")
}
