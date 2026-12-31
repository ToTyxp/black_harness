package worktree_occ

import (
	"fmt"
	"maps"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func Preflight(events *worktree.WorkerEvents, repo, key string) error {
	if events != nil {
		id, err := events.Preflight(repo, key)
		if err != nil || id == "" {
			return vocab.NewError("ledger", "LEDGER_WRITE_FAILED", "")
		}
	}
	return nil
}

func PrepareBudget(item, attempt map[string]any, budget runner.BudgetEnvelope) error {
	wire, err := RecordMap(budget)
	if err != nil {
		return err
	}
	attempt["generation"] = item["generation"]
	attempt["attempt_no"] = item["attempts_used"].(int) + 1
	attempt["budget"] = wire
	attempt["attempt_state"] = "pending"
	attempt["attempt_states"] = map[string]any{}
	attempt["context_attempt_states"] = map[string]any{}
	return nil
}

func ContextID(base string, number int) string { return fmt.Sprintf("%s:ctx%d", base, number) }

func AllAttemptStates(attempt map[string]any) map[string]any {
	states := make(map[string]any)
	for _, key := range []string{"attempt_states", "context_attempt_states"} {
		batch, _ := attempt[key].(map[string]any)
		maps.Copy(states, batch)
	}
	return states
}

func SetAttemptState(attempt map[string]any, key, value string) {
	states := attempt["attempt_states"].(map[string]any)
	if _, ok := states[key]; !ok {
		states = attempt["context_attempt_states"].(map[string]any)
	}
	states[key] = value
}

// Persisted maps may have been sorted by key. Regenerate the opaque IDs
// using the port's numbering rule instead of relying on map iteration order.
func Authorizations(attempt map[string]any) ([]string, error) {
	base := attempt["budget"].(map[string]any)["attempt_id"].(string)
	tiers := len(attempt["attempt_states"].(map[string]any))
	count, _ := attempt["context_rounds"].(int)
	keys := make([]string, 0, tiers+count)
	for i := range tiers {
		key, err := runner.NextAttemptID(base, i)
		if err != nil {
			return nil, err
		}
		keys = append(keys, key)
	}
	for i := range count {
		keys = append(keys, ContextID(base, i+1))
	}
	return keys, nil
}

func Charged(attempt map[string]any) int {
	count := 0
	for _, value := range attempt["attempt_states"].(map[string]any) {
		if value != "unused" {
			count++
		}
	}
	return count
}

// UpdateUsage recomputes from the opening balance. Supplemental reads have
// their own authorizations and do not spend another logical worker attempt.
func UpdateUsage(item, attempt map[string]any) {
	if attempt["dispatch_kind"] != "worker" {
		return
	}
	used := Charged(attempt)
	item["attempts_used"] = attempt["attempt_no"].(int) - 1 + used
	attempt["attempt_state"] = "rejected"
	if _, reported := attempt["turn"]; reported {
		for key, value := range AllAttemptStates(attempt) {
			if value == "authorized" {
				SetAttemptState(attempt, key, "unknown")
			}
		}
		if used > 0 {
			attempt["attempt_state"] = "consumed"
		}
	} else if used > 0 {
		attempt["attempt_state"] = "reserved"
	}
}
