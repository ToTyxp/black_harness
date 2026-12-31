package reviewpolicy

import (
	"fmt"
	"os"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/schema"
)

// Default creates a private snapshot of the validated policy.
func Default() ReviewPolicy { return mustParse(DefaultJSON) }

func mustParse(data string) ReviewPolicy {
	p, err := Parse([]byte(data))
	if err != nil {
		panic(err)
	}
	return p
}

func GetReviewPolicy() ReviewPolicy               { return Default() }
func GetGateExecutionPolicy() GateExecutionPolicy { return Default().Preflight.GateExecution }

func LoadReviewPolicy(path string) (ReviewPolicy, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return ReviewPolicy{}, fmt.Errorf("Failed to load review policy %s: %w", path, err)
	}
	return parse(data, path)
}

func Parse(data []byte) (ReviewPolicy, error) { return parse(data, "review-policy.json") }

func parse(data []byte, path string) (ReviewPolicy, error) {
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		return ReviewPolicy{}, fmt.Errorf("Failed to load review policy %s: %w", path, err)
	}
	root, err := schema.CheckKeys(raw, []string{"schema_version", "repair_budget", "preflight", "modes", "report_schema"}, "review policy root")
	if err != nil {
		return ReviewPolicy{}, err
	}
	if root["schema_version"] != 1 {
		return ReviewPolicy{}, fmt.Errorf("Unsupported review policy schema_version")
	}
	budget, err := repairBudget(root["repair_budget"])
	if err != nil {
		return ReviewPolicy{}, err
	}
	pre, err := preflight(root["preflight"])
	if err != nil {
		return ReviewPolicy{}, err
	}
	modes, err := parseModes(root["modes"])
	if err != nil {
		return ReviewPolicy{}, err
	}
	spec, err := schema.CheckKeys(root["report_schema"], []string{"required_fields", "blocking_severities"}, "review policy report_schema")
	if err != nil {
		return ReviewPolicy{}, err
	}
	fields, err := schema.StrTuple(spec["required_fields"], "review policy report_schema.required_fields")
	if err != nil {
		return ReviewPolicy{}, err
	}
	blocking, err := schema.StrTuple(spec["blocking_severities"], "review policy report_schema.blocking_severities")
	if err != nil {
		return ReviewPolicy{}, err
	}
	return ReviewPolicy{1, budget, pre, modes, ReviewReportSchemaSpec{fields, blocking}}, nil
}

func positive(value any, field string) (int, error) {
	n, ok := value.(int)
	if !ok || n < 1 {
		return 0, fmt.Errorf("Invalid review policy %s: expected positive integer", field)
	}
	return n, nil
}

func repairBudget(raw any) (RepairBudget, error) {
	obj, err := schema.CheckKeys(raw, []string{"window_rounds", "branch_max_rounds"}, "review policy repair_budget")
	if err != nil {
		return RepairBudget{}, err
	}
	window, err := positive(obj["window_rounds"], "repair_budget.window_rounds")
	if err != nil {
		return RepairBudget{}, err
	}
	limit, err := positive(obj["branch_max_rounds"], "repair_budget.branch_max_rounds")
	if err != nil {
		return RepairBudget{}, err
	}
	if window > limit {
		return RepairBudget{}, fmt.Errorf("Invalid review policy repair_budget: window exceeds branch limit")
	}
	return RepairBudget{window, limit}, nil
}

func ValidateGateExecutionPolicy(p GateExecutionPolicy) error {
	for _, field := range []struct {
		key   string
		value int
	}{
		{"idle_timeout_sec", p.IdleTimeoutSec}, {"wall_timeout_sec", p.WallTimeoutSec},
		{"queue_timeout_sec", p.QueueTimeoutSec}, {"max_host_slots", p.MaxHostSlots},
	} {
		if _, err := positive(field.value, "preflight.gate_execution."+field.key); err != nil {
			return err
		}
	}
	if p.IdleTimeoutSec > p.WallTimeoutSec {
		return fmt.Errorf("Invalid review policy preflight.gate_execution: idle timeout exceeds wall timeout")
	}
	return nil
}

func gateExecution(raw any) (GateExecutionPolicy, error) {
	obj, err := schema.CheckKeys(raw, []string{"idle_timeout_sec", "wall_timeout_sec", "queue_timeout_sec", "max_host_slots"}, "review policy preflight.gate_execution")
	if err != nil {
		return GateExecutionPolicy{}, err
	}
	// Non-integers become zero and fail the same check as a typed policy.
	var gate GateExecutionPolicy
	gate.IdleTimeoutSec, _ = obj["idle_timeout_sec"].(int)
	gate.WallTimeoutSec, _ = obj["wall_timeout_sec"].(int)
	gate.QueueTimeoutSec, _ = obj["queue_timeout_sec"].(int)
	gate.MaxHostSlots, _ = obj["max_host_slots"].(int)
	return gate, ValidateGateExecutionPolicy(gate)
}

