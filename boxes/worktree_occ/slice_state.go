package worktree_occ

import (
	"bbx-go/vocab"
)

func rowMap(value any) map[string]any {
	row, _ := value.(map[string]any)
	return row
}

func sliceRounds(item map[string]any) []any {
	rows, _ := item["rounds"].([]any)
	return rows
}

func EditsStripped(run, item map[string]any) bool {
	if _, ok := rowMap(item["spec"])["edits"]; ok {
		return false
	}
	id, _ := item["slice_id"].(string)
	_, manifestEdits := rowMap(rowMap(run["manifest"])[id])["edits"]
	if item["inline_edits"] == true || manifestEdits {
		return true
	}
	for _, round := range sliceRounds(item) {
		if _, ok := rowMap(rowMap(round)["spec"])["edits"]; ok {
			return true
		}
	}
	return false
}

func suppliedString(value any) bool {
	s, _ := value.(string)
	return s != ""
}

func MissingSpec(run, item map[string]any) []string {
	value := rowMap(item["spec"])
	var missing []string
	if !suppliedString(value["intent"]) && !suppliedString(value["plan"]) && !suppliedString(value["goal"]) {
		missing = append(missing, "intent")
	}
	if !suppliedString(value["verify_cmd"]) {
		missing = append(missing, "verify_cmd")
	}
	allowed, _ := rowMap(value["scope"])["allowed"].([]any)
	if len(allowed) == 0 {
		missing = append(missing, "scope")
	}
	if EditsStripped(run, item) {
		missing = append(missing, "edits")
	}
	return missing
}

func ItemFor(run map[string]any, sid string) (map[string]any, error) {
	item := rowMap(rowMap(run["slices"])[sid])
	if item == nil {
		return nil, vocab.NewError("state", "SLICE_NOT_FOUND", sid)
	}
	if item["ready"] != true {
		return nil, vocab.NewError("state", "SLICE_NOT_READY", sid)
	}
	return item, nil
}

func RequireRunOpen(run map[string]any, phase string) error {
	if run["landed"] == nil {
		journal, err := PendingLanding(run)
		if err != nil {
			return err
		}
		if journal == nil && !suppliedString(run["merged_verified_sha"]) {
			return nil
		}
	}
	id, _ := run["run_id"].(string)
	return vocab.NewError(phase, "RUN_CLOSED", id)
}

func PendingRebase(item map[string]any) (map[string]any, error) {
	legacy, pending := rowMap(item["pending_rebase"]), rowMap(item["pending_f3_rebase"])
	_, oldInLegacy := legacy["old_staged_oid"]
	_, oldInPending := pending["old_staged_oid"]
	if legacy != nil && (pending != nil || oldInLegacy) || pending != nil && !oldInPending {
		id, _ := item["slice_id"].(string)
		return nil, vocab.NewError("rebase", "REBASE_INTERRUPTED", id)
	}
	if legacy != nil {
		return legacy, nil
	}
	return pending, nil
}

func RequireOpen(run, item map[string]any, rebase, recast bool) error {
	if err := RequireRunOpen(run, "run"); err != nil {
		return err
	}
	id, _ := item["slice_id"].(string)
	if _, ok := rowMap(rowMap(run["partial_landed"])["slice_heads"])[id]; ok {
		return vocab.NewError("run", "SLICE_ALREADY_LANDED", id)
	}
	if !rebase && !recast && (suppliedString(item["staged_oid"]) || len(rowMap(item["pending_stage"])) > 0) {
		return vocab.NewError("run", "SLICE_ALREADY_STAGED", id)
	}
	if len(rowMap(item["pending_recast"])) > 0 && !recast {
		return vocab.NewError("run", "RECAST_INTERRUPTED", id)
	}
	pending, err := PendingRebase(item)
	if err != nil {
		return err
	}
	if len(pending) > 0 && !rebase {
		return vocab.NewError("run", "REBASE_INTERRUPTED", id)
	}
	return nil
}

func SliceBase(run, item map[string]any) string {
	if s, _ := item["base_sha"].(string); s != "" {
		return s
	}
	base, _ := run["base_sha"].(string)
	return base
}

func Latest(item map[string]any) map[string]any {
	rows := sliceRounds(item)
	if len(rows) == 0 {
		return nil
	}
	return rowMap(rows[len(rows)-1])
}

func StagedRound(item map[string]any) map[string]any {
	for _, raw := range sliceRounds(item) {
		row := rowMap(raw)
		if row["round_id"] == item["staged_round_id"] {
			return row
		}
	}
	return nil
}
