package worktree_occ

import (
	"maps"
	"strings"
	"testing"

	"bbx-go/boxes/worktree_occ/hooks"
)

func interruptedCandidate(t *testing.T) (string, candidateRecord, candidateRecord, candidateRecord) {
	t.Helper()
	repo, run, item, row := auditedCandidate(t)
	item["generation"] = 1
	row["generation"] = 1
	row["fence_ok"], row["ok"], row["staged"], row["state"] = nil, false, false, "started"
	return repo, run, item, row
}
func TestCandidateRetirementContract(t *testing.T) {
	fixture := candidateFixture(t, "occretire")
	repo, run, item, row := interruptedCandidate(t)
	for _, sample := range fixture["cases"].([]any) {
		c := sample.(candidateRecord)
		proof := maps.Clone(row)
		turn := maps.Clone(row["turn"].(candidateRecord))
		turn["worker_state"] = c["worker_state"]
		proof["turn"] = turn
		if c["pins"] == false {
			delete(proof, "dynamic_read_pins")
		}
		if IsExport(proof) != c["export"] {
			t.Errorf("wrong export status: %v", c)
		}
	}
	tip := row["pinned_oid"].(string)
	oid, err := AuditInterruptedExport(repo, run, item, row, "gc")
	if err != nil || (oid == tip) != fixture["interrupted"] {
		t.Errorf("interrupted %v: %v", oid, err)
	}
	claimed, err := ClaimRetiredImport(repo, run, item, row, tip)
	if err != nil || (claimed == tip) != fixture["claimed"] {
		t.Errorf("claim %v: %v", claimed, err)
	}
	if err := AuditRetirement(repo, run, item, row); err != nil {
		t.Fatal(err)
	}
	bad := maps.Clone(row)
	bad["generation"] = true
	_, err = AuditInterruptedExport(repo, run, item, bad, "gc")
	candidateError(t, err, "gc", "CANDIDATE_MISMATCH")
	bad["generation"] = 1
	bad["dispatch_kind"] = "reverify"
	_, err = AuditInterruptedExport(repo, run, item, bad, "gc")
	candidateError(t, err, "audit", "GIT_FENCE_DENY")
	bad = maps.Clone(row)
	bad["candidate_round_id"] = "another"
	candidateError(t, AuditExportRetirement(repo, run, item, bad), "audit", "GIT_FENCE_DENY")
	bad = maps.Clone(row)
	different := maps.Clone(run)
	different["run_id"] = "another"
	candidateError(t, AuditExportRetirement(repo, different, item, bad), "audit", "GIT_FENCE_DENY")
	bad["candidate_delta"] = candidateRecord{}
	candidateError(t, AuditExportRetirement(repo, run, item, bad), "audit", "GIT_FENCE_DENY")
	_, err = ClaimRetiredImport(repo, run, item, bad, tip)
	candidateError(t, err, "audit", "GIT_FENCE_DENY")
	bad["fence_ok"] = true
	_, err = ClaimRetiredImport(repo, run, item, bad, tip)
	candidateError(t, err, "recast", "CANDIDATE_MISMATCH")
	if claim, err := ClaimRetiredImport(repo, run, item, row, "other"); claim != "" || err != nil {
		t.Fatal(claim, err)
	}
}

func retiredPhysicalCandidate(t *testing.T) (string, candidateRecord, candidateRecord, candidateRecord) {
	t.Helper()
	repo, run, item, row := interruptedCandidate(t)
	tip := row["pinned_oid"].(string)
	body := candidateGit(t, repo, "show", "-s", "--format=%B", tip)
	legacy := strings.Replace(body, hooks.F3Format+"\n", "", 1)
	oid, err := candidateLine(repo, GitOptions{Input: []byte(legacy)}, "-c", "user.name="+WorkerGitName, "-c", "user.email="+WorkerGitEmail, "commit-tree", "--no-gpg-sign", tip+"^{tree}", "-p", run["base_sha"].(string))
	if err != nil {
		t.Fatal(err)
	}
	row["pinned_oid"] = oid
	delete(row, "dynamic_read_pins")
	delete(row, "candidate_delta")
	item["retired_workspace"] = true
	return repo, run, item, row
}