func hotspotAdvisory(raw any) (HotspotAdvisoryPolicy, error) {
	keys := []string{"max_file_lines", "max_function_cc", "max_items"}
	obj, err := schema.CheckKeys(raw, keys, "review policy preflight.hotspot_advisory")
	if err != nil {
		return HotspotAdvisoryPolicy{}, err
	}
	for _, key := range keys {
		if _, err := positive(obj[key], "preflight.hotspot_advisory."+key); err != nil {
			return HotspotAdvisoryPolicy{}, err
		}
	}
	return HotspotAdvisoryPolicy{obj["max_file_lines"].(int), obj["max_function_cc"].(int), obj["max_items"].(int)}, nil
}

// A gate must be one line. Do not coalesce commands separated by line breaks.
func normalizeGate(command string) string {
	for _, r := range command {
		if r < 0x20 && r != '\t' || 0x7f <= r && r <= 0x9f || r == '\u2028' || r == '\u2029' {
			return ""
		}
	}
	return strings.Join(strings.FieldsFunc(command, func(r rune) bool { return r == ' ' || r == '\t' }), " ")
}

func IsFullSuiteGate(command string, policy *ReviewPolicy) bool {
	if policy == nil {
		p := Default()
		policy = &p
	}
	normalized := normalizeGate(command)
	return normalized != "" && slices.Contains(policy.Preflight.FullSuiteGateCommands, normalized)
}

func preflight(raw any) (ReviewPreflightPolicy, error) {
	obj, err := schema.CheckKeys(raw, []string{
		"protect_violation", "conflict_markers", "whitespace_issues", "hotspot_advisory", "gate_execution",
		"full_suite_gate_commands", "forbid_redundant_tests_when_full_suite",
	}, "review policy preflight")
	if err != nil {
		return ReviewPreflightPolicy{}, err
	}
	for _, key := range []string{"protect_violation", "conflict_markers", "whitespace_issues"} {
		if obj[key] != "block" && obj[key] != "warn" {
			return ReviewPreflightPolicy{}, fmt.Errorf("Invalid review policy preflight.%s: %v", key, obj[key])
		}
	}
	forbid, ok := obj["forbid_redundant_tests_when_full_suite"].(bool)
	if !ok {
		return ReviewPreflightPolicy{}, fmt.Errorf("Invalid review policy preflight.forbid_redundant_tests_when_full_suite")
	}
	hot, err := hotspotAdvisory(obj["hotspot_advisory"])
	if err != nil {
		return ReviewPreflightPolicy{}, err
	}
	gate, err := gateExecution(obj["gate_execution"])
	if err != nil {
		return ReviewPreflightPolicy{}, err
	}
	const gateField = "review policy preflight.full_suite_gate_commands"
	commands, err := schema.StrTuple(obj["full_suite_gate_commands"], gateField)
	if err != nil {
		return ReviewPreflightPolicy{}, err
	}
	for i, command := range commands {
		commands[i], err = schema.NonEmptyStr(normalizeGate(command), gateField)
		if err != nil {
			return ReviewPreflightPolicy{}, err
		}
	}
	return ReviewPreflightPolicy{
		ProtectViolation: obj["protect_violation"].(string), ConflictMarkers: obj["conflict_markers"].(string), WhitespaceIssues: obj["whitespace_issues"].(string),
		HotspotAdvisory: hot, GateExecution: gate, FullSuiteGateCommands: commands, ForbidRedundantTestsWhenFullSuite: forbid,
	}, nil
}

func parseModes(raw any) (map[string]ReviewModeSpec, error) {
	table, err := schema.CheckKeys(raw, ReviewModes(), "review policy modes")
	if err != nil {
		return nil, err
	}
	result := make(map[string]ReviewModeSpec)
	for _, name := range ReviewModes() {
		field := "review policy modes." + name
		entry, err := schema.CheckKeys(table[name], []string{"llm_required", "diff_scope", "objective_binding"}, field, "auto_multi_agent_min_files", "auto_multi_agent_min_children")
		if err != nil {
			return nil, err
		}
		llm, ok := entry["llm_required"].(bool)
		if !ok {
			return nil, fmt.Errorf("Invalid %s.llm_required", field)
		}
		mode := ReviewModeSpec{Name: name, LLMRequired: llm}
		if v, exists := entry["auto_multi_agent_min_files"]; exists {
			n, err := positive(v, "modes."+name+".auto_multi_agent_min_files")
			if err != nil {
				return nil, err
			}
			mode.AutoMultiAgentMinFiles = &n
		}
		if v, exists := entry["auto_multi_agent_min_children"]; exists {
			n, err := positive(v, "modes."+name+".auto_multi_agent_min_children")
			if err != nil {
				return nil, err
			}
			mode.AutoMultiAgentMinChildren = &n
		}
		mode.DiffScope, err = schema.NonEmptyStr(entry["diff_scope"], field+".diff_scope")
		if err != nil {
			return nil, err
		}
		mode.ObjectiveBinding, err = schema.NonEmptyStr(entry["objective_binding"], field+".objective_binding")
		if err != nil {
			return nil, err
		}
		result[name] = mode
	}
	return result, nil
}
