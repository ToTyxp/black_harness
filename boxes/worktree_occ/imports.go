package worktree_occ

import (
	"fmt"
	"maps"
	"reflect"
	"slices"

	"bbx-go/vocab"
)

func chainMismatch(item map[string]any) error {
	return vocab.NewError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"].(string))
}

func checkStageSource(run, item map[string]any, oid string, pending map[string]any) (map[string]any, error) {
	generation, _ := item["generation"].(int)
	if _, ok := pending["old_staged_oid"]; ok {
		next, _ := pending["generation"].(int)
		generation = next - 1
	}
	var attempt map[string]any
	for _, row := range slices.Backward(commitRows(item["rounds"])) {
		if row["generation"] == generation {
			attempt = row
			break
		}
	}
	var round any
	if staged, _ := stagedValues(item); staged != "" {
		round = attempt["round_id"]
	}
	if attempt["ok"] != true || attempt["fence_ok"] != true || attempt["state"] != "finished" || attempt["owner_pid"] != nil || attempt["ended_at"] == nil ||
		attempt["base_sha"] != SliceBase(run, item) || !reflect.DeepEqual(attempt["spec"], item["spec"]) || attempt["spec_version"] != item["spec_version"] ||
		!slices.Equal(publicationIDs(attempt["full_commits"]), []string{oid}) || attempt["pinned_oid"] != oid || item["head_sha"] != oid || item["staged_round_id"] != round {
		return nil, chainMismatch(item)
	}
	return attempt, nil
}

func pendingCandidate(item, row, pending map[string]any, retiring bool) (bool, error) {
	match, err := MatchesRebaseRound(pending, row)
	return match && IsExport(row) && (retiring || (row["generation"] == item["generation"] && row["spec_version"] == item["spec_version"] && reflect.DeepEqual(row["spec"], item["spec"]))), err
}

func matchesImport(item map[string]any, base, head, imported string) bool {
	if head != base {
		return imported == head
	}
	return imported == "" || slices.Contains(RetiredImports(item), imported)
}

func importRef(run, item map[string]any) string {
	return ImportedRef(run["run_id"].(string), item["slice_id"].(string))
}

func PendingExport(repo string, run, item map[string]any, retiring bool) (map[string]any, error) {
	imported, err := RefOID(repo, importRef(run, item))
	if err != nil {
		return nil, err
	}
	pending, err := PendingRebase(item)
	if err != nil {
		return nil, err
	}
	head, _ := item["head_sha"].(string)
	if pending != nil {
		head, _ = pending["old_head_sha"].(string)
	}
	if matchesImport(item, SliceBase(run, item), head, imported) {
		return nil, nil
	}
	if pending != nil && imported != "" {
		for _, row := range slices.Backward(commitRows(item["rounds"])) {
			if row["pinned_oid"] != imported {
				continue
			}
			ok, err := pendingCandidate(item, row, pending, retiring)
			if err != nil {
				return nil, err
			}
			if !ok {
				continue
			}
			if retiring {
				err = AuditExportRetirement(repo, run, item, row)
			} else {
				_, err = AuditCandidate(repo, run, item, row)
			}
			return row, err
		}
	}
	return nil, chainMismatch(item)
}

func ImportCandidate(repo string, run, item, attempt map[string]any) (map[string]any, error) {
	pending, err := PendingRebase(item)
	if err != nil {
		return nil, err
	}
	if pending != nil {
		ok, err := pendingCandidate(item, attempt, pending, false)
		if err != nil {
			return nil, err
		}
		if !ok {
			return nil, vocab.NewError("rebase", "CANDIDATE_MISMATCH", item["slice_id"].(string))
		}
	}
	result, err := AuditCandidate(repo, run, item, attempt)
	if err != nil {
		return nil, err
	}
	return result, PublishRef(repo, importRef(run, item), attempt["pinned_oid"].(string))
}

func ResumeExport(repo string, run, item map[string]any) (map[string]any, error) {
	imported, err := PendingExport(repo, run, item, false)
	if err != nil {
		return nil, err
	}
	row := Latest(item)
	if row["pinned_oid"] != nil && row["fence_ok"] == nil && row["state"] == "finished" {
		result, err := ImportCandidate(repo, run, item, row)
		if err != nil {
			return nil, err
		}
		maps.Copy(row, result)
		return row, nil
	}
	return imported, nil
}

func importRoundFollows(item map[string]any, index int, row, following map[string]any, last bool) bool {
	upper, _ := following["generation"].(int)
	if _, manual := item["recovery"]; manual && !last {
		upper--
	}
	generation, _ := row["generation"].(int)
	return row["round_id"] == fmt.Sprintf("r%d", index+1) && generation > 0 && generation <= upper && (last || row["state"] != "started") &&
		SpecFollows(row, following) && (row["pinned_oid"] == nil || row["candidate_round_id"] != nil)
}

func InterruptedImport(repo string, run, item map[string]any) (string, error) {
	imported, err := RefOID(repo, importRef(run, item))
	if err != nil {
		return "", err
	}
	head, _ := item["head_sha"].(string)
	if matchesImport(item, SliceBase(run, item), head, imported) {
		return "", nil
	}
	rounds := commitRows(item["rounds"])
	following := item
	for index, row := range slices.Backward(rounds) {
		if imported == "" || (row["fence_ok"] == true && row["pinned_oid"] != nil && row["pinned_oid"] != imported) || !importRoundFollows(item, index, row, following, index == len(rounds)-1) {
			return "", chainMismatch(item)
		}
		claim, err := ClaimRetiredImport(repo, run, item, row, imported)
		if err != nil {
			return "", err
		}
		if claim != "" {
			if index > 0 && !SpecFollows(rounds[index-1], row) {
				return "", chainMismatch(item)
			}
			return imported, nil
		}
		following = row
	}
	for _, row := range rounds {
		if UnpinnedLegacyExport(item, row) {
			return "", vocab.NewError("audit", "GIT_FENCE_DENY", "Candidate round binding mismatch")
		}
	}
	return "", chainMismatch(item)
}

func RebaseSource(repo string, run, item map[string]any) (string, error) {
	staged, err := CheckedStage(repo, run, item, false)
	if err == nil && staged != "" {
		_, err = checkStageSource(run, item, staged, nil)
	}
	if err != nil {
		return "", err
	}
	imported, err := InterruptedImport(repo, run, item)
	if imported != "" {
		return "", vocab.NewError("rebase", "CANDIDATE_REBUILD_REQUIRED", item["slice_id"].(string))
	}
	return staged, err
}

func StageRecastSource(repo string, run, item, rebase map[string]any) (string, string, error) {
	oid, err := CheckedStage(repo, run, item, item["pending_recast"] != nil || len(rebase) > 0)
	if err != nil {
		return "", "", err
	}
	if oid == "" && len(rebase) == 0 {
		imported, err := InterruptedImport(repo, run, item)
		return "", imported, err
	}
	var attempt map[string]any
	if oid != "" {
		attempt, err = checkStageSource(run, item, oid, rebase)
		if err != nil {
			return "", "", err
		}
	}
	row, err := PendingExport(repo, run, item, true)
	if err == nil && attempt != nil {
		err = AuditRetirement(repo, run, item, attempt)
	}
	imported, _ := row["pinned_oid"].(string)
	return oid, imported, err
}
