package protocol

import (
	"encoding/json"
	"math/big"
	"slices"
	"strconv"
	"time"

	"bbx-go/contracts/ports/runner"
)

// TurnUsage belongs to a single routed turn. Children supplies a frozen snapshot,
// so a spawn becomes visible to subsequent usage reports immediately.
type TurnUsage struct {
	counts                                                                [3]big.Int
	Started, Dispatched, FirstOutput, FirstMessage, Finished, LastUpdated time.Time
	QueueWaitMS                                                           float64
	rootOutput                                                            big.Int
	Effort, Model, Sandbox, RequestedTier, ResolvedTier                   *string
	PolicyID, LastDenialRule, LastToolKind                                string
	DenialRules                                                           []string
	Children                                                              func() map[string]bool
	Compactions                                                           map[[2]string]int
	ApprovalGreen, ApprovalRed                                            int
	Steps                                                                 map[[2]string]struct{}
	totals                                                                map[string][3]*big.Int
}

func NewTurnUsage(effort *string, children func() map[string]bool, requestedTier, model, sandbox *string, policyID string) *TurnUsage {
	return &TurnUsage{
		Started: time.Now(), Effort: effort, Children: children, RequestedTier: requestedTier, Model: model, Sandbox: sandbox,
		PolicyID: policyID, LastToolKind: "none", DenialRules: []string{},
		totals: map[string][3]*big.Int{}, Steps: map[[2]string]struct{}{}, Compactions: map[[2]string]int{},
	}
}

// StartAttempt resets only the per-attempt decode window, never the ledger.
func (u *TurnUsage) StartAttempt() {
	u.Dispatched = time.Now()
	u.FirstOutput = time.Time{}
	u.FirstMessage = time.Time{}
	u.Finished = time.Time{}
	u.rootOutput.SetInt64(0)
}

func (u *TurnUsage) RecordStream(method string, params Message) {
	if u.Dispatched.IsZero() || !u.FirstMessage.IsZero() {
		return
	}
	switch method {
	case "item/agentMessage/delta", "item/reasoning/textDelta", "item/reasoning/summaryTextDelta", "item/plan/delta":
	default:
		return
	}
	delta, _ := params["delta"].(string)
	if _, ok := params["itemId"].(string); !ok || delta == "" {
		return
	}
	now := time.Now()
	if u.FirstOutput.IsZero() {
		u.FirstOutput = now
	}
	if method == "item/agentMessage/delta" {
		u.FirstMessage = now
	}
}

func (u *TurnUsage) RecordDenial(rule string) {
	u.ApprovalRed++
	u.LastDenialRule = rule
	if rule != "" && !slices.Contains(u.DenialRules, rule) {
		u.DenialRules = append(u.DenialRules, rule)
	}
}

// The strict JSON decoder preserves integers outside machine range.
// Keep both the per-thread totals and the sums exact across attempts.
func tokenCount(raw any) *big.Int {
	switch n := raw.(type) {
	case int:
		return big.NewInt(int64(max(n, 0)))
	case json.Number:
		if v, ok := new(big.Int).SetString(string(n), 10); ok && v.Sign() >= 0 {
			return v
		}
	}
	return new(big.Int)
}

func tokenValue(v *big.Int) any {
	if v.IsInt64() {
		return int(v.Int64())
	}
	return json.Number(v.String())
}

func usageCounts(values Message) [3]*big.Int {
	return [3]*big.Int{tokenCount(values["inputTokens"]), tokenCount(values["cachedInputTokens"]), tokenCount(values["outputTokens"])}
}

func (u *TurnUsage) Update(sid string, usage Message) {
	last, hasLast := usage["last"].(Message)
	total, hasTotal := usage["total"].(Message)
	if !hasLast && !hasTotal {
		return
	}
	var delta [3]*big.Int
	if hasTotal {
		counts := usageCounts(total)
		previous, found := u.totals[sid]
		if found && slices.EqualFunc(counts[:], previous[:], func(a, b *big.Int) bool { return a.Cmp(b) == 0 }) {
			return
		}
		u.totals[sid] = counts
		delta = counts
		if found {
			for i, value := range counts {
				delta[i] = new(big.Int).Sub(value, previous[i])
				if delta[i].Sign() < 0 {
					delta[i].SetInt64(0)
				}
			}
		}
	}
	if hasLast {
		delta = usageCounts(last)
	}
	for i, n := range delta {
		u.counts[i].Add(&u.counts[i], n)
	}
	if _, child := u.Children()[sid]; !child {
		u.rootOutput.Add(&u.rootOutput, delta[2])
	}
	u.LastUpdated = time.Now()
}

