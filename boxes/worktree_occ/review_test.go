package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const reviewTarget = "refs/heads/feat/delivery"

func reviewFixture(t *testing.T) (string, *State, string, string) {
	t.Helper()
	repo, head := verifyRepo(t)
	config := t.TempDir()
	s := NewState(filepath.Join(repo, ".git"), filepath.Join(runtimeenv.ResolveCanonicalPath(t.TempDir()), "workspace"))
	s.ConfigDir = config
	c := snapshot.DefaultBranchContract()
	c.Goal = "Review"
	session := t.TempDir()
	c.AgySessionDir = &session
	if err := ValidateContract(c); err != nil {
		t.Fatalf("ValidateContract: %#v", err)
	}
	target, err := ChildRef("delivery")
	if err != nil || target != reviewTarget {
		t.Fatalf("ChildRef %q %v", target, err)
	}
	child, _, _, _, err := Child(repo, s, target, c, "")
	if err != nil {
		t.Fatal(err)
	}
	if b, err := LoadBranchSnapshot(s, reviewTarget); err != nil || b == nil {
		t.Fatalf("LoadBranchSnapshot after Child: %#v %#v", b, err)
	}
	return repo, s, child, head
}

func reviewReport() map[string]any { return map[string]any{"verdict": "PASS", "intent_aligned": true} }
func reviewOptions() worktree.CommitBranchReviewOptions {
	mode := "trunk_final"
	return worktree.CommitBranchReviewOptions{ReviewMode: &mode, FrozenObjectiveReviewed: true}
}

func requireReviewError(t *testing.T, err error, code string) {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Code != code || failure.Phase != "review" {
		t.Fatalf("got %v want %s", err, code)
	}
}

func TestReviewStatusContract(t *testing.T) {
	repo, head := verifyRepo(t)
	data, err := os.ReadFile("../../tests/fixtures/occreview.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			History, Moved, MissingBase bool
			Version                     int
			Status                      string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatalf("fixture %v", err)
	}
	row := recordReview(worktree.BranchReviewSnapshot{HeadSHA: vocab.CommitOID(head), MainBaseSHA: vocab.CommitOID(head), ContractVersion: 1, BaseRef: vocab.MainRef}, reviewReport(), "r1.json", reviewOptions())
	b := snapshot.NewBranchInstanceSnapshot(reviewTarget, "demo")
	b.Contract.Goal = "Review"
	for _, tc := range f.Cases {
		after, base := head, head
		if tc.Moved {
			after = strings.Repeat("a", 40)
		}
		if tc.MissingBase {
			base = ""
		}
		b.ContractVersion = tc.Version
		if tc.History {
			b.Reviews = []worktree.BranchReviewRecord{row}
		} else {
			b.Reviews = nil
		}
		got, err := ReviewStatus(repo, b, after, base)
		if err != nil || got != tc.Status {
			t.Errorf("status %+v got %q %v", tc, got, err)
		}
	}
	b.ContractVersion = 1
	if !alignedReview(b, &row) || alignedReview(b, nil) {
		t.Fatal("review alignment")
	}
	b.MergedChildren = []worktree.MergedChildRecord{{}}
	if got, _ := ReviewStatus(repo, b, head, head); got != "UNREVIEWED" {
		t.Errorf("new merge: %s", got)
	}
	b.MergedChildren = nil
	if _, err := ReviewStatus(filepath.Join(repo, "missing"), b, head, head); err == nil {
		t.Error("missing Git repository")
	}
	other := gitTestCommit(t, repo, "new", "text")
	b.Reviews[0].MainBaseSHA = vocab.CommitOID(other)
	if got, err := ReviewStatus(repo, b, head, other); got != "MAIN_DRIFTED" || err != nil {
		t.Errorf("reverse ancestry: %s %v", got, err)
	}
}

