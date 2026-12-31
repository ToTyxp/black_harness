package worktree_occ

import (
	"fmt"
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func reviewBindings() []string { return []string{"reviewed_sha", "main_base_sha", "contract_version"} }

func reviewFields() []string {
	return []string{"gate_only_refresh", "frozen_objective_reviewed", "plan_sha256", "base_ref", "prior_reviewed_sha", "review_mode", "merged_child_count"}
}

func evidenceIndex(raw any, size int, child bool) (map[string]any, bool) {
	index, _ := raw.(map[string]any)
	allowed := []string{"instance_id", "parent_before", "changed_files", "merge_parents"}
	if !child {
		allowed = append(reviewBindings(), reviewFields()...)
	}
	for _, item := range index {
		row, _ := item.(map[string]any)
		if !stripRetired(row, child) {
			return nil, false
		}
		for key := range row {
			if !slices.Contains(allowed, key) {
				return nil, false
			}
		}
	}
	if len(index) != size {
		return nil, true
	}
	return index, true
}

func snapshotRows(row map[string]any, name string) ([]map[string]any, bool) {
	data, present := row[name]
	if !present {
		return nil, true
	}
	values, ok := data.([]any)
	if !ok {
		return nil, false
	}
	out := make([]map[string]any, 0, len(values))
	for _, value := range values {
		entry, ok := value.(map[string]any)
		if !ok {
			return nil, false
		}
		out = append(out, entry)
	}
	return out, true
}

func bindsReview(row, evidence map[string]any) bool {
	for _, key := range append(reviewBindings(), "review_mode", "prior_reviewed_sha", "merged_child_count") {
		if _, present := evidence[key]; present {
			for _, binding := range reviewBindings() {
				if evidence[binding] != row[binding] {
					return false
				}
			}
			break
		}
	}
	return true
}

func snapshotReviews(record map[string]any, children int) ([]worktree.BranchReviewRecord, bool) {
	rows, ok := snapshotRows(record, "reviews")
	index, valid := evidenceIndex(record["review_evidence"], len(rows), false)
	if !ok || !valid {
		return nil, false
	}
	reviews := make([]worktree.BranchReviewRecord, 0, len(rows))
	for _, raw := range rows {
		row := maps.Clone(raw)
		if !hasEvidenceFields(row, "round", "contract_version", "reviewed_sha", "main_base_sha", "diff_stat", "out_path", "verdict", "intent_aligned") || !stripRetired(row, false) {
			return nil, false
		}
		evidence, _ := index[fmt.Sprint(row["round"])].(map[string]any)
		if bindsReview(row, evidence) {
			for _, key := range reviewFields() {
				if v, present := evidence[key]; present {
					if key == "merged_child_count" {
						if n, ok := v.(int); !ok || n < 0 || n > children {
							v = 0
						}
					}
					row[key] = v
				}
			}
		}
		review := worktree.BranchReviewRecord{BaseRef: vocab.MainRef}
		if DecodeRecord(row, &review) != nil {
			return nil, false
		}
		reviews = append(reviews, review)
	}
	return reviews, true
}

func childEvidenceStrings(v any) bool {
	items, ok := v.([]any)
	for _, item := range items {
		if _, ok := item.(string); !ok {
			return false
		}
	}
	return ok
}

func childEvidenceKey(row map[string]any) string {
	return fmt.Sprint(row["verified_sha"], ":", row["parent_after"])
}

func snapshotChildren(record map[string]any) ([]worktree.MergedChildRecord, bool) {
	rows, ok := snapshotRows(record, "merged_children")
	index, valid := evidenceIndex(record["child_evidence"], len(rows), true)
	if !ok || !valid {
		return nil, false
	}
	counts := map[string]int{}
	for _, row := range rows {
		counts[childEvidenceKey(row)]++
	}
	children := make([]worktree.MergedChildRecord, 0, len(rows))
	for _, raw := range rows {
		row := maps.Clone(raw)
		key := childEvidenceKey(row)
		if counts[key] > 1 {
			key += ":" + fmt.Sprint(row["instance_id"])
		}
		entry, _ := index[key].(map[string]any)
		if entry != nil && entry["instance_id"] == row["instance_id"] && entry["parent_before"] == row["parent_before"] && childEvidenceStrings(entry["changed_files"]) && childEvidenceStrings(entry["merge_parents"]) {
			row["changed_files"] = entry["changed_files"]
			row["merge_parents"] = entry["merge_parents"]
		}
		child, valid := decodeChild(row)
		if !valid {
			return nil, false
		}
		children = append(children, child)
	}
	return children, true
}
