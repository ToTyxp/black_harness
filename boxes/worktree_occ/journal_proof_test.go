package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/vocab"
)

func journalError(t *testing.T, err error, code string) {
	t.Helper()
	var domain *vocab.BbxError
	if !errors.As(err, &domain) || domain.Code != code {
		t.Fatalf("expected %s, got %#v", code, err)
	}
}

func TestJournalProofContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_journal_proof.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Pending, Receipt, Reference, Before, Tip string
			Discard                                  bool
		}
	}
	if err := json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	for _, c := range fixture.Cases {
		if path := ReceiptPath(c.Pending); path != c.Receipt || PendingMergeRef(path) != c.Reference {
			t.Fatalf("pending receipt: %s", path)
		}
		discard, err := staleMerge("", map[string]any{"main_before": c.Before}, c.Tip)
		if err != nil || discard != c.Discard {
			t.Fatalf("tip %s: %v,%v", c.Tip, discard, err)
		}
	}
}

func journalGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	out, err := Line(repo, args...)
	if err != nil {
		t.Fatalf("git %q: %v", args, err)
	}
	return out
}

func journalRepo(t *testing.T) (repo, base, left, right, after string) {
	t.Helper()
	repo = t.TempDir()
	g := func(args ...string) string { return journalGit(t, repo, args...) }
	g("init", "-q", "-b", "main")
	g("config", "user.name", "BBX Journal")
	g("config", "user.email", "journal@localhost")
	g("commit", "--allow-empty", "-qm", "base")
	base = g("rev-parse", "HEAD")
	if err := os.WriteFile(filepath.Join(repo, "file"), []byte("left"), 0600); err != nil {
		t.Fatal(err)
	}
	g("add", "file")
	g("commit", "-qm", "left")
	left = g("rev-parse", "HEAD")
	right = g("commit-tree", base+"^{tree}", "-p", base, "-m", "right")
	after = g("commit-tree", left+"^{tree}", "-p", left, "-p", right, "-m", "merge")
	return
}

func TestRecordedMergeAncestry(t *testing.T) {
	repo, base, left, right, after := journalRepo(t)
	if err := checkComposite(repo, left, right, after); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"", left, journalGit(t, repo, "commit-tree", base+"^{tree}", "-p", left, "-p", right, "-m", "wrong")} {
		journalError(t, checkComposite(repo, left, right, id), "MERGE_RECORD_CONFLICT")
	}
	journalError(t, checkComposite(repo, right, left, after), "MERGE_RECORD_CONFLICT")
	journalError(t, checkComposite(repo, left, right, "gone"), "GIT_FAILED")
	journalError(t, checkCompositeTree(repo, left, "gone", after), "MERGE_RECORD_CONFLICT")
	journalError(t, checkCompositeTree(repo, left, right, "gone"), "GIT_FAILED")
	record := map[string]any{"main_before": base, "main_after": after, "verified_sha": right, "target_ref": "refs/heads/feature", "instance_id": "i"}
	if got := mergeOwner(record); !reflect.DeepEqual(got, mergeIdentity{"refs/heads/feature", "i", right}) {
		t.Fatal(got)
	}
	for _, tc := range []struct {
		tip  string
		want bool
	}{{left, true}, {after, false}, {right, true}, {base, false}} {
		if stale, err := staleMerge(repo, record, tc.tip); err != nil || stale != tc.want {
			t.Fatalf("tip %s: %v %v", tc.tip, stale, err)
		}
	}
	record["main_before"] = left
	if stale, err := staleMerge(repo, record, right); err != nil || stale {
		t.Fatalf("unrelated: %v %v", stale, err)
	}
	record["main_after"] = "gone"
	_, err := staleMerge(repo, record, after)
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	t.Setenv("PATH", t.TempDir())
	journalError(t, checkCompositeTree(repo, left, right, after), "GIT_FAILED")
}

func TestCloseJournal(t *testing.T) {
	repo, _, left, right, after := journalRepo(t)
	pending := filepath.Join(repo, ".task.pending")
	path := ReceiptPath(pending)
	ref := PendingMergeRef(path)
	record := map[string]any{"main_after": after, "verified_sha": right}
	if err := os.WriteFile(pending, []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	journalGit(t, repo, "update-ref", ref, left)
	if err := closeJournal(repo, path, pending, record); err != nil {
		t.Fatal(err)
	}
	if tip := journalGit(t, repo, "rev-parse", ref); tip != left {
		t.Fatalf("foreign ref moved: %q", tip)
	}
	if _, err := os.Stat(pending); !os.IsNotExist(err) {
		t.Fatal("stale marker")
	}
	journalGit(t, repo, "update-ref", ref, after)
	lock := filepath.Join(repo, ".git", ref+".lock")
	if err := os.WriteFile(lock, nil, 0600); err != nil {
		t.Fatal(err)
	}
	journalError(t, closeJournal(repo, path, pending, record), "GIT_FAILED")
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if err := closeJournal(repo, path, pending, record); err != nil {
		t.Fatal(err)
	}
	if tip, err := RefOID(repo, ref); err != nil || tip != "" {
		t.Fatalf("ref survived: %s %v", tip, err)
	}
	journalError(t, closeJournal(filepath.Join(repo, "absent"), path, pending, record), "GIT_FAILED")
	if err := removeJournalMarker(repo); err == nil {
		t.Fatal("suppressed remove error")
	}
}
