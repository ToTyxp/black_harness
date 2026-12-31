package worktree_occ

import (
	"maps"
	"slices"

	"bbx-go/vocab"
)

func gcRecorded(value any) bool {
	switch v := value.(type) {
	case string:
		return v != ""
	case int:
		return v != 0
	case float64:
		return v != 0
	case bool:
		return v
	case map[string]any:
		return len(v) != 0
	case []any:
		return len(v) != 0
	}
	return false
}

func gcStopped(state string, last map[string]any) bool {
	_, owned := last["owner_pid"]
	return state == "ABORTED" && !owned && gcRecorded(last["ended_at"])
}

func gcStable(item map[string]any) (bool, error) {
	lease, _ := item["lease"].(map[string]any)
	state, _ := lease["state"].(string)
	last := Latest(item)
	stopped := gcStopped(state, last)
	released := (state == "ABORTED" || state == "ESCALATED" || state == "ABSORBED") && (len(last) == 0 || stopped)
	rebase, err := PendingRebase(item)
	return (item["ready"] == true || released) && (last["state"] != "started" || stopped) && !gcRecorded(item["pending_stage"]) && len(rebase) == 0 && !gcRecorded(item["pending_recast"]), err
}

func gcDisposed(run, merge map[string]any, sid string) bool {
	id := run["run_id"].(string)
	if !gcRunMerged(merge, id) {
		return true
	}
	if raw, present := merge["slice_dispositions"]; present {
		table, _ := raw.(map[string]any)
		row, _ := table[id].(map[string]any)
		return row[sid] == "engine_landed" || row[sid] == "coordinator_resolved"
	}
	landed, _ := run["landed"].(map[string]any)
	heads, _ := landed["slice_heads"].(map[string]any)
	_, recorded := heads[sid]
	return recorded
}

func gcBatchStable(run map[string]any, eligible bool) (bool, error) {
	pending, err := PendingLanding(run)
	if err != nil || pending != nil || !eligible {
		return false, err
	}
	items := run["slices"].(map[string]any)
	for _, sid := range slices.Sorted(maps.Keys(items)) {
		item, _ := items[sid].(map[string]any)
		if _, err := vocab.ParseSliceID(sid, "gc"); err != nil || item["slice_id"] != sid {
			return false, vocab.NewError("gc", "WORKER_PATH_DENY", sid)
		}
		ok, err := gcStable(item)
		if err != nil || !ok {
			return false, err
		}
	}
	return true, nil
}

// Git-only batches have no persistent worker clones. Ownership of staged,
// imported and prepared refs comes from the sealed run and merge receipt.
func gcBatchRefs(run, merge map[string]any, stable bool, owners map[string]gcRefOwner) bool {
	id := run["run_id"].(string)
	instance := run["instance_id"].(string)
	cleared := stable
	for sid, raw := range run["slices"].(map[string]any) {
		item := raw.(map[string]any)
		done := stable && gcDisposed(run, merge, sid)
		cleared = cleared && done
		staged, _ := item["staged_oid"].(string)
		head, _ := item["head_sha"].(string)
		owners[StagedRef(id, sid)] = gcRefOwner{instance, []string{staged}, done}
		owners[ImportedRef(id, sid)] = gcRefOwner{instance, append([]string{head}, RetiredImports(item)...), done}
	}
	owners[PreparedRef(run)] = gcRefOwner{instance, []string{PreparedOID(run)}, stable && (cleared || merge != nil)}
	return cleared
}
