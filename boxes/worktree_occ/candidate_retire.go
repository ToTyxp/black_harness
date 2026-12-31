package worktree_occ

import (
	"maps"
	"slices"
	"strings"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/vocab"
)

func IsExport(row map[string]any) bool {
	if row["dispatch_kind"] != "worker" || row["candidate_round_id"] != row["round_id"] {
		return false
	}
	turn, _ := row["turn"].(map[string]any)
	_, pins := row["dynamic_read_pins"]
	partial := turn["worker_state"] == "blocked" && !pins && len(candidateList(turn["deliverables"])) > 0
	return turn["ok"] == true && (turn["worker_state"] == "completed" || partial)
}

func retirementMismatch(item map[string]any) error {
	return vocab.NewError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"].(string))
}

func checkRetiredChanges(repo, base, tip string, scope map[string]any, declared map[string]string) error {
	entries, err := Changes(repo, base, tip)
	if err != nil {
		return err
	}
	if !retiredPathsMatch(entries, declared) {
		return vocab.NewError("audit", "GIT_FENCE_DENY", "Candidate paths differ from the worker manifest")
	}
	if err := hooks.CheckChanges(entries, scope, candidateGitAccess(repo), tip); err != nil {
		return candidateFence("audit", err)
	}
	return nil
}

// The retired workspace format has no frozen blob delta. It can only
// establish ownership for withdrawal, never authority to reuse or publish.
func auditLegacyExport(repo string, run, item, original map[string]any) error {
	if _, ok := original["candidate_delta"]; ok {
		return retirementMismatch(item)
	}
	if err := CheckOrigin(repo, run, item, original, true); err != nil {
		return err
	}
	scope := original["spec"].(map[string]any)["scope"].(map[string]any)
	declared, err := candidateOperations(original["turn"].(map[string]any)["deliverables"], scope, "audit", true)
	if err != nil {
		return err
	}
	return checkRetiredChanges(repo, original["base_sha"].(string), original["pinned_oid"].(string), scope, declared)
}

func AuditExportRetirement(repo string, run, item, original map[string]any) error {
	if !IsExport(original) {
		return vocab.NewError("audit", "GIT_FENCE_DENY", "Candidate round binding mismatch")
	}
	if _, ok := original["dynamic_read_pins"]; !ok {
		return auditLegacyExport(repo, run, item, original)
	}
	if err := CheckOrigin(repo, run, item, original, false); err != nil {
		return err
	}
	if _, err := auditCandidateDelta(repo, original, original); err != nil {
		return err
	}
	return CheckInlineExport(repo, original)
}

func UnpinnedLegacyExport(item, row map[string]any) bool {
	_, retired := item["retired_workspace"]
	_, oid := row["pinned_oid"]
	_, pins := row["dynamic_read_pins"]
	_, delta := row["candidate_delta"]
	id, bound := row["candidate_round_id"]
	turn, _ := row["turn"].(map[string]any)
	return retired && !oid && !pins && !delta && row["dispatch_kind"] == "worker" && len(candidateList(turn["deliverables"])) > 0 && (!bound || id == row["round_id"])
}

func interruptedExport(row map[string]any, unpinned, reset bool) bool {
	if row["fence_ok"] != nil || row["ok"] != false || row["staged"] != false || row["head_sha"] != row["expected_head_sha"] {
		return false
	}
	if row["state"] == "started" {
		return true
	}
	if _, owned := row["owner_pid"]; owned || row["state"] != "finished" {
		return false
	}
	if reset && (row["reason"] == "SLICE_RECAST" || row["reason"] == "SLICE_REBASED") {
		return true
	}
	failure, _ := row["recovery_error"].(map[string]any)
	return row["reason"] == "ROUND_INTERRUPTED" && (unpinned || len(failure) > 0) && candidateString(row["ended_at"]) != ""
}

func currentInterruptedExport(run, item, attempt map[string]any) bool {
	generation, _ := attempt["generation"].(int)
	latest, _ := item["generation"].(int)
	return interruptedExport(attempt, false, false) && generation > 0 && generation <= latest && attempt["base_sha"] == SliceBase(run, item) && attempt["head_sha"] == item["head_sha"]
}