func TestCandidateWithdrawalEvidence(t *testing.T) {
	repo, run, item, row := retiredPhysicalCandidate(t)
	tip := row["pinned_oid"].(string)
	if err := AuditRetirement(repo, run, item, row); err != nil {
		t.Fatal(err)
	}
	if _, err := AuditCandidate(repo, run, item, row); err == nil {
		t.Fatal("physical receipt authorized publication")
	}
	old := maps.Clone(row)
	delete(old, "pinned_oid")
	delete(old, "candidate_round_id")
	if !UnpinnedLegacyExport(item, old) {
		t.Fatal("missing original receipt")
	}
	got, err := ClaimRetiredImport(repo, run, item, old, tip)
	if err != nil || got != tip {
		t.Fatalf("unable to prove legacy candidate %v %v", got, err)
	}
	if _, mutated := old["pinned_oid"]; mutated {
		t.Fatal("backfilled the ledger")
	}
	if _, err := ClaimRetiredImport(repo, run, item, old, "missing"); err == nil {
		t.Fatal("missing commit")
	}
	old["round_id"] = "another"
	if got, err := ClaimRetiredImport(repo, run, item, old, tip); err != nil || got != "" {
		t.Fatal("wrong trailer claimed")
	}
	old["dynamic_read_pins"] = []any{}
	if got, err := ClaimRetiredImport(repo, run, item, old, tip); err != nil || got != "" {
		t.Fatal("mixed format claimed")
	}
	replay := maps.Clone(row)
	replay["round_id"] = "r2"
	replay["dispatch_kind"] = "reverify"
	candidateError(t, AuditRetirement(repo, run, item, replay), "recast", "STAGED_CHAIN_MISMATCH")
	row["fence_ok"], row["state"] = true, "finished"
	if err := AuditRetirement(repo, run, item, replay); err != nil {
		t.Fatal(err)
	}
	replay["candidate_round_id"] = "gone"
	candidateError(t, AuditRetirement(repo, run, item, replay), "audit", "GIT_FENCE_DENY")
	row["candidate_delta"] = candidateRecord{}
	candidateError(t, AuditExportRetirement(repo, run, item, row), "recast", "STAGED_CHAIN_MISMATCH")
	delete(row, "candidate_delta")
	turn := row["turn"].(candidateRecord)
	turn["deliverables"] = []candidateRecord{candidateDeliverable("src/wrong", "add", nil)}
	candidateError(t, AuditExportRetirement(repo, run, item, row), "audit", "GIT_FENCE_DENY")
	turn["deliverables"] = []candidateRecord{candidateDeliverable("src/private", "add", nil)}
	candidateError(t, AuditExportRetirement(repo, run, item, row), "audit", "PROTECTED_PATH")
	run["run_id"] = "other"
	candidateError(t, AuditExportRetirement(repo, run, item, row), "audit", "GIT_FENCE_DENY")
	if err := checkRetiredChanges(repo, "missing", tip, candidateScope(), nil); err == nil {
		t.Fatal("missing base")
	}
	denied := candidateRecord{"allowed": []any{"other"}, "protected": []any{}}
	candidateError(t, checkRetiredChanges(repo, row["base_sha"].(string), tip, denied, map[string]string{"src/one": "add"}), "audit", "GIT_FENCE_DENY")
}

func TestInterruptedCandidateProof(t *testing.T) {
	row := candidateRecord{"fence_ok": nil, "ok": false, "staged": false, "state": "finished", "reason": "ROUND_INTERRUPTED", "ended_at": "then", "head_sha": "a", "expected_head_sha": "a"}
	if interruptedExport(row, false, false) || !interruptedExport(row, true, false) {
		t.Fatal("missing interruption evidence")
	}
	row["recovery_error"] = candidateRecord{"code": "CANDIDATE_REBUILD_REQUIRED"}
	if !interruptedExport(row, false, false) {
		t.Fatal("lost recovery evidence")
	}
	row["reason"] = "SLICE_REBASED"
	if !interruptedExport(row, false, true) || interruptedExport(row, false, false) {
		t.Fatal("reset authority leaked")
	}
	row["owner_pid"] = 1
	if interruptedExport(row, false, true) {
		t.Fatal("owned attempt retired")
	}
	delete(row, "owner_pid")
	row["staged"] = true
	if interruptedExport(row, true, true) {
		t.Fatal("staged attempt retired")
	}
}

func TestResetProvenance(t *testing.T) {
	repo, run, item, row := interruptedCandidate(t)
	tip := row["pinned_oid"].(string)
	base := run["base_sha"].(string)
	item["generation"] = 2
	row["head_sha"], row["state"], row["ended_at"], row["fence_ok"], row["full_commits"] = tip, "finished", "then", true, []string{tip}
	item["recasts"] = []candidateRecord{{"previous_head_sha": tip, "previous_head_source": "ledger"}}
	item["rebases"] = []candidateRecord{{"target_tip": "ignored"}}
	if got, err := ClaimRetiredImport(repo, run, item, row, tip); err != nil || got != tip {
		t.Fatal(got, err)
	}
	item["recasts"] = []any{}
	if reset, err := resetExport(repo, run, item, row); err != nil || reset {
		t.Fatal("missing reset")
	}
	candidateFile(t, repo, "src/other", "another")
	target := candidateCommit(t, repo)
	item["base_sha"], item["head_sha"] = target, target
	if reset, err := resetExport(repo, run, item, row); err != nil || reset {
		t.Fatal("wrong rebase target")
	}
	delete(item, "rebases")
	if reset, err := resetExport(repo, run, item, row); err != nil || reset {
		t.Fatal("missing rebase evidence")
	}
	item["rebases"] = []candidateRecord{{"target_tip": target, "old_base_sha": base, "old_head_sha": tip}}
	if got, err := ClaimRetiredImport(repo, run, item, row, tip); err != nil || got != tip {
		t.Fatal(got, err)
	}
	row["base_sha"] = tip
	if reset, err := resetExport(repo, run, item, row); err != nil || reset {
		t.Fatal("unrelated bases")
	}
	row["base_sha"] = "missing"
	if _, err := ClaimRetiredImport(repo, run, item, row, tip); err == nil {
		t.Fatal("missing ancestor")
	}
}
