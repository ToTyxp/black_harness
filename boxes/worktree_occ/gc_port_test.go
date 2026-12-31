package worktree_occ

import (
	"encoding/json"
	"path/filepath"
	"testing"
)

func TestOCCGCPortContract(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	e, repo := engineRepo(t)
	f, err := ReadJSON("../../tests/fixtures/occgcport.json")
	stateMust(t, err)
	c := rowMap(f["cases"].([]any)[0])
	got, err := e.GC(repo, false, nil)
	stateMust(t, err)
	result, err := json.Marshal(got)
	stateMust(t, err)
	expected, err := json.Marshal(c["expected"])
	stateMust(t, err)
	if string(result) != string(expected) {
		t.Fatalf("GC dry run %s, want %s", result, expected)
	}
	if _, err = e.GC(filepath.Join(repo, "missing"), false, nil); err == nil {
		t.Fatal("nonexistent repository accepted")
	}
}
