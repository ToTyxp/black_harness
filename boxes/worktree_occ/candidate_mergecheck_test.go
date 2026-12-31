package worktree_occ

import (
	"bbx-go/boxes/worktree_occ/hooks"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestMergedChangesContract(t *testing.T) {
	repo := candidatePair(t)
	for _, entry := range candidateFixture(t, "occmerged")["cases"].([]any) {
		row := entry.(candidateRecord)
		parent, tip := row["parent"].(string), row["tip"].(string)
		changes, err := Changes(repo, parent, tip)
		if err != nil {
			t.Fatal(err)
		}
		actual := []any{}
		for _, change := range changes {
			actual = append(actual, []any{change.Path, change.Mode, change.OID})
		}
		if !reflect.DeepEqual(actual, row["changes"]) {
			t.Errorf("changes %v want %v", actual, row["changes"])
		}
		if err := CheckChangedLinks(repo, parent, tip, candidateScope()); err != nil {
			t.Fatal(err)
		}
		if err := CheckMergedPython(repo, parent, changes, false, nil); err != nil {
			t.Fatal(err)
		}
	}
	if err := CheckChangedLinks(repo, "unknown", "HEAD", candidateScope()); err == nil {
		t.Fatal("bad base")
	}
	if err := os.Symlink("change", filepath.Join(repo, "src/link")); err != nil {
		t.Fatal(err)
	}
	candidateCommit(t, repo)
	if err := CheckChangedLinks(repo, "HEAD^", "HEAD", candidateScope()); err != nil {
		t.Fatal(err)
	}
	if err := CheckChangedLinks(repo, "HEAD^", "HEAD", candidateRecord{"allowed": []any{"elsewhere"}, "protected": []any{}}); err == nil {
		t.Fatal("ignored scope for symlink")
	}
}

func TestMergedPythonBlobs(t *testing.T) {
	if err := checkCandidatePython(map[string][]byte{"good.py": []byte("valid = 1")}, "audit", "INVALID_EDITS"); err != nil {
		t.Fatal(err)
	}
	repo := candidateRepo(t)
	candidateFile(t, repo, "src/edit.py", "bad = (")
	candidateCommit(t, repo)
	changes, err := Changes(repo, "HEAD^", "HEAD")
	if err != nil {
		t.Fatal(err)
	}
	if err := CheckMergedPython(repo, "HEAD", changes, true, nil); err != nil {
		t.Fatal("unchanged blob was evaluated", err)
	}
	if err := CheckMergedPython(repo, "HEAD^", changes, true, []string{"src/edit.py"}); err != nil {
		t.Fatal("included unresolved markers", err)
	}
	if err := CheckMergedPython(repo, "unknown", changes, false, nil); err == nil {
		t.Fatal("bad source tree")
	}
	candidateError(t, CheckMergedPython(repo, "HEAD^", changes, true, []string{"pending.py"}), "rebase", "INVALID_EDITS")
	candidateError(t, CheckMergedPython(repo, "HEAD^", changes, false, nil), "land", "BATCH_CONFLICT")
	missing := []hooks.Change{{Path: "src/edit.py", Mode: "100644", OID: strings.Repeat("0", 40)}}
	for _, unresolved := range [][]string{nil, {"pending.py"}} {
		if err := CheckMergedPython(repo, "HEAD^", missing, true, unresolved); err == nil {
			t.Fatal("missing blob")
		}
	}
	candidateFile(t, repo, "src/edit.py", strings.Repeat(" ", hooks.MaxBlobBytes()+1))
	candidateCommit(t, repo)
	changes, err = Changes(repo, "HEAD^", "HEAD")
	if err != nil {
		t.Fatal(err)
	}
	candidateError(t, CheckMergedPython(repo, "HEAD^", changes, true, []string{"pending.py"}), "rebase", "GIT_FENCE_DENY")
}
