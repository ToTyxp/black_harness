package worktree_occ

import (
	"maps"
	"reflect"
	"slices"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

// In-memory manifests have typed rows. Persisted records use JSON arrays.
func candidateList(value any) []any {
	switch rows := value.(type) {
	case []any:
		return rows
	case []map[string]any:
		result := make([]any, len(rows))
		for i, row := range rows {
			result[i] = row
		}
		return result
	case []string:
		result := make([]any, len(rows))
		for i, row := range rows {
			result[i] = row
		}
		return result
	}
	return nil
}
func candidateString(value any) string { s, _ := value.(string); return s }

func RequirePins(attempt map[string]any) ([]any, error) {
	raw, ok := attempt["dynamic_read_pins"]
	if !ok {
		return nil, vocab.NewError("audit", "CANDIDATE_REBUILD_REQUIRED", "Run a fresh worker on the frozen base")
	}
	return candidateList(raw), nil
}

func InheritPins(attempt, source map[string]any, resolved []string) error {
	from, err := RequirePins(source)
	if err != nil {
		return err
	}
	inheritKnownPins(attempt, from, resolved)
	return nil
}

func inheritKnownPins(attempt map[string]any, from []any, resolved []string) {
	pins := candidateList(attempt["dynamic_read_pins"])
	for _, pin := range from {
		path := pin.(map[string]any)["path"].(string)
		if !slices.Contains(resolved, path) && !slices.ContainsFunc(pins, func(v any) bool { return reflect.DeepEqual(v, pin) }) {
			pins = append(pins, maps.Clone(pin.(map[string]any)))
		}
	}
	attempt["dynamic_read_pins"] = pins
}

func Exporter(item, attempt map[string]any) (map[string]any, error) {
	for _, entry := range candidateList(item["rounds"]) {
		row := entry.(map[string]any)
		if row["round_id"] != attempt["candidate_round_id"] {
			continue
		}
		if row["pinned_oid"] == attempt["pinned_oid"] && row["base_sha"] == attempt["base_sha"] && row["dispatch_kind"] == "worker" {
			return row, nil
		}
		break
	}
	return nil, vocab.NewError("audit", "GIT_FENCE_DENY", "Candidate round binding mismatch")
}

func EditsChanged(frozen, current map[string]any) (bool, error) {
	a, hasA := frozen["edits"]
	b, hasB := current["edits"]
	if !hasA || !hasB {
		return hasA != hasB, nil
	}
	left, err := batchedits.ParseBatchEdits(candidateList(a), false)
	if err != nil {
		return false, vocab.NewError("audit", "CANDIDATE_REBUILD_REQUIRED", err.Error())
	}
	right, err := batchedits.ParseBatchEdits(candidateList(b), false)
	if err != nil {
		return false, vocab.NewError("audit", "CANDIDATE_REBUILD_REQUIRED", err.Error())
	}
	return !reflect.DeepEqual(left, right), nil
}

func Owner(item, attempt, run map[string]any) (map[string]any, error) {
	if _, err := RequirePins(attempt); err != nil {
		return nil, err
	}
	original, err := Exporter(item, attempt)
	if err != nil {
		return nil, err
	}
	if _, err = RequirePins(original); err != nil {
		return nil, err
	}
	if _, found := original["candidate_delta"]; found && !EditsStripped(run, item) {
		changed, err := EditsChanged(original["spec"].(map[string]any), item["spec"].(map[string]any))
		if err != nil {
			return nil, err
		}
		if !changed {
			return original, nil
		}
	}
	return nil, vocab.NewError("audit", "CANDIDATE_REBUILD_REQUIRED", "Run the current specification again")
}

func reusableRound(row, item, attempt map[string]any) bool {
	return row["dispatch_kind"] == "worker" && row["fence_ok"] == true && row["pinned_oid"] == item["head_sha"] && row["base_sha"] == attempt["base_sha"] && candidateString(row["candidate_round_id"]) != ""
}

func Reuse(item, attempt map[string]any) error {
	for _, entry := range slices.Backward(candidateList(item["rounds"])) {
		row := entry.(map[string]any)
		if !reusableRound(row, item, attempt) {
			continue
		}
		original, err := Owner(item, row, nil)
		if err != nil {
			return err
		}
		// Owner has already established both pin receipts.
		inheritKnownPins(attempt, candidateList(original["dynamic_read_pins"]), nil)
		if row["round_id"] != original["round_id"] {
			inheritKnownPins(attempt, candidateList(row["dynamic_read_pins"]), nil)
		}
		attempt["pinned_oid"], attempt["candidate_round_id"] = original["pinned_oid"], original["round_id"]
		return nil
	}
	if attempt["dispatch_kind"] == "reverify" {
		return vocab.NewError("reverify", "NO_COMPLETED_CANDIDATE", "")
	}
	return nil
}

func RetiredImports(item map[string]any) []string {
	var oids []string
	for _, oid := range candidateList(item["retired_imports"]) {
		oids = append(oids, oid.(string))
	}
	for _, entry := range candidateList(item["recasts"]) {
		row := entry.(map[string]any)
		if old := candidateString(row["abandoned_imported_oid"]); old != "" {
			oids = append(oids, old)
		}
		if row["previous_head_source"] == "imported_ref" {
			oids = append(oids, row["previous_head_sha"].(string))
		}
	}
	return oids
}
