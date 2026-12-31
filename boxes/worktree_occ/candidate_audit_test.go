package worktree_occ

import (
	"bbx-go/boxes/worktree_occ/hooks"
	"maps"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func auditedCandidate(t *testing.T) (string, candidateRecord, candidateRecord, candidateRecord) {
	t.Helper()
	repo := candidateRepo(t)
	edits := candidateCreate("src/one", "one\n")
	run, item, row := candidateInputs(t, repo, edits)
	run["manifest"] = candidateRecord{"one": candidateRecord{}}
	oid, err := Export(repo, run, item, row, edits, "")
	if err != nil {
		t.Fatal(err)
	}
	row["pinned_oid"] = oid
	return repo, run, item, row
}

func TestCandidateAuditContract(t *testing.T) {
	repo, run, item, row := auditedCandidate(t)
	for _, sample := range candidateFixture(t, "occaudit")["cases"].([]any) {
		c := sample.(candidateRecord)
		row["expected_head_sha"] = row["base_sha"]
		if c["unchanged"] == true {
			row["expected_head_sha"] = row["pinned_oid"]
		}
		result, err := AuditCandidate(repo, run, item, row)
		if err != nil {
			t.Fatal(err)
		}
		tip := row["pinned_oid"]
		if result["head_sha"] != tip || !reflect.DeepEqual(result["full_commits"], []any{tip}) {
			t.Fatalf("wrong tip: %v", result)
		}
		result["head_sha"] = "$TIP"
		result["full_commits"] = []any{"$TIP"}
		if commits := result["delta_commits"].([]any); len(commits) > 0 {
			if !reflect.DeepEqual(commits, []any{tip}) {
				t.Fatalf("wrong delta %v", commits)
			}
			result["delta_commits"] = []any{"$TIP"}
		}
		if !reflect.DeepEqual(result, c["report"]) {
			t.Fatalf("got %v want %v", result, c["report"])
		}
	}
}

func TestCandidateAuditRejections(t *testing.T) {
	repo, run, item, row := auditedCandidate(t)
	tip := row["pinned_oid"].(string)
	attempt := maps.Clone(row)
	attempt["base_sha"] = tip
	_, err := AuditCandidate(repo, run, item, attempt)
	candidateError(t, err, "audit", "NON_LINEAR_HISTORY")
	attempt["pinned_oid"] = "nonexistent"
	if err := CheckOrigin(repo, run, item, attempt, false); err == nil {
		t.Fatal("unknown object")
	}
	if err := verifyCandidateMessage(repo, "nonexistent", [3]string{}, false); err == nil {
		t.Fatal("missing commit")
	}
	attempt = maps.Clone(row)
	attempt["candidate_round_id"] = "r2"
	candidateError(t, CheckOrigin(repo, run, item, attempt, false), "audit", "GIT_FENCE_DENY")
	delete(attempt, "dynamic_read_pins")
	attempt["candidate_round_id"] = "r1"
	_, err = AuditCandidate(repo, run, item, attempt)
	candidateError(t, err, "audit", "CANDIDATE_REBUILD_REQUIRED")

	delta := row["candidate_delta"].(candidateRecord)["src/one"].(candidateRecord)
	for _, key := range []string{"oid", "source_oid", "op", "old_mode", "new_mode"} {
		previous := delta[key]
		delta[key] = "tampered"
		_, err = AuditCandidate(repo, run, item, row)
		candidateError(t, err, "audit", "GIT_FENCE_DENY")
		delta[key] = previous
	}
	turn := row["turn"].(candidateRecord)
	previous := turn["deliverables"]
	turn["deliverables"] = []candidateRecord{candidateDeliverable("src/one", "modify", nil)}
	_, err = AuditCandidate(repo, run, item, row)
	candidateError(t, err, "audit", "GIT_FENCE_DENY")
	turn["deliverables"] = previous

	raw := candidateGit(t, repo, "cat-file", "commit", tip)
	forged := strings.Replace(raw, "author "+WorkerGitName, "author Other", 1)
	for _, body := range []string{forged, raw + "\xff"} {
		object, err := candidateLine(repo, GitOptions{Input: []byte(body)}, "hash-object", "-w", "-t", "commit", "--stdin")
		if err != nil {
			t.Fatal(err)
		}
		attempt["pinned_oid"] = object
		candidateError(t, CheckOrigin(repo, run, item, attempt, false), "audit", "GIT_FENCE_DENY")
	}
	candidateFile(t, repo, ".jj/config", "not allowed")
	attempt["pinned_oid"] = candidateCommit(t, repo)
	candidateError(t, CheckOrigin(repo, run, item, attempt, false), "audit", "UNSAFE_TREE")
}

func TestCandidateInlineEvidence(t *testing.T) {
	repo, _, _, row := auditedCandidate(t)
	if err := CheckInlineExport(repo, row); err != nil {
		t.Fatal(err)
	}
	spec := row["spec"].(candidateRecord)
	edit := candidateRecord{"op": "create", "path": "src/one", "new": "one\n"}
	spec["edits"] = []candidateRecord{edit}
	if err := CheckInlineExport(repo, row); err != nil {
		t.Fatal(err)
	}
	edit["new"] = "different"
	candidateError(t, CheckInlineExport(repo, row), "audit", "GIT_FENCE_DENY")
	edit["path"] = "src/other"
	candidateError(t, CheckInlineExport(repo, row), "audit", "GIT_FENCE_DENY")
	edit["path"] = "src/one"
	spec["scope"] = candidateRecord{"allowed": []any{"elsewhere"}, "protected": []any{}}
	candidateError(t, CheckInlineExport(repo, row), "audit", "GIT_FENCE_DENY")
	spec["edits"] = []any{}
	candidateError(t, CheckInlineExport(repo, row), "audit", "GIT_FENCE_DENY")
	row["prior_deliverables"] = []any{}
	if err := CheckInlineExport(repo, row); err != nil {
		t.Fatal(err)
	}
	if err := verifyExportedBlobs(filepath.Join(repo, "missing"), map[string]FileUpdate{"x": {}}, nil); err == nil {
		t.Fatal("missing repository")
	}
}

func TestAuditRechecksBlobLimit(t *testing.T) {
	repo := candidateRepo(t)
	_, _, row := candidateInputs(t, repo, candidateCreate("src/one", "expected"))
	candidateFile(t, repo, "src/one", strings.Repeat("a", hooks.MaxBlobBytes()+1))
	tip := candidateCommit(t, repo)
	row["pinned_oid"] = tip
	raw, err := rawCandidateDelta(repo, row["base_sha"].(string), tip)
	if err != nil {
		t.Fatal(err)
	}
	row["candidate_delta"] = raw
	_, err = auditCandidateDelta(repo, row, row)
	candidateError(t, err, "audit", "GIT_FENCE_DENY")
	if !strings.Contains(err.Error(), hooks.BlobLimit()) {
		t.Fatalf("missing size evidence: %v", err)
	}
}
