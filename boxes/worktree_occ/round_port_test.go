package worktree_occ

import (
	"encoding/json"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func inlineRound(t *testing.T) (*WorktreeOccEngine, string, string, map[string]any, map[string]any) {
	t.Helper()
	init, repo := engineRepo(t)
	e := NewWorktreeOccEngine(nil, EngineOptions{ConfigDir: init.ConfigDir})
	runID := "run1"
	_, err := e.BatchInit(repo, worktree.BatchInitOptions{
		Branch: "task", RunID: &runID, Slices: []map[string]any{{
			"slice_id": "first", "intent": "fix", "verify_cmd": "git status --porcelain",
			"scope": map[string]any{"allowed": []string{"src/**"}},
			"edits": []any{map[string]any{"op": "create", "path": "src/f", "new": "new\n"}},
		}},
	})
	stateMust(t, err)
	attempts := worktree.DefaultSliceMaxAttempts
	first, err := e.RunSlice(repo, runID, "first", worktree.RunSliceOptions{MaxAttempts: &attempts})
	stateMust(t, err)
	if first["ok"] != true {
		t.Fatalf("inline round failed: %+v", first)
	}
	next, err := e.ReverifySlice(repo, runID, "first", worktree.ReverifySliceOptions{AutoStage: true, Note: "verify"})
	stateMust(t, err)
	return e, repo, runID, first, next
}

func TestOCCRoundPortContract(t *testing.T) {
	f, err := ReadJSON("../../tests/fixtures/occroundport.json")
	stateMust(t, err)
	_, repo, _, first, next := inlineRound(t)
	oid, ok := first["head_sha"].(string)
	base, err := Head(repo)
	stateMust(t, err)
	if !ok || oid == "" || oid == base {
		t.Fatal("missing independent candidate")
	}
	for i, row := range []map[string]any{first, next} {
		sample := rowMap(f["cases"].([]any)[i])
		want := rowMap(sample["result"])
		want["head_sha"], want["pinned_oid"] = oid, oid
		for _, key := range []string{"result", "verify"} {
			raw := row
			if key == "verify" {
				raw = rowMap(row["verify"])
			}
			projected := map[string]any{}
			for field := range rowMap(sample[key]) {
				value, ok := raw[field]
				if !ok {
					t.Fatalf("round %d missing %s.%s", i, key, field)
				}
				projected[field] = value
			}
			actual, err := json.Marshal(projected)
			stateMust(t, err)
			expected, err := json.Marshal(sample[key])
			stateMust(t, err)
			if string(actual) != string(expected) {
				t.Fatalf("round %d %s got %s want %s", i, key, actual, expected)
			}
		}
	}
}

func TestOCCRoundRequestErrors(t *testing.T) {
	e, repo := engineRepo(t)
	if _, err := e.RunSlice(repo, "..", "s", worktree.RunSliceOptions{}); err == nil {
		t.Fatal("invalid run id accepted")
	}
	if _, err := e.ReverifySlice(filepath.Join(repo, "missing"), "r", "s", worktree.ReverifySliceOptions{}); err == nil {
		t.Fatal("missing repository accepted")
	}
	finding := "review"
	if !shouldRetryWork(worktree.RunSliceOptions{ContinueTurn: true}) || shouldRetryWork(worktree.RunSliceOptions{ContinueTurn: true, Findings: &finding}) || shouldRetryWork(worktree.RunSliceOptions{ContinueTurn: true, FreshSession: true}) {
		t.Fatal("incorrect retry classification")
	}
}
