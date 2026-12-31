package worktree_occ

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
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
	attempts := vocab.IntegerOf(worktree.DefaultSliceMaxAttempts)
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
	t.Run("inline phase", testInlinePhase)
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

// The original status and reverify receipts keep turn.phase even when
// verification fails. Recasting must not replace that historical evidence.
func testInlinePhase(t *testing.T) {
	for _, tc := range []struct{ run, verify string }{
		{"example", "test -s result"}, {"repair", "test -s missing"},
	} {
		t.Run(tc.run, func(t *testing.T) {
			init, repo := engineRepo(t)
			e := NewWorktreeOccEngine(nil, EngineOptions{ConfigDir: init.ConfigDir})
			sid := "direct"
			_, err := e.BatchInit(repo, worktree.BatchInitOptions{Branch: "feat/workflow", Goal: "Write result", RunID: &tc.run, Slices: []map[string]any{{
				"slice_id": sid, "intent": "Create result", "verify_cmd": tc.verify,
				"scope": map[string]any{"allowed": []string{"result"}},
				"edits": []any{map[string]any{"op": "create", "path": "result", "new": "done\n"}},
			}}})
			stateMust(t, err)
			checkStatus := func(expected ...bool) {
				t.Helper()
				view, err := e.Status(repo, worktree.StatusOptions{RunID: &tc.run, SliceID: &sid})
				stateMust(t, err)
				rounds := sliceRounds(rowMap(rowMap(rowMap(view["run"])["slices"])[sid]))
				if len(rounds) != len(expected) {
					t.Fatalf("got %d rounds, want %d", len(rounds), len(expected))
				}
				for i, raw := range rounds {
					r := rowMap(raw)
					if phase := rowMap(r["turn"])["phase"]; phase != "turn" || r["ok"] != expected[i] {
						t.Errorf("status %s %s %v: turn.phase=%q ok=%v, want turn/%v", tc.run, sid, r["round_id"], phase, r["ok"], expected[i])
					}
				}
			}
			_, err = e.RunSlice(repo, tc.run, sid, worktree.RunSliceOptions{})
			stateMust(t, err)
			checkStatus(tc.run == "example")
			if tc.run == "example" {
				return
			}
			_, err = e.UpdateSpec(repo, tc.run, sid, map[string]any{"verify_cmd": "test -s result"})
			stateMust(t, err)
			reverified, err := e.ReverifySlice(repo, tc.run, sid, worktree.ReverifySliceOptions{AutoStage: true, ExpectRound: requestedRound("1")})
			stateMust(t, err)
			if phase := rowMap(reverified["turn"])["phase"]; phase != "turn" || reverified["staged"] != true {
				t.Errorf("reverify turn.phase=%q staged=%v", phase, reverified["staged"])
			}
			_, err = e.RecastSlice(repo, tc.run, sid, "replace approach")
			stateMust(t, err)
			checkStatus(false, true)
		})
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

// A very large limit authorizes one inline operation. The envelope records
// the exact requested integer without driving any loop or allocating per try.
func TestRoundPortWideLimit(t *testing.T) {
	init, repo := engineRepo(t)
	e := NewWorktreeOccEngine(nil, EngineOptions{ConfigDir: init.ConfigDir})
	runID := "limit"
	_, err := e.BatchInit(repo, worktree.BatchInitOptions{
		Branch: "task", RunID: &runID, Slices: []map[string]any{{
			"slice_id": "first", "intent": "edit", "verify_cmd": "git ls-files",
			"scope": map[string]any{"allowed": []string{"src/**"}},
			"edits": []any{map[string]any{"op": "create", "path": "src/f", "new": "inline\n"}},
		}},
	})
	stateMust(t, err)
	raw := strings.Repeat("9", vocab.MaxIntegerDigits)
	wide, err := vocab.ParseInteger(raw)
	stateMust(t, err)
	result, err := e.RunSlice(repo, runID, "first", worktree.RunSliceOptions{MaxAttempts: &wide})
	stateMust(t, err)
	if result["ok"] != true || result["round_id"] != "r1" || rowMap(result["budget"])["max_attempts"] != json.Number(raw) ||
		len(rowMap(result["attempt_states"])) != 0 {
		t.Fatalf("incorrectly applied wide limit: %+v", result)
	}
	_, state, err := Repository(repo, e.ConfigDir)
	stateMust(t, err)
	stored, err := state.Run(runID, true)
	stateMust(t, err)
	item := rowMap(rowMap(stored["slices"])["first"])
	if item["attempts_used"] != 0 || rowMap(Latest(item)["budget"])["max_attempts"] != json.Number(raw) {
		t.Fatal("persisted budget lost precision or charged an inline edit")
	}
}
