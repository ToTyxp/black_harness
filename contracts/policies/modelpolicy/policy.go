// Package modelpolicy validates turn limits and resolves explicit overrides.
// Nil model or effort values delegate selection to the runner.
package modelpolicy

import (
	"encoding/json"
	"fmt"
	"math"
	"os"
	"slices"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/schema"
)

type RoleTurnPolicy struct {
	Model, Effort                         *string
	AllowedEfforts, ServiceTierPreference []string
}

type PoolConcurrencyPolicy struct {
	MaxThreads, MaxDepth, MaxActiveTurns, MaxActiveWorkerTurns, SoftMaxRSSMB int
}

type WorkerContextPolicy struct {
	MaxInlineBytes, MaxInitialBytes, MaxReadsPerRound         int
	MaxReadBytesPerRound, MaxTotalReadBytes, MaxContextRounds int
}

type EffortTurnTimeout struct {
	SoftSec, MaxSec float64
}

type ModelPolicy struct {
	ReasoningEfforts, ServiceTiers []string
	Timeouts                       map[string]float64
	EffortTurnTimeouts             map[string]EffortTurnTimeout
	Pool                           PoolConcurrencyPolicy
	MaxParallelVerifies            int
	WorkerContext                  WorkerContextPolicy
	Roles                          map[string]RoleTurnPolicy
}

func (p ModelPolicy) maxDeadline(efforts []string) float64 {
	var seconds float64
	for _, effort := range efforts {
		seconds = max(seconds, p.EffortTurnTimeouts[effort].MaxSec)
	}
	return seconds
}

func (p ModelPolicy) MaxTurnSec() float64 { return p.maxDeadline(p.ReasoningEfforts) }
func (p ModelPolicy) MaxWorkerTurnSec() float64 {
	return p.maxDeadline(p.Roles["worker"].AllowedEfforts)
}

// Default returns caller-owned copies. The embedded policy is validated
// like a user-supplied file and cannot be changed by another caller.
func Default() ModelPolicy { return mustParse(DefaultJSON) }

func mustParse(data string) ModelPolicy {
	p, err := Parse([]byte(data))
	if err != nil {
		panic(err)
	}
	return p
}

func LoadModelPolicy(path string) (ModelPolicy, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return ModelPolicy{}, err
	}
	return Parse(data)
}

func positiveLimits(raw any, field string, keys ...string) (map[string]int, error) {
	obj, err := schema.CheckKeys(raw, keys, "model policy "+field)
	if err != nil {
		return nil, err
	}
	values := make(map[string]int)
	for _, key := range keys {
		v, ok := obj[key].(int)
		if !ok || v < 1 {
			return nil, fmt.Errorf("Invalid %s.%s: expected positive integer", field, key)
		}
		values[key] = v
	}
	return values, nil
}

func seconds(raw any, field string) (float64, error) {
	var value float64
	switch n := raw.(type) {
	case int:
		value = float64(n)
	case float64:
		value = n
	case json.Number:
		value, _ = n.Float64() // Large JSON integers may overflow to infinity.
	}
	if !(value > 0 && value <= math.MaxFloat64) {
		return 0, fmt.Errorf("Invalid %s: %v", field, raw)
	}
	return value, nil
}

func timeouts(raw any) (map[string]float64, error) {
	keys := []string{"turn_sec", "model_catalog_sec", "detach_sec", "stalled_detach_sec", "idle_sec", "overtime_idle_sec", "lead_wall_timeout_sec"}
	obj, err := schema.CheckKeys(raw, keys, "model policy timeouts")
	if err != nil {
		return nil, err
	}
	values := make(map[string]float64)
	for _, key := range keys {
		values[key], err = seconds(obj[key], "timeouts."+key)
		if err != nil {
			return nil, err
		}
	}
	if values["overtime_idle_sec"] > values["idle_sec"] || values["idle_sec"] > values["turn_sec"] {
		return nil, fmt.Errorf("Expected timeouts.overtime_idle_sec <= idle_sec <= turn_sec")
	}
	return values, nil
}

func effortTimeouts(raw any, efforts []string) (map[string]EffortTurnTimeout, error) {
	table, err := schema.CheckKeys(raw, efforts, "effort_turn_timeouts")
	if err != nil {
		return nil, err
	}
	result := make(map[string]EffortTurnTimeout)
	var prev EffortTurnTimeout
	for _, effort := range efforts {
		field := "effort_turn_timeouts." + effort
		row, err := schema.CheckKeys(table[effort], []string{"soft_sec", "max_sec"}, field)
		if err != nil {
			return nil, err
		}
		soft, err := seconds(row["soft_sec"], field+".soft_sec")
		if err != nil {
			return nil, err
		}
		limit, err := seconds(row["max_sec"], field+".max_sec")
		if err != nil {
			return nil, err
		}
		if soft > limit {
			return nil, fmt.Errorf("Expected %s.soft_sec <= max_sec", field)
		}
		if soft < prev.SoftSec || limit < prev.MaxSec {
			return nil, fmt.Errorf("Decreasing %s", field)
		}
		prev = EffortTurnTimeout{soft, limit}
		result[effort] = prev
	}
	return result, nil
}

