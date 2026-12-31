package worktree_occ

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func candidateGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	value, err := Line(repo, args...)
	if err != nil {
		t.Fatalf("git %v: %v", args, err)
	}
	return value
}
func candidateFile(t *testing.T, repo, path, text string) {
	t.Helper()
	name := filepath.Join(repo, path)
	if err := os.MkdirAll(filepath.Dir(name), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(name, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
}
func candidateCommit(t *testing.T, repo string) string {
	t.Helper()
	candidateGit(t, repo, "add", "-A")
	candidateGit(t, repo, "-c", "user.name=Unit", "-c", "user.email=unit@local", "-c", "maintenance.autoDetach=false", "commit", "-q", "--no-gpg-sign", "-m", "inputs")
	return candidateGit(t, repo, "rev-parse", "HEAD")
}
func candidateRepo(t *testing.T) string {
	t.Helper()
	repo := t.TempDir()
	candidateGit(t, repo, "init", "-q", "--template=", "--object-format=sha1", "-b", "main")
	candidateFile(t, repo, "src/before", "old\n")
	candidateFile(t, repo, "src/change", "base\n")
	candidateCommit(t, repo)
	return repo
}
func candidatePair(t *testing.T) string {
	t.Helper()
	repo := candidateRepo(t)
	if err := os.Rename(filepath.Join(repo, "src/before"), filepath.Join(repo, "src/after")); err != nil {
		t.Fatal(err)
	}
	candidateFile(t, repo, "src/change", "new\n")
	candidateFile(t, repo, "src/more", "plus\n")
	candidateCommit(t, repo)
	return repo
}
func candidateScope() candidateRecord {
	return candidateRecord{"allowed": []any{"src/**"}, "protected": []any{"src/private"}}
}
func candidateDeliverable(path, op string, from any) candidateRecord {
	return candidateRecord{"path": path, "op": op, "from_path": from}
}

func TestCandidateDeltaContract(t *testing.T) {
	ref := candidateFixture(t, "occdelta")
	repo := candidatePair(t)
	scope := candidateScope()
	raw, err := rawCandidateDelta(repo, "HEAD^", "HEAD")
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range ref["changes"].([]any) {
		row := entry.([]any)
		got := raw[row[0].(string)].(candidateRecord)
		if got["new_mode"] != row[1] || got["oid"] != row[2] {
			t.Errorf("wrong Git mode/OID %v: %v", entry, got)
		}
	}
	for _, entry := range ref["cases"].([]any) {
		row := entry.(candidateRecord)
		var conflicts []string
		for _, file := range row["conflicts"].([]any) {
			conflicts = append(conflicts, file.(string))
		}
		manifest := []candidateRecord{row["manifest"].([]any)[0].(candidateRecord)}
		got, err := ReplayManifest(repo, "HEAD^", "HEAD", append(manifest, candidateDeliverable("src/more", "add", nil)), conflicts, scope)
		if err != nil || !reflect.DeepEqual(candidateList(got), row["expect"]) {
			t.Fatalf("replay: %v %v, want %v", got, err, row["expect"])
		}
		if len(conflicts) == 0 {
			delta, err := candidateDelta(repo, "HEAD^", "HEAD", got, scope)
			if err != nil {
				t.Fatal(err)
			}
			dest := delta["src/after"].(candidateRecord)
			if dest["op"] != "rename" || dest["from_path"] != "src/before" || dest["source_oid"] != dest["oid"] {
				t.Fatalf("missing rename identity: %v", dest)
			}
		}
	}
}

func TestCandidateDeltaRejections(t *testing.T) {
	repo := candidatePair(t)
	scope := candidateScope()
	add := candidateDeliverable("src/new", "add", nil)
	rename := candidateDeliverable("src/after", "rename", "src/before")
	for _, tc := range []struct {
		manifest []candidateRecord
		code     string
	}{
		{nil, "DELIVERABLES_INVALID"},
		{[]candidateRecord{{"path": "src/new", "op": "add"}}, "DELIVERABLES_INVALID"},
		{[]candidateRecord{rename, candidateDeliverable("src/before", "modify", nil)}, "DELIVERABLES_INVALID"},
		{[]candidateRecord{candidateDeliverable("src/private", "modify", nil)}, "PROTECTED_PATH"},
		{[]candidateRecord{candidateDeliverable("other", "add", nil)}, "GIT_FENCE_DENY"},
	} {
		_, err := candidateDelta(repo, "HEAD^", "HEAD", tc.manifest, scope)
		candidateError(t, err, "audit", tc.code)
	}
	if _, err := candidateOperations([]candidateRecord{{"path": "src/new", "op": "add"}}, scope, "audit", true); err != nil {
		t.Fatal(err)
	}
	_, err := ReplayManifest(repo, "HEAD^", "HEAD", nil, nil, candidateRecord{"allowed": []any{"other"}, "protected": []any{}})
	candidateError(t, err, "rebase", "GIT_FENCE_DENY")
	if candidateFence("audit", err) != err {
		t.Fatal("lost domain error")
	}
	if _, err := candidateDelta(repo, "bad-object", "HEAD", []candidateRecord{add}, scope); err == nil {
		t.Fatal("bad revision")
	}
	if _, err := candidateDelta(repo, "HEAD", "HEAD", []candidateRecord{add}, scope); err == nil {
		t.Fatal("empty delta")
	}
	if declaredChangesMatch(candidateRecord{"x": candidateRecord{"op": "delete"}}, map[string]string{"x": "add"}) {
		t.Fatal("wrong operation")
	}
	candidateFile(t, repo, "src/after", "altered\n")
	candidateCommit(t, repo)
	if _, err := candidateDelta(repo, "HEAD~2", "HEAD", []candidateRecord{rename, candidateDeliverable("src/change", "modify", nil), candidateDeliverable("src/more", "add", nil)}, scope); err == nil || err.Error() != "Rename must preserve the source blob and mode" {
		t.Fatalf("renamed content: %v", err)
	}
	candidateFile(t, repo, "src/new", "made")
	if err := os.Chmod(filepath.Join(repo, "src/new"), 0700); err != nil {
		t.Fatal(err)
	}
	candidateCommit(t, repo)
	if _, err := candidateDelta(repo, "HEAD^", "HEAD", []candidateRecord{add}, scope); err == nil || err.Error() != "Unexpected create mode" {
		t.Fatalf("new executable: %v", err)
	}
	if err := os.Chmod(filepath.Join(repo, "src/new"), 0600); err != nil {
		t.Fatal(err)
	}
	candidateCommit(t, repo)
	_, err = ReplayManifest(repo, "HEAD^", "HEAD", nil, nil, scope)
	candidateError(t, err, "rebase", "GIT_FENCE_DENY")
	if regularChange("120000", "100644", "modify") || regularChange("000000", "160000", "add") || regularChange("100644", "100644", "") {
		t.Fatal("special mode accepted")
	}
}