func TestReviewPublication(t *testing.T) {
	repo, s, child, base := reviewFixture(t)
	head := gitTestCommit(t, child, "feature", "new\n")
	r, closeReview, err := OpenBranchReview(repo, s, reviewTarget, s.ConfigDir)
	if err != nil {
		t.Fatal(err)
	}
	defer closeReview()
	if string(r.HeadSHA) != head || string(r.MainBaseSHA) != base || !slices.Equal(r.ChangedFiles, []string{"feature"}) || r.SandboxCWD == child || r.StartedAt == "" {
		t.Fatalf("snapshot %+v", r)
	}
	opts := reviewOptions()
	out := filepath.Join(t.TempDir(), "result.json")
	opts.Out = &out
	var calls []bool
	opts.ValidateOutput = func(path string, archive bool) error {
		calls = append(calls, archive)
		if !archive && path != out {
			t.Errorf("path %s", path)
		}
		return nil
	}
	var wrote bool
	record, err := CommitBranchReview(repo, s, r, reviewReport(), opts, func(path, content, phase string) error {
		if path != out || content != "{\"intent_aligned\": true, \"verdict\": \"PASS\"}\n" || phase != "review" {
			t.Errorf("write %s %s %q", phase, path, content)
		}
		wrote = true
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if !wrote || !slices.Equal(calls, []bool{true, false}) || record.Round != 1 || record.Verdict != "PASS" {
		t.Errorf("publication %+v %v", record, calls)
	}
	if info, err := os.Stat(record.OutPath); err != nil || info.Mode().Perm() != 0400 {
		t.Errorf("archive %v %v", info, err)
	}
	if _, err := os.Stat(reviewStaging(record.OutPath)); !os.IsNotExist(err) {
		t.Errorf("staging remains %v", err)
	}
	_, err = CommitBranchReview(repo, s, r, reviewReport(), opts, nil)
	requireReviewError(t, err, "BRANCH_REVIEW_CAS_FAILED")
	next, closeNext, err := OpenBranchReview(repo, s, reviewTarget, s.ConfigDir)
	if err != nil {
		t.Fatal(err)
	}
	defer closeNext()
	if !next.IncrementalAncestorValid || next.PriorReviewedSHA == nil || string(*next.PriorReviewedSHA) != head || next.PriorReview == nil || *next.PriorReview != record.OutPath {
		t.Fatalf("prior evidence %+v", next)
	}
	denied := record.OutPath
	opts.Out = &denied
	_, err = CommitBranchReview(repo, s, next, reviewReport(), opts, nil)
	requireReviewError(t, err, "REVIEW_ARCHIVE_OUTPUT_DENY")
}

func TestReviewValidation(t *testing.T) {
	b := snapshot.NewBranchInstanceSnapshot(reviewTarget, "demo")
	r := worktree.BranchReviewSnapshot{StartedAt: "now", TargetRef: reviewTarget, BaseRef: vocab.MainRef, InstanceID: b.InstanceID, ContractVersion: b.ContractVersion, Reviews: b.Reviews}
	opts := reviewOptions()
	requireReviewError(t, validReviewReport(worktree.BranchReviewSnapshot{}, nil, opts), "INVALID_REVIEW_HANDLE")
	for _, bad := range []map[string]any{nil, {}, {"verdict": "PASS", "intent_aligned": "true"}} {
		_, err := CommitBranchReview("", nil, r, bad, opts, nil)
		requireReviewError(t, err, "INVALID_REVIEW_REPORT")
	}
	requireReviewError(t, validReviewReport(r, reviewReport(), worktree.CommitBranchReviewOptions{GateOnlyRefresh: true}), "INVALID_REVIEW_REPORT")
	if err := validReviewReport(r, reviewReport(), opts); err != nil {
		t.Fatal(err)
	}
	requireReviewError(t, compareReview("", nil, r, nil, opts), "BRANCH_REVIEW_CAS_FAILED")
	b.Contract.BaseRef = "refs/heads/parent"
	requireReviewError(t, compareReview("", nil, r, &b, opts), "SUBBRANCH_REVIEW_DISALLOWED")
	if err := reviewable(&b, reviewTarget); err.(*vocab.BbxError).ExitCode != 2 {
		t.Fatal(err)
	}
	b.Contract.BaseRef = vocab.MainRef
	b.MergedVerifiedSHA = reviewOID("abc")
	requireReviewError(t, reviewable(&b, reviewTarget), "BRANCH_INSTANCE_SEALED")
	id := "delegation"
	b.Contract.DelegationID = &id
	requireReviewError(t, reviewable(&b, reviewTarget), "DELEGATION_REVIEW_DENIED")
	if reviewOID("") != nil {
		t.Fatal("missing oid")
	}
}

func TestReviewOpeningBoundaries(t *testing.T) {
	repo, s, child, head := reviewFixture(t)
	b, err := LoadBranchSnapshot(s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	missing := filepath.Join(repo, "missing")
	if _, err := registeredReview(missing, s, reviewTarget, b); err == nil {
		t.Fatal("missing repo accepted")
	}
	_, _, err = OpenBranchReview(repo, s, "refs/heads/feat/not-found", s.ConfigDir)
	requireReviewError(t, err, "CHILD_WORKTREE_REQUIRED")
	b.MergedVerifiedSHA = reviewOID(head)
	_, err = registeredReview(repo, s, reviewTarget, b)
	requireReviewError(t, err, "BRANCH_INSTANCE_SEALED")
	b.MergedVerifiedSHA = nil
	if _, err := freezeReview(missing, s, *b, child); err == nil {
		t.Error("missing Git accepted")
	}
	b.Contract.BaseRef = "refs/heads/not-found"
	_, err = freezeReview(repo, s, *b, child)
	requireReviewError(t, err, "MAIN_BRANCH_MISSING")
	b.Contract.BaseRef = vocab.MainRef
	if _, err := freezeReview(repo, s, *b, missing); err == nil {
		t.Error("missing child accepted")
	}
	other := gitTestRepo(t)
	gitTestCommit(t, other, "different", "new")
	_, err = freezeReview(repo, s, *b, other)
	requireReviewError(t, err, "DIRTY_CHILD_WORKTREE")
	if err := os.WriteFile(filepath.Join(child, "scratch"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	_, err = freezeReview(repo, s, *b, child)
	requireReviewError(t, err, "DIRTY_CHILD_WORKTREE")
	index := gitTestLine(t, child, "rev-parse", "--git-path", "index")
	if err := os.WriteFile(index, []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := freezeReview(repo, s, *b, child); err == nil {
		t.Error("broken index accepted")
	}
}

func TestReviewDirectEvidence(t *testing.T) {
	repo, head := verifyRepo(t)
	run := map[string]any{"instance_id": "i", "landed": true}
	runs := map[string]map[string]any{"r": run}
	if ok, err := landedSinceOpen(repo, runs, "other", head); ok || err != nil {
		t.Errorf("foreign run: %v %v", ok, err)
	}
	if ok, err := landedSinceOpen(repo, runs, "i", head); !ok || err != nil {
		t.Errorf("completed: %v %v", ok, err)
	}
	delete(run, "landed")
	for _, name := range []string{"landed", "partial_landed"} {
		run[name] = map[string]any{"landed_oid": head}
		if ok, err := landedSinceOpen(repo, runs, "i", head); !ok || err != nil {
			t.Errorf("%s receipt: %v %v", name, ok, err)
		}
		run[name] = map[string]any{}
		if ok, err := landedSinceOpen(repo, runs, "i", head); ok || err != nil {
			t.Errorf("empty %s: %v %v", name, ok, err)
		}
		delete(run, name)
	}
	run["pending_landing"] = map[string]any{"landed_oid": head}
	if ok, err := landedSinceOpen(repo, runs, "i", head); !ok || err != nil {
		t.Errorf("pending: %v %v", ok, err)
	}
	run["pending_f3_landing"] = run["pending_landing"]
	if _, err := landedSinceOpen(repo, runs, "i", head); err == nil {
		t.Error("competing journals accepted")
	}
}

func TestReviewBusyAndLockFailure(t *testing.T) {
	repo, s, _, _ := reviewFixture(t)
	b, err := LoadBranchSnapshot(s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	bad := NewState(filepath.Join(repo, "base.txt"), t.TempDir())
	if _, err := lockedReview(repo, bad, reviewTarget); err == nil {
		t.Fatal("unavailable state lock")
	}
	if _, err := CommitBranchReview(repo, bad, worktree.BranchReviewSnapshot{StartedAt: "now", TargetRef: reviewTarget}, reviewReport(), reviewOptions(), nil); err == nil {
		t.Error("committed without state lock")
	}
	lease := worktree.ScopeLease{LeaseID: "l", RequestID: "rq", RunID: "r", SliceID: "s", Branch: "feat/delivery", InstanceID: b.InstanceID, Generation: 1, State: worktree.LeaseActive, AttemptID: "a", WriteScope: []string{"src/**"}, ReadPins: []worktree.ReadPin{}}
	row, err := RecordMap(lease)
	if err != nil {
		t.Fatal(err)
	}
	run := map[string]any{"run_id": "r", "target_ref": reviewTarget, "instance_id": b.InstanceID, "slices": map[string]any{"s": map[string]any{"lease": row}}}
	if _, err := SaveRun(s, run); err != nil {
		t.Fatal(err)
	}
	if _, _, err := OpenBranchReview(repo, s, reviewTarget, s.ConfigDir); err == nil {
		t.Fatal("active lease was ignored")
	}
	r := worktree.BranchReviewSnapshot{TargetRef: reviewTarget, Contract: b.Contract}
	if _, err := prepareReviewArchive(s, *b, r, reviewOptions()); err == nil {
		t.Error("active lease not checked before write")
	}
}

func TestReviewCASChanges(t *testing.T) {
	repo, s, child, base := reviewFixture(t)
	head := gitTestCommit(t, child, "next", "next")
	r, err := lockedReview(repo, s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	b, err := LoadBranchSnapshot(s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	opts := reviewOptions()
	if err := compareReview(filepath.Join(repo, "missing"), s, r, b, opts); err == nil {
		t.Error("missing repo")
	}
	changed := r
	changed.HeadSHA = vocab.CommitOID(base)
	requireReviewError(t, compareReview(repo, s, changed, b, opts), "BRANCH_REVIEW_CAS_FAILED")
	changed = r
	changed.HasDirectBranchRuns = true
	requireReviewError(t, compareReview(repo, s, changed, b, opts), "BRANCH_REVIEW_CAS_FAILED")
	bad := NewState(filepath.Join(repo, "base.txt"), t.TempDir())
	if err := compareReview(repo, bad, r, b, opts); err == nil {
		t.Error("unavailable runs accepted")
	}
	b.MergedChildren = []worktree.MergedChildRecord{{ParentBefore: vocab.CommitOID(base), ParentAfter: vocab.CommitOID(head), VerifiedSHA: vocab.CommitOID(head)}}
	requireReviewError(t, compareReview(repo, s, r, b, opts), "BRANCH_REVIEW_CAS_FAILED")
	changed = r
	changed.MergedChildren = slices.Clone(b.MergedChildren)
	changed.MergedChildren[0].ChangedFiles = []string{"next"}
	if err := compareReview(repo, s, changed, b, opts); err != nil {
		t.Errorf("reconstructed child: %v", err)
	}
	b.MergedChildren[0].ParentBefore = "bad"
	if err := compareReview(repo, s, r, b, opts); err == nil {
		t.Error("invalid Git proof")
	}
}

func TestReviewOrphanedBase(t *testing.T) {
	repo, base := verifyRepo(t)
	gitTestLine(t, repo, "checkout", "--orphan", "topic")
	head := gitTestCommit(t, repo, "other", "other")
	r := worktree.BranchReviewSnapshot{ChildWT: repo, HeadSHA: vocab.CommitOID(head), MainBaseSHA: vocab.CommitOID(base), BaseRef: vocab.MainRef}
	if _, _, err := openFrozenReview(r, t.TempDir()); err == nil {
		t.Error("unrelated history accepted")
	}
}