func parseRoles(raw any, efforts, workers, preference []string) (map[string]RoleTurnPolicy, error) {
	names := []string{"worker", "review", "exec", "plan_audit"}
	entries, err := schema.CheckKeys(raw, names, "model policy roles")
	if err != nil {
		return nil, err
	}
	roles := make(map[string]RoleTurnPolicy)
	for _, name := range names {
		row, err := schema.CheckKeys(entries[name], []string{"model", "effort"}, "model policy "+name)
		if err != nil {
			return nil, err
		}
		allowed := efforts
		if name == "worker" {
			allowed = workers
		}
		role := RoleTurnPolicy{AllowedEfforts: slices.Clone(allowed), ServiceTierPreference: slices.Clone(preference)}
		if row["effort"] != nil || name != "exec" {
			v, _ := row["effort"].(string)
			if !slices.Contains(allowed, v) {
				return nil, fmt.Errorf("Invalid %s effort: %v", name, row["effort"])
			}
			role.Effort = &v
		}
		if row["model"] != nil {
			v, err := schema.NonEmptyStr(row["model"], "model")
			if err != nil {
				return nil, err
			}
			role.Model = &v
		}
		if name == "plan_audit" && role.Model == nil {
			return nil, fmt.Errorf("Missing %s model", name)
		}
		roles[name] = role
	}
	return roles, nil
}

func Parse(data []byte) (ModelPolicy, error) {
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		return ModelPolicy{}, err
	}
	values, err := schema.CheckKeys(raw, []string{"schema_version", "reasoning_efforts", "worker_max_effort", "timeouts", "effort_turn_timeouts", "pool", "max_parallel_verifies", "service_tiers", "service_tier_preference", "roles", "worker_context"}, "model policy root")
	if err != nil {
		return ModelPolicy{}, err
	}
	if values["schema_version"] != 1 {
		return ModelPolicy{}, fmt.Errorf("Unsupported model policy schema_version")
	}
	// The vocabulary and escalation order are part of the wire protocol.
	efforts, err := schema.StrTuple(values["reasoning_efforts"], "reasoning_efforts")
	if err != nil || !slices.Equal(efforts, []string{"low", "medium", "high", "xhigh", "max"}) {
		return ModelPolicy{}, fmt.Errorf("Invalid reasoning_efforts")
	}
	limit, _ := values["worker_max_effort"].(string)
	capIndex := slices.Index(efforts, limit)
	if capIndex < 0 {
		return ModelPolicy{}, fmt.Errorf("Invalid worker_max_effort")
	}
	deadlines, err := timeouts(values["timeouts"])
	if err != nil {
		return ModelPolicy{}, err
	}
	rows, err := effortTimeouts(values["effort_turn_timeouts"], efforts)
	if err != nil {
		return ModelPolicy{}, err
	}
	if deadlines["detach_sec"] > deadlines["stalled_detach_sec"] {
		return ModelPolicy{}, fmt.Errorf("Expected timeouts.detach_sec <= timeouts.stalled_detach_sec")
	}
	pool, err := positiveLimits(values["pool"], "pool", "max_threads", "max_depth", "max_active_turns", "max_active_worker_turns", "soft_max_rss_mb")
	if err != nil {
		return ModelPolicy{}, err
	}
	if pool["max_active_worker_turns"] > pool["max_active_turns"] {
		return ModelPolicy{}, fmt.Errorf("pool.max_active_worker_turns exceeds pool.max_active_turns")
	}
	verifies, _ := values["max_parallel_verifies"].(int)
	if verifies < 1 || verifies > pool["max_active_turns"] {
		return ModelPolicy{}, fmt.Errorf("Expected integer 1 <= max_parallel_verifies <= pool.max_active_turns")
	}
	ctx, err := positiveLimits(values["worker_context"], "worker_context", "max_inline_bytes", "max_initial_bytes", "max_reads_per_round", "max_read_bytes_per_round", "max_total_read_bytes", "max_context_rounds")
	if err != nil {
		return ModelPolicy{}, err
	}
	if ctx["max_inline_bytes"] > ctx["max_initial_bytes"] {
		return ModelPolicy{}, fmt.Errorf("worker_context.max_inline_bytes exceeds max_initial_bytes")
	}
	if ctx["max_read_bytes_per_round"] > ctx["max_total_read_bytes"] {
		return ModelPolicy{}, fmt.Errorf("worker_context.max_read_bytes_per_round exceeds max_total_read_bytes")
	}
	tiers, err := schema.StrTuple(values["service_tiers"], "service_tiers")
	if err != nil || !slices.Equal(tiers, []string{"ultrafast", "fast", "default", "flex"}) {
		return ModelPolicy{}, fmt.Errorf("Invalid service_tiers")
	}
	preference, err := schema.StrTuple(values["service_tier_preference"], "service_tier_preference")
	if err != nil {
		return ModelPolicy{}, err
	}
	for _, tier := range preference {
		if !slices.Contains(tiers, tier) {
			return ModelPolicy{}, fmt.Errorf("Invalid service_tier_preference")
		}
	}
	roles, err := parseRoles(values["roles"], efforts, efforts[:capIndex+1], preference)
	if err != nil {
		return ModelPolicy{}, err
	}
	return ModelPolicy{
		ReasoningEfforts: efforts, ServiceTiers: tiers, Timeouts: deadlines, EffortTurnTimeouts: rows,
		Pool:                PoolConcurrencyPolicy{pool["max_threads"], pool["max_depth"], pool["max_active_turns"], pool["max_active_worker_turns"], pool["soft_max_rss_mb"]},
		MaxParallelVerifies: verifies, Roles: roles,
		WorkerContext: WorkerContextPolicy{ctx["max_inline_bytes"], ctx["max_initial_bytes"], ctx["max_reads_per_round"], ctx["max_read_bytes_per_round"], ctx["max_total_read_bytes"], ctx["max_context_rounds"]},
	}, nil
}