func isToolStep(kind string) bool {
	switch kind {
	case "agentMessage", "userMessage", "reasoning", "plan", "enteredReviewMode", "exitedReviewMode":
		return false
	}
	return true
}

func (u *TurnUsage) RecordStep(sid string, params, item Message) {
	kind, ok := item["type"].(string)
	id, hasID := item["id"].(string)
	if !ok || !hasID || !isToolStep(kind) {
		return
	}
	step := [2]string{sid, id}
	if _, seen := u.Steps[step]; seen {
		return
	}
	u.Steps[step] = struct{}{}
	if kind == "contextCompaction" {
		key := [2]string{sid, ""}
		if turn := TurnID(params); turn != nil {
			key[1] = *turn
		}
		u.Compactions[key]++
	} else if slices.Contains(runner.ValidToolKinds(), kind) {
		u.LastToolKind = kind
	} else {
		u.LastToolKind = "other"
	}
}

// Round the binary input directly to three decimal places, as Python round does.
func threePlaces(v float64) float64 {
	rounded, _ := strconv.ParseFloat(strconv.FormatFloat(v, 'f', 3, 64), 64)
	return rounded
}

func optional[T any](v *T) any {
	if v == nil {
		return nil
	}
	return *v
}

func (u *TurnUsage) Snapshot(final bool) Message {
	now := time.Now()
	if final && u.Finished.IsZero() {
		u.Finished = now
	}
	end := u.Finished
	if end.IsZero() {
		end = now
	}
	elapsed := max(end.Sub(u.Started).Seconds(), 0)
	compactions := 0
	for _, count := range u.Compactions {
		compactions += count
	}
	out := Message{
		"queue_wait_ms": u.QueueWaitMS, "ttft_ms": nil, "decode_ms": nil, "decode_tok_per_sec": nil,
		"input_tokens": tokenValue(&u.counts[0]), "cached_input_tokens": tokenValue(&u.counts[1]), "output_tokens": tokenValue(&u.counts[2]),
		"tok_per_sec": nil, "cache_hit_rate": nil, "step_count": len(u.Steps), "elapsed_sec": elapsed,
		"last_tool_kind": u.LastToolKind, "subagent_spawns": len(u.Children()), "compaction_count": compactions,
		"approval_green": u.ApprovalGreen, "approval_red": u.ApprovalRed, "policy_id": u.PolicyID,
		"last_denial_rule": u.LastDenialRule, "denial_rules": slices.Clone(u.DenialRules), "effort": optional(u.Effort),
	}
	if !u.FirstOutput.IsZero() && !u.Dispatched.IsZero() {
		out["ttft_ms"] = threePlaces(max(u.FirstOutput.Sub(u.Dispatched).Seconds(), 0) * 1000)
	}
	if !u.FirstMessage.IsZero() {
		decode := max(end.Sub(u.FirstMessage).Seconds(), 0)
		out["decode_ms"] = threePlaces(decode * 1000)
		if decode > 0 && u.rootOutput.Sign() > 0 {
			v, _ := u.rootOutput.Float64()
			out["decode_tok_per_sec"] = threePlaces(v / decode)
		}
	}
	if !u.LastUpdated.IsZero() {
		v, _ := u.counts[2].Float64()
		out["tok_per_sec"] = threePlaces(v / max(elapsed, 0.001))
	}
	if u.counts[0].Sign() > 0 {
		out["cache_hit_rate"], _ = new(big.Rat).SetFrac(&u.counts[1], &u.counts[0]).Float64()
	}
	if u.Model != nil && *u.Model != "" {
		out["model"] = *u.Model
	}
	if u.Sandbox != nil && *u.Sandbox != "" {
		out["sandbox"] = *u.Sandbox
	}
	if u.RequestedTier != nil {
		out["requested_tier"] = *u.RequestedTier
	}
	if u.ResolvedTier != nil {
		out["resolved_tier"] = *u.ResolvedTier
	}
	return out
}
