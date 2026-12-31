package worktree_occ

import (
	"crypto/sha256"
	"fmt"
	"maps"
	"path/filepath"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func QualifiedMergeKey(target, identity, verified string) string {
	key := sha256.Sum256([]byte(target + "\x00" + identity))
	return fmt.Sprintf("%s.%x", verified, key[:12])
}

func hasEvidenceFields(row map[string]any, names ...string) bool {
	for _, name := range names {
		if row[name] == nil {
			return false
		}
	}
	return true
}

// Retired evidence is accepted only with its original types. It cannot
// supply fields in the live child or review record.
func stripRetired(row map[string]any, child bool) bool {
	for key, value := range row {
		switch key {
		case "parent_instance_id", "parent_plan_sha256":
			if _, ok := value.(string); value != nil && !ok {
				return false
			}
		case "parent_contract_version":
			if _, ok := value.(int); value != nil && !ok {
				return false
			}
		case "review_passed":
			if _, ok := value.(bool); !child || !ok {
				return false
			}
		case "review_out_path":
			if _, ok := value.(string); !child || value != nil && !ok {
				return false
			}
		default:
			continue
		}
		delete(row, key)
	}
	return true
}

func decodeChild(row map[string]any) (worktree.MergedChildRecord, bool) {
	child := worktree.MergedChildRecord{ChangedFiles: []string{}, MergeParents: []vocab.CommitOID{}}
	ok := hasEvidenceFields(row, "child_ref", "instance_id", "verified_sha", "parent_before", "parent_after") && stripRetired(row, true) && DecodeRecord(row, &child) == nil
	return child, ok
}

func ReceiptChild(record map[string]any) (worktree.MergedChildRecord, error) {
	row, _ := record["merged_child"].(map[string]any)
	child, ok := decodeChild(maps.Clone(row))
	if !ok {
		return worktree.MergedChildRecord{}, vocab.NewError("state", "BAD_BRANCH_SNAPSHOT", fmt.Sprint(record["target_ref"]))
	}
	return child, nil
}

func ReadMerge(path string) (map[string]any, error) {
	row, err := ReadJSON(path)
	if _, present := row["merged_child"]; !present {
		return row, err
	}
	child, err := ReceiptChild(row)
	if err != nil {
		return nil, err
	}
	row["merged_child"], err = RecordMap(child)
	return row, err
}

func MergeReceipt(path string, record map[string]any) (worktree.MergeReceipt, error) {
	bad := vocab.NewError("merge", "MERGE_RECORD_CONFLICT", path)
	if !hasEvidenceFields(record, "target_ref", "instance_id", "main_before", "main_after", "verified_sha", "run_ids", "slice_dispositions", "dest_ref") {
		return worktree.MergeReceipt{}, bad
	}
	row := maps.Clone(record)
	row["merge_record"] = path
	receipt := worktree.MergeReceipt{HotspotAdvisories: []string{}}
	if _, present := row["merged_child"]; present {
		child, err := ReceiptChild(row)
		if err != nil {
			return worktree.MergeReceipt{}, err
		}
		receipt.MergedChild = &child
		delete(row, "merged_child")
	}
	if timing, present := row["timing"]; present {
		values, _ := timing.(map[string]any)
		if !hasEvidenceFields(values, "child_gate_ms", "merge_construct_ms", "cas_checkout_ms") {
			return worktree.MergeReceipt{}, bad
		}
	}
	if err := DecodeRecord(row, &receipt); err != nil {
		return worktree.MergeReceipt{}, bad
	}
	return receipt, nil
}

// Only permanent receipts under the owner's Git or instance key prove retirement.
func MergeReceipts(records, target, verified string) ([]worktree.MergeReceipt, error) {
	files, err := Scan(records, verified+"*.json", false)
	if err != nil {
		return nil, err
	}
	var out []worktree.MergeReceipt
	for _, path := range files {
		row, err := ReadJSON(path)
		if err != nil {
			return nil, err
		}
		if row["target_ref"] != target {
			continue
		}
		receipt, err := MergeReceipt(path, row)
		if err != nil {
			return nil, err
		}
		if verified != "" && string(receipt.VerifiedSHA) != verified {
			continue
		}
		oid, err := vocab.ParseCommitOID(receipt.VerifiedSHA, "merge")
		if err != nil {
			return nil, err
		}
		base := strings.TrimSuffix(filepath.Base(path), ".json")
		if base == string(oid) || base == QualifiedMergeKey(target, receipt.InstanceID, string(oid)) {
			out = append(out, receipt)
		}
	}
	return out, nil
}