func AuditInterruptedExport(repo string, run, item, attempt map[string]any, phase string) (string, error) {
	if !currentInterruptedExport(run, item, attempt) {
		return "", vocab.NewError(phase, "CANDIDATE_MISMATCH", item["slice_id"].(string))
	}
	if err := AuditExportRetirement(repo, run, item, attempt); err != nil {
		return "", err
	}
	return attempt["pinned_oid"].(string), nil
}

// Later resets can only move between bare bases without another publication.
func resetExport(repo string, run, item, row map[string]any) (bool, error) {
	base := SliceBase(run, item)
	if item["head_sha"] != base || row["generation"].(int) >= item["generation"].(int) {
		return false, nil
	}
	old := row["base_sha"].(string)
	if old != base {
		if ok, err := Ancestor(repo, old, base); err != nil || !ok {
			return false, err
		}
	}
	head := base
	for _, v := range slices.Backward(candidateList(item["rebases"])) {
		if base == old {
			break
		}
		entry := v.(map[string]any)
		if entry["target_tip"] != base || head != base {
			return false, nil
		}
		base, head = candidateString(entry["old_base_sha"]), candidateString(entry["old_head_sha"])
		if base == old && head == row["head_sha"] {
			return true, nil
		}
	}
	if base != old || head != base {
		return false, nil
	}
	for _, v := range candidateList(item["recasts"]) {
		entry := v.(map[string]any)
		if entry["previous_head_sha"] == row["head_sha"] && entry["previous_head_source"] == "ledger" {
			return true, nil
		}
	}
	return false, nil
}

func matchesRetiredImport(run, item, row map[string]any, imported string, unpinned, reset bool) bool {
	if row["fence_ok"] == true {
		_, owned := row["owner_pid"]
		commits := candidateList(row["full_commits"])
		return reset && !unpinned && row["state"] == "finished" && candidateString(row["ended_at"]) != "" && !owned && row["head_sha"] == imported && len(commits) == 1 && commits[0] == imported
	}
	current := row["base_sha"] == SliceBase(run, item) && row["head_sha"] == item["head_sha"]
	return (current || reset) && interruptedExport(row, unpinned, reset)
}

func ClaimRetiredImport(repo string, run, item, row map[string]any, imported string) (string, error) {
	oid, pinned := row["pinned_oid"]
	if !pinned {
		if !UnpinnedLegacyExport(item, row) {
			return "", nil
		}
		raw, err := Output(repo, "cat-file", "commit", imported)
		if err != nil {
			return "", err
		}
		trailers := hooks.Trailers()
		stamp := trailers[len(trailers)-1] + ": " + row["round_id"].(string)
		if !slices.Contains(strings.Split(string(raw), "\n"), stamp) {
			return "", nil
		}
		// Bind only this proof; never restore missing evidence in the ledger.
		row = maps.Clone(row)
		row["pinned_oid"], row["candidate_round_id"] = imported, row["round_id"]
	} else if oid != imported || row["candidate_round_id"] != row["round_id"] {
		return "", nil
	}
	reset, err := resetExport(repo, run, item, row)
	if err != nil {
		return "", err
	}
	if !matchesRetiredImport(run, item, row, imported, !pinned, reset) {
		return "", vocab.NewError("recast", "CANDIDATE_MISMATCH", item["slice_id"].(string))
	}
	if err := AuditExportRetirement(repo, run, item, row); err != nil {
		return "", err
	}
	return imported, nil
}

func AuditRetirement(repo string, run, item, attempt map[string]any) error {
	if _, pinned := attempt["dynamic_read_pins"]; pinned {
		_, err := AuditCandidate(repo, run, item, attempt)
		return err
	}
	original, err := Exporter(item, attempt)
	if err != nil {
		return err
	}
	_, pins := original["dynamic_read_pins"]
	_, delta := attempt["candidate_delta"]
	_, authority := attempt["runner_authority"]
	if pins || delta || original["round_id"] != attempt["round_id"] && (attempt["dispatch_kind"] != "reverify" || authority || original["fence_ok"] != true || original["state"] != "finished") {
		return retirementMismatch(item)
	}
	return AuditExportRetirement(repo, run, item, original)
}

func retiredPathsMatch(entries []hooks.Change, declared map[string]string) bool {
	for _, entry := range entries {
		if _, ok := declared[entry.Path]; !ok {
			return false
		}
	}
	return len(entries) == len(declared)
}
