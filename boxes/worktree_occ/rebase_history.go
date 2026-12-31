package worktree_occ

import (
	"fmt"
	"os"
	"path/filepath"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func hasRoundField(row map[string]any, key string) bool { _, ok := row[key]; return ok }
func roundInt(value any) int                            { n, _ := value.(int); return n }
func roundList(value any) []any                         { rows, _ := value.([]any); return rows }

// A contiguous prefix of replay rounds proves which generation owns the
// interrupted export. Later denials can account for time, never a new owner.
func rebaseEnd(item, pending map[string]any) (int, error) {
	rounds := roundList(item["rounds"])
	start := 0
	for start < len(rounds) && roundInt(roundObject(rounds[start])["generation"]) < roundInt(pending["generation"]) {
		start++
	}
	end := start
	for end < len(rounds) {
		row := roundObject(rounds[end])
		match, err := MatchesRebaseRound(pending, row)
		if err != nil {
			return 0, err
		}
		if !match || !hasRoundField(row, "dynamic_read_pins") || row["round_id"] != fmt.Sprintf("r%d", end+1) || roundInt(row["generation"]) <= 0 || roundInt(row["spec_version"]) <= 0 {
			break
		}
		end++
	}
	if end == start {
		return 0, vocab.NewError("recast", "STAGED_CHAIN_MISMATCH", roundText(item["slice_id"]))
	}
	return end, nil
}

func matchesRejectedAttempt(used, number any) bool {
	balance, validBalance := jsonstrict.IntegerValue(used)
	attempt, validAttempt := jsonstrict.IntegerValue(number)
	return validBalance && validAttempt && attempt.Compare(balance.AddInt(1)) == 0
}

func rejectedWorker(row, turn, metrics map[string]any, used any) bool {
	states := roundObject(row["attempt_states"])
	return row["dispatch_kind"] == "worker" && !hasRoundField(row, "pinned_oid") && !hasRoundField(row, "candidate_round_id") &&
		row["fence_ok"] == nil && row["attempt_state"] == "rejected" && states != nil && len(states) == 0 && matchesRejectedAttempt(used, row["attempt_no"]) &&
		turn["ok"] == false && turn["worker_state"] == nil && turn["reason"] == row["reason"] && metrics["turn_started"] != true &&
		emptyRoundList(metrics["authorized_attempt_ids"]) && emptyRoundList(metrics["started_attempt_ids"]) && emptyRoundList(metrics["unknown_attempt_ids"])
}

func emptyRoundList(value any) bool {
	rows, ok := value.([]any)
	return ok && len(rows) == 0
}

func rejectedReverify(row, turn map[string]any, base, head, sourceID string) bool {
	failure := roundObject(row["failure"])
	return head != base && row["pinned_oid"] == head && row["candidate_round_id"] == sourceID && row["fence_ok"] == false &&
		failure["phase"] == "audit" && failure["code"] == row["reason"] &&
		!hasRoundField(row, "runner_authority") && !hasRoundField(row, "attempt_states") && !hasRoundField(row, "attempt_state") &&
		!hasRoundField(row, "budget") && roundText(row["lease_id"]) != "" && turn["ok"] == true && turn["worker_state"] == "completed" && len(roundObject(turn["metrics"])) == 0
}

func rejectedRound(row map[string]any, base, head, sourceID string, used any) bool {
	turn := roundObject(row["turn"])
	metrics := roundObject(turn["metrics"])
	if row["state"] != "finished" || roundText(row["ended_at"]) == "" || hasRoundField(row, "owner_pid") || row["ok"] != false ||
		row["staged"] != false || roundText(row["reason"]) == "" || row["base_sha"] != base || row["expected_head_sha"] != head || row["head_sha"] != head ||
		!emptyRoundList(row["delta_commits"]) || metrics == nil || ResultUnknown(turn) || !emptyRoundList(turn["deliverables"]) ||
		!emptyRoundList(turn["started_attempt_ids"]) || turn["pool_instance_id"] != nil || turn["turn_id"] != nil {
		return false
	}
	for _, key := range []string{"dynamic_read_pins", "context_attempt_states", "context_rounds", "candidate_delta", "full_commits", "verify", "local_verify", "join_verify"} {
		if hasRoundField(row, key) {
			return false
		}
	}
	if row["dispatch_kind"] == "reverify" {
		return rejectedReverify(row, turn, base, head, sourceID)
	}
	return rejectedWorker(row, turn, metrics, used)
}

func recoveryMatches(run, item, pending map[string]any) (bool, error) {
	recovery := roundObject(item["recovery"])
	generation := roundInt(recovery["generation"])
	if generation < 1 || generation >= roundInt(pending["generation"]) {
		return false, nil
	}
	first := roundObject(roundList(item["rounds"])[0])
	if roundInt(first["generation"]) < generation {
		return false, nil
	}
	spec := roundObject(first["spec"])
	if first["generation"] == generation {
		if first["lease_id"] != recovery["lease_id"] || roundObject(first["budget"])["attempt_id"] != recovery["attempt_id"] {
			return false, nil
		}
	} else {
		if !UnstartedRecovery(item) {
			return false, nil
		}
		var ticket struct {
			Scope []string `json:"write_scope"`
		}
		if err := DecodeRecord(map[string]any{"write_scope": recovery["write_scope"]}, &ticket); err != nil {
			return false, err
		}
		scope, err := CheckScope(ticket.Scope, nil)
		if err != nil || len(scope) == 0 {
			return false, err
		}
		spec = map[string]any{"scope": map[string]any{"allowed": recovery["write_scope"]}}
	}
	submitted := map[string]any{"slice_id": item["slice_id"], "lease": recovery, "generation": generation, "spec": spec}
	_, err := RequireOwner(run, submitted, roundText(recovery["lease_id"]), "ESCALATED")
	return err == nil, err
}

func matchesRecasts(item, pending map[string]any, count int, lastReset any) bool {
	head := pending["old_head_sha"]
	if count == 0 {
		return item["head_sha"] == head
	}
	history := roundList(item["recasts"])
	if count > len(history) || item["recast_after_round_id"] != lastReset {
		return false
	}
	for _, entry := range history[len(history)-count:] {
		record := roundObject(entry)
		if record["previous_head_sha"] != head || record["previous_head_source"] != "ledger" && record["previous_head_source"] != "imported_ref" {
			return false
		}
		head = pending["old_base_sha"]
	}
	return item["head_sha"] == head
}

func matchesHistory(run, item, pending map[string]any, end int, sourceID string) (bool, error) {
	rounds := roundList(item["rounds"])
	base, head := roundText(pending["old_base_sha"]), roundText(pending["old_head_sha"])
	step := 0
	if hasRoundField(run, "request") && end < len(rounds) {
		if valid, err := recoveryMatches(run, item, pending); !valid || err != nil {
			return false, err
		}
		step = 1
	}
	previous := roundObject(rounds[end-1])
	seen := map[string]bool{}
	for _, raw := range rounds[:end] {
		seen[roundText(roundObject(raw)["lease_id"])] = true
	}
	count := 0
	var lastReset any
	for i, raw := range rounds[end:] {
		row := roundObject(raw)
		key := roundText(row["lease_id"])
		if row["round_id"] != fmt.Sprintf("r%d", end+i+1) || !SpecFollows(previous, row) || hasRoundField(row, "lease_id") && seen[key] {
			return false, nil
		}
		gap := roundInt(row["generation"]) - roundInt(previous["generation"]) - step
		if gap < 0 {
			return false, nil
		}
		if gap > 0 {
			head = base
			count += gap
			lastReset = previous["round_id"]
		}
		if !rejectedRound(row, base, head, sourceID, item["attempts_used"]) {
			return false, nil
		}
		seen[key] = true
		previous = row
	}
	remaining := roundInt(item["generation"]) - roundInt(previous["generation"])
	if remaining > 0 {
		lastReset = previous["round_id"]
	}
	return remaining >= 0 && SpecFollows(previous, item) && matchesRecasts(item, pending, count+remaining, lastReset), nil
}

func retirementMatches(repo string, run, item, pending map[string]any) (bool, error) {
	end, err := rebaseEnd(item, pending)
	if err != nil {
		return false, err
	}
	generation := roundInt(pending["generation"])
	base, head := roundText(pending["old_base_sha"]), roundText(pending["old_head_sha"])
	if roundText(pending["old_staged_oid"]) != "" {
		return generation == item["generation"] && head == item["head_sha"] && end == len(roundList(item["rounds"])), nil
	}
	sourceID := ""
	if head != base {
		_, original, err := findRebaseSource(item, base, head, generation-1)
		if err != nil {
			return false, err
		}
		if err := AuditExportRetirement(repo, run, item, original); err != nil {
			return false, err
		}
		sourceID = roundText(original["round_id"])
	}
	return matchesHistory(run, item, pending, end, sourceID)
}

func matchesRebaseSource(repo string, run, item, pending map[string]any, discard bool) (bool, error) {
	if !hasRoundField(pending, "old_staged_oid") {
		return pending["old_head_sha"] == item["head_sha"], nil
	}
	version := roundInt(pending["spec_version"])
	staged := item["staged_oid"]
	if roundText(staged) == "" {
		staged = item["pending_stage"]
	}
	if roundInt(pending["generation"]) < 2 || roundInt(item["generation"]) < 1 || version < 1 || pending["old_staged_oid"] != staged {
		return false, nil
	}
	matches, err := MatchesRebaseSpec(pending, item)
	if err != nil || !matches && !(discard && version < roundInt(item["spec_version"])) {
		return false, err
	}
	if discard {
		return retirementMatches(repo, run, item, pending)
	}
	return pending["generation"] == item["generation"] && pending["old_head_sha"] == item["head_sha"], nil
}

func validatePendingReplay(repo string, run, item, pending map[string]any, discard bool) (string, error) {
	sid := roundText(item["slice_id"])
	base := SliceBase(run, item)
	target, err := vocab.ParseCommitOID(pending["target_tip"], "rebase")
	if err != nil {
		return "", err
	}
	mismatch := vocab.NewError("rebase", "REBASE_INTERRUPTED", sid)
	if pending["old_base_sha"] != base || string(target) == base {
		return "", mismatch
	}
	if ok, err := matchesRebaseSource(repo, run, item, pending, discard); err != nil {
		return "", err
	} else if !ok {
		return "", mismatch
	}
	if ok, err := Ancestor(repo, base, string(target)); err != nil {
		return "", err
	} else if !ok {
		return "", mismatch
	}
	if !hasRoundField(pending, "old_staged_oid") {
		archive := filepath.Join(filepath.Dir(roundText(item["wt_real"])), fmt.Sprintf(".recast-%s-g%d", sid, item["generation"]))
		info, err := os.Lstat(archive)
		if !discard || pending["archive"] != archive || err == nil && info.Mode()&os.ModeSymlink != 0 || pending["session_id"] != item["session_id"] || pending["patch_exported"] != false {
			return "", mismatch
		}
	}
	return string(target), nil
}
