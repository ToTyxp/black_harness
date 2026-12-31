package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func replayCommit(t *testing.T, repo, name, value string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(repo, name), []byte(value), 0600); err != nil {
		t.Fatal(err)
	}
	journalGit(t, repo, "add", "--", name)
	journalGit(t, repo, "commit", "-qm", "add "+name)
	return journalGit(t, repo, "rev-parse", "HEAD")
}

func TestLiveProtectionContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_replay.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Protect       []string
			Code, Message string
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, _, left, _, _ := journalRepo(t)
	commit := replayCommit(t, repo, "x.txt", "hi")
	for _, c := range f.Cases {
		err := CheckProtection(repo, "one", left, commit, c.Protect)
		if c.Code != "" {
			journalError(t, err, c.Code)
			if err.Error() != c.Message {
				t.Errorf("got %v, want %s", err, c.Message)
			}
		} else if err != nil {
			t.Fatal(err)
		}
	}
	if err := CheckProtection(repo, "one", "missing", "none", nil); err != nil {
		t.Fatal(err)
	}
	journalError(t, CheckProtection(repo, "one", "bad", commit, []string{"x.txt"}), "GIT_FAILED")
	rows := []map[string]any{{"slice_id": "old", "source_oid": "bad", "landed_oid": "bad"}, {"slice_id": "one", "source_oid": left, "landed_oid": commit}}
	run := map[string]any{"partial_landed": map[string]any{"commit_map": []any{rows[0]}}}
	prepared := map[string]any{"commit_map": rows}
	for _, name := range []string{"file", "x.txt"} {
		journalError(t, CheckLandingProtection(repo, run, prepared, []string{name}), "GIT_FENCE_DENY")
	}
	if err := CheckLandingProtection(repo, run, prepared, []string{"other"}); err != nil {
		t.Fatal(err)
	}
}

func TestReplayAuditedCommit(t *testing.T) {
	repo, base, left, right, _ := journalRepo(t)
	scope := map[string]any{"allowed": []string{"**"}, "protected": []string{}}
	if got, err := Replay(repo, base, base, left, scope); err != nil || got != left {
		t.Fatalf("direct replay %s %v", got, err)
	}
	got, err := Replay(repo, right, base, left, scope)
	if err != nil {
		t.Fatal(err)
	}
	if parent := journalGit(t, repo, "rev-parse", got+"^"); parent != right {
		t.Fatal("parent", parent)
	}
	if msg := journalGit(t, repo, "show", "-s", "--format=%s|%an|%cn", got); msg != "left|BBX Journal|BBX Worker" {
		t.Fatalf("metadata %s", msg)
	}
	if tree := journalGit(t, repo, "rev-parse", got+"^{tree}"); tree != journalGit(t, repo, "rev-parse", left+"^{tree}") {
		t.Fatalf("tree %s", tree)
	}
	if again, err := Replay(repo, right, base, left, scope); err != nil || again != got {
		t.Fatalf("non-reproducible replay %s %v", again, err)
	}
	_, err = Replay(repo, left, base, left, scope)
	journalError(t, err, "EMPTY_DELTA")
	_, err = Replay(repo, right, base, "missing", scope)
	journalError(t, err, "GIT_FAILED")
	scope["protected"] = []string{"file"}
	_, err = Replay(repo, right, base, left, scope)
	journalError(t, err, "GIT_FENCE_DENY")
	journalGit(t, repo, "checkout", "--detach", "-q", base)
	conflict := replayCommit(t, repo, "file", "conflict")
	_, err = Replay(repo, left, base, conflict, scope)
	journalError(t, err, "BATCH_CONFLICT")
	journalError(t, CheckReplayTree(repo, left, left, "unknown", scope, false), "GIT_FAILED")
	_, err = commitReplay(repo, right, "absent", left)
	journalError(t, err, "GIT_FAILED")
	invalid, err := RunGit(repo, GitOptions{Input: []byte("tree " + journalGit(t, repo, "rev-parse", left+"^{tree}") + "\n\ninvalid")}, "hash-object", "-w", "--literally", "-t", "commit", "--stdin")
	if err != nil {
		t.Fatal(err)
	}
	_, err = commitReplay(repo, right, strings.TrimSpace(string(invalid.Stdout)), left)
	journalError(t, err, "GIT_FAILED")
	t.Setenv("PATH", t.TempDir())
	_, err = Replay(repo, right, base, left, scope)
	journalError(t, err, "GIT_FAILED")
}

func TestRecoveryPins(t *testing.T) {
	repo, _, left, _, _ := journalRepo(t)
	attempt := map[string]any{"dynamic_read_pins": []any{}}
	if err := CheckPins(repo, left, nil, attempt); err != nil {
		t.Fatal(err)
	}
	journalError(t, CheckPins(repo, left, nil, nil), "CANDIDATE_REBUILD_REQUIRED")
	item := map[string]any{"recovery": map[string]any{"read_pins": "invalid"}}
	if err := CheckPins(repo, left, item, attempt); err == nil {
		t.Fatal("missing recovery proof ignored")
	}
}
