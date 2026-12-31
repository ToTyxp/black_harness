package worktree_occ

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/vocab"
)

func marker(t *testing.T, path string, data any) {
	t.Helper()
	if err := WriteJSON(path, data); err != nil {
		t.Fatal(err)
	}
}

func existsJournal(t *testing.T, path string, want bool) {
	t.Helper()
	_, err := os.Stat(path)
	if want && err != nil || !want && !os.IsNotExist(err) {
		t.Fatalf("%s exists=%t, expected %t (%v)", path, err == nil, want, err)
	}
}

func TestJournalDiscardContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_journal_discard.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Key                       string
			Receipt, Pending, History bool
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	dir := t.TempDir()
	for _, c := range f.Cases {
		path := filepath.Join(dir, "."+c.Key+".pending")
		record := map[string]any{"main_after": "abc", "verified_sha": "abc"}
		marker(t, path, record)
		receipt := ReceiptPath(path)
		marker(t, historyPath(receipt), map[string]any{})
		if c.Receipt {
			marker(t, receipt, map[string]any{})
		}
		if err := DiscardPending(dir, path, record); err != nil {
			t.Fatal(err)
		}
		existsJournal(t, path, c.Pending)
		existsJournal(t, historyPath(receipt), c.History)
	}
}

func TestIncludedPendingRecovery(t *testing.T) {
	repo, base, left, right, after := journalRepo(t)
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	dir, err := state.Subdir(vocab.MergesSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	const target = "refs/heads/feature"
	const dest = "refs/heads/parent"
	journalGit(t, repo, "update-ref", dest, after)
	path := func(key string) string { return filepath.Join(dir, "."+key+".pending") }
	row := map[string]any{"target_ref": target, "instance_id": "i", "main_before": base, "main_after": after, "verified_sha": right, "dest_ref": dest}
	marker(t, path("b"), row)
	marker(t, path("a"), row)
	marker(t, path("empty"), map[string]any{})
	stale := maps.Clone(row)
	delete(stale, "dest_ref")
	marker(t, path("stale"), stale)
	missing := maps.Clone(row)
	missing["dest_ref"] = "refs/heads/unknown"
	marker(t, path("missing"), missing)
	got, err := IncludedPendingMerges(repo, state, nil, []string{dest, vocab.MainRef})
	if err != nil || len(got) != 2 || got[0].PendingPath != path("a") || got[1].Path != ReceiptPath(path("b")) {
		t.Fatalf("included: %#v %v", got, err)
	}
	existsJournal(t, path("stale"), true)
	got, err = IncludedPendingMerges(repo, state, []string{target}, nil)
	if err != nil || len(got) != 2 {
		t.Fatalf("incoming: %#v %v", got, err)
	}
	existsJournal(t, path("stale"), false)
	existsJournal(t, path("missing"), true)
	if discarded, err := DiscardStale(repo, path("a"), row, after); err != nil || discarded {
		t.Fatalf("published discarded: %v,%v", discarded, err)
	}
	_, err = IncludedPendingMerges(filepath.Join(repo, "absent"), state, []string{target}, nil)
	journalError(t, err, "GIT_FAILED")
	marker(t, path("stale"), stale)
	if err := os.Mkdir(historyPath(ReceiptPath(path("stale"))), 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := IncludedPendingMerges(repo, state, []string{target}, nil); err == nil {
		t.Fatal("stale discard failure hidden")
	}
	existsJournal(t, path("stale"), true)
	marker(t, ReceiptPath(path("stale")), []any{})
	if err := DiscardPending(repo, path("stale"), stale); err == nil {
		t.Fatal("discarded unreadable receipt")
	}
	stale["main_after"] = "unknown"
	marker(t, path("stale"), stale)
	_, err = IncludedPendingMerges(repo, state, []string{target}, nil)
	journalError(t, err, "GIT_FAILED")
	delete(stale, "main_after")
	marker(t, path("stale"), stale)
	_, err = IncludedPendingMerges(repo, state, []string{target}, nil)
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	marker(t, path("stale"), []any{})
	if _, err = IncludedPendingMerges(repo, state, []string{target}, nil); err == nil {
		t.Fatal("unreadable pending row admitted")
	}
	if tip, err := Head(repo); err != nil || tip != left {
		t.Fatalf("main moved %s: %v", tip, err)
	}
	invalid := NewState(path("a"), "")
	if _, err = IncludedPendingMerges(repo, invalid, nil, nil); err == nil {
		t.Fatal("invalid state root admitted")
	}
}
