// Package fact_ledger stores local diagnostics and projects path-free facts.
package fact_ledger

import (
	"math"
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

var (
	eventPattern  = regexp.MustCompile("^evt_[0-9]{8}_[a-f0-9]{12}$")
	minutePattern = regexp.MustCompile("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z$")
	repoPattern   = regexp.MustCompile("^repo_[a-f0-9]{12}$")
)

func enumValue(raw any, valid func(string) bool, fallback string) string {
	if v, ok := raw.(string); ok && valid(v) {
		return v
	}
	return fallback
}

func anomalyCode(raw, flag any) string {
	code := enumValue(raw, ledger.IsValidAnomalyType, ledger.NoAnomaly)
	if flag == false {
		return ledger.NoAnomaly
	}
	if flag == true && code == ledger.NoAnomaly {
		return "TOOL_EXEC_ERROR"
	}
	return code
}

func integer(v any, minimum int) int {
	n, ok := v.(int)
	if !ok || n < minimum {
		return 0
	}
	return n
}

func isMeasurement(value any, rate bool) bool {
	switch n := value.(type) {
	case int:
		return n >= 0 && (!rate || n <= 1)
	case float64:
		return n >= 0 && n < 1<<63 && (!rate || n <= 1)
	}
	return false
}

func copyCounters(out, values map[string]any, keys ...string) {
	for _, key := range keys {
		if n, ok := values[key].(int); ok && n >= 0 {
			out[key] = n
		}
	}
}

func projectMetrics(values map[string]any, agy bool) map[string]any {
	out := make(map[string]any)
	copyCounters(out, values, "input_tokens", "output_tokens", "cached_input_tokens", "compaction_count",
		"subagent_spawns", "approval_green", "approval_red", "step_count", "batch_wall_ms", "critical_path_ms",
		"coordinator_wakeups", "auto_healed_slices", "loop_breakers_tripped", "partial_output_bytes")
	for _, key := range []string{"tok_per_sec", "cache_hit_rate", "elapsed_sec", "idle_for_sec", "parallel_speedup_ratio"} {
		if isMeasurement(values[key], key == "cache_hit_rate") {
			out[key] = values[key]
		}
	}
	policy := modelpolicy.Default()
	for key, options := range map[string][]string{
		"requested_tier": policy.ServiceTiers, "resolved_tier": policy.ServiceTiers,
		"effort": policy.ReasoningEfforts, "last_tool_kind": runner.ValidToolKinds(),
	} {
		if v, ok := values[key].(string); ok && slices.Contains(options, v) {
			out[key] = v
		}
	}
	if agy {
		copyCounters(out, values, "reasoning_tokens", "response_duration_ms")
		for _, k := range []string{"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "response_duration_ms"} {
			if v, ok := values[k]; ok && v == nil {
				out[k] = nil
			}
		}
	}
	return out
}

func mergeMetadata(merge map[string]any, component, action string) map[string]any {
	sha := strings.ToLower(enumValue(merge["verified_sha"], vocab.CommitOIDRE.MatchString, ""))
	if sha == "" {
		return nil
	}
	if component == "worktree_occ" && action == "merge_main" {
		return map[string]any{"verified_sha": sha}
	}
	if component == "runtime_hook" && (action == "merge_main" || action == "post_tool_bbx") && merge["subcommand"] == "merge-main" {
		return map[string]any{"verified_sha": sha, "subcommand": "merge-main"}
	}
	return nil
}

// ToOutboundAllowlistRecord constructs a new record from the permitted fields.
// The source may include private workspace data and untrusted telemetry.
func ToOutboundAllowlistRecord(event map[string]any) map[string]any {
	component := enumValue(event["component"], ledger.IsValidComponent, "other")
	action := enumValue(event["action"], ledger.IsValidAction, "other_tool")
	code := anomalyCode(event["anomaly_type"], event["is_anomaly"])
	out := map[string]any{
		"event_id":  enumValue(event["event_id"], eventPattern.MatchString, ""),
		"ts_minute": enumValue(event["ts_minute"], minutePattern.MatchString, ""),
		"repo_hash": enumValue(event["repo_hash"], repoPattern.MatchString, "unknown"),
		"component": component, "action": action,
		"exit_code":    integer(event["exit_code"], math.MinInt),
		"duration_ms":  integer(event["duration_ms"], 0),
		"anomaly_type": code,
	}
	provider := enumValue(event["provider"], ledger.IsValidProvider, "")
	if provider != "" {
		out["provider"] = provider
	}
	if metrics, ok := event["metrics"].(map[string]any); ok {
		out["metrics"] = projectMetrics(metrics, provider == "agy" && action == "agy_response")
	}
	if merge, ok := event["merge_telemetry"].(map[string]any); ok && event["exit_code"] == 0 && code == ledger.NoAnomaly {
		if metadata := mergeMetadata(merge, component, action); metadata != nil {
			out["merge_telemetry"] = metadata
		}
	}
	return out
}
