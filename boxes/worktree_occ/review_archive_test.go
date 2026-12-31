package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestReviewStagingRecovery(t *testing.T) {
	repo, s, _, _ := reviewFixture(t)
	r, err := lockedReview(repo, s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	b, err := LoadBranchSnapshot(s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	opts := reviewOptions()
	archive, err := prepareReviewArchive(s, *b, r, opts)
	if err != nil {
		t.Fatal(err)
	}
	pending := reviewStaging(archive)
	dir := filepath.Dir(archive)
	if err := os.WriteFile(pending, []byte("attempt"), 0600); err != nil {
		t.Fatal(err)
	}
	b.Reviews = []worktree.BranchReviewRecord{{Round: 1, OutPath: archive}, {Round: 9, OutPath: "foreign"}}
	if err := recoverReviewLinks(*b); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(pending); err != nil {
		t.Fatalf("uncommitted stage removed: %v", err)
	}
	if err := os.Link(pending, archive); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(dir, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	if err := recoverReviewLinks(*b); err == nil {
		t.Fatal("ignored read-only directory")
	}
	if err := discardReviewStaging(archive, false); err == nil {
		t.Fatal("ignored read-only unlink")
	}
	if _, err := registeredReview(repo, s, reviewTarget, b); err == nil {
		t.Fatal("opened before recovery")
	}
	if _, err := prepareReviewArchive(s, *b, r, opts); err == nil {
		t.Fatal("wrote before recovery")
	}
	if err := os.Chmod(dir, 0000); err != nil {
		t.Fatal(err)
	}
	if err := recoverReviewLinks(*b); err == nil {
		t.Error("inaccessible stage")
	}
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := recoverReviewLinks(*b); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(pending); !os.IsNotExist(err) {
		t.Fatal("pending link survived")
	}
	if data, err := os.ReadFile(archive); err != nil || string(data) != "attempt" {
		t.Fatalf("committed archive changed: %s %v", data, err)
	}
	if err := os.Link(archive, pending); err != nil {
		t.Fatal(err)
	}
	if err := discardReviewStaging(archive, false); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(archive); !os.IsNotExist(err) {
		t.Fatal("uncommitted link survived")
	}
}

func TestReviewPlanBinding(t *testing.T) {
	path := filepath.Join(t.TempDir(), "plan")
	if planSHA256(&path) != nil {
		t.Error("missing plan bound")
	}
	if err := os.WriteFile(path, []byte("abc"), 0600); err != nil {
		t.Fatal(err)
	}
	digest := planSHA256(&path)
	if digest == nil || *digest != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" || !PlanMatches(&path, worktree.BranchReviewRecord{PlanSHA256: digest}) {
		t.Fatal("plan hash mismatch")
	}
	opts := reviewOptions()
	opts.PlanSHA256 = digest
	if !planStillCurrent(&path, nil, opts) {
		t.Error("full review rejected valid new plan")
	}
	opts.GateOnlyRefresh = true
	if planStillCurrent(&path, nil, opts) || !planStillCurrent(&path, digest, opts) {
		t.Error("refresh unbound from opening digest")
	}
	if err := os.WriteFile(path, []byte("updated"), 0600); err != nil {
		t.Fatal(err)
	}
	if planStillCurrent(&path, digest, opts) || PlanMatches(&path, worktree.BranchReviewRecord{PlanSHA256: digest}) {
		t.Error("reused stale plan")
	}
	b := snapshot.NewBranchInstanceSnapshot(reviewTarget, "fixture")
	b.Contract.Plan = &path
	r := worktree.BranchReviewSnapshot{TargetRef: reviewTarget, Contract: b.Contract, PlanSHA256: digest}
	record := worktree.BranchReviewRecord{OutPath: filepath.Join(t.TempDir(), "r1.json")}
	if err := commitStagedReview(nil, b, r, reviewReport(), record, opts, nil); err == nil {
		t.Error("missing stage accepted")
	}
	err := publishReview(nil, b, r, reviewReport(), record, opts, nil)
	requireReviewError(t, err, "BRANCH_REVIEW_PLAN_CHANGED")
	if _, err := os.Stat(record.OutPath); !os.IsNotExist(err) {
		t.Error("stale review published")
	}
}

func TestReviewArchiveFailures(t *testing.T) {
	repo, s, _, _ := reviewFixture(t)
	r, closeReview, err := OpenBranchReview(repo, s, reviewTarget, s.ConfigDir)
	if err != nil {
		t.Fatal(err)
	}
	defer closeReview()
	b, err := LoadBranchSnapshot(s, reviewTarget)
	if err != nil {
		t.Fatal(err)
	}
	opts := reviewOptions()
	archive, err := prepareReviewArchive(s, *b, r, opts)
	if err != nil {
		t.Fatal(err)
	}
	out := filepath.Join(t.TempDir(), "report")
	opts.Out = &out
	for _, denyArchive := range []bool{true, false} {
		opts.ValidateOutput = func(_ string, archive bool) error {
			if archive == denyArchive {
				return os.ErrPermission
			}
			return nil
		}
		if _, err := prepareReviewArchive(s, *b, r, opts); !errors.Is(err, os.ErrPermission) {
			t.Errorf("output denial: %v", err)
		}
	}
	opts.ValidateOutput = nil
	if reviewOutputAllowed(out, t.TempDir(), []worktree.BranchReviewRecord{{OutPath: out}}) {
		t.Error("overwriting prior review allowed")
	}
	if err := os.WriteFile(archive, []byte("old"), 0400); err != nil {
		t.Fatal(err)
	}
	if _, err := CommitBranchReview(repo, s, r, reviewReport(), opts, nil); !errors.Is(err, os.ErrExist) {
		t.Fatalf("replaced orphan archive: %v", err)
	}
	if data, err := os.ReadFile(archive); err != nil || string(data) != "old" {
		t.Fatal("foreign archive changed")
	}
	if err := os.Remove(archive); err != nil {
		t.Fatal(err)
	}
	refuse := func(string, string, string) error { return os.ErrPermission }
	if _, err := CommitBranchReview(repo, s, r, reviewReport(), opts, refuse); !errors.Is(err, os.ErrPermission) {
		t.Fatalf("lost write failure %v", err)
	}
	for _, path := range []string{archive, reviewStaging(archive)} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Errorf("leaked %s", path)
		}
	}
	if err := userReviewOutput(out, reviewReport(), nil); err != nil {
		t.Fatal(err)
	}
	if err := userReviewOutput(filepath.Join(out, "bad"), reviewReport(), nil); err == nil {
		t.Error("invalid output parent accepted")
	}
	if err := userReviewOutput(out, map[string]any{"x": make(chan int)}, refuse); err == nil || errors.Is(err, os.ErrPermission) {
		t.Errorf("invalid report encoded: %v", err)
	}
	invalid := worktree.BranchReviewRecord{OutPath: filepath.Join(out, "bad")}
	if err := publishReview(s, *b, r, reviewReport(), invalid, opts, nil); err == nil {
		t.Error("invalid stage parent accepted")
	}
	if err := reviewDirectories(out, filepath.Join(out, "d"), false); err == nil {
		t.Error("file as archive directory")
	}
	blocked := filepath.Join(out, "path")
	if err := reviewDirectories(blocked, filepath.Join(blocked, "d"), false); err == nil {
		t.Error("file as archive parent")
	}
	r.Contract.AgySessionDir = &out
	if _, err := prepareReviewArchive(s, *b, r, opts); err == nil {
		t.Error("invalid session")
	}
	r.Contract.AgySessionDir = nil
	archives, session, err := archiveLocations(r, opts)
	if err != nil || session || filepath.Base(archives) != worktree.ReviewArchiveDir {
		t.Fatalf("fallback archive path %v %t %v", archives, session, err)
	}
	t.Setenv("BBX_CACHE_DIR", filepath.Join(out, "bad"))
	if _, err := prepareReviewArchive(s, *b, r, opts); err == nil {
		t.Error("unusable cache accepted")
	}
}

func TestReviewAmbiguousPublication(t *testing.T) {
	repo, s, _, _ := reviewFixture(t)
	r, closeReview, err := OpenBranchReview(repo, s, reviewTarget, s.ConfigDir)
	if err != nil {
		t.Fatal(err)
	}
	defer closeReview()
	instance, err := InstancePath(s, reviewTarget, false)
	if err != nil {
		t.Fatal(err)
	}
	opts := reviewOptions()
	out := filepath.Join(t.TempDir(), "out")
	opts.Out = &out
	interrupted := func(string, string, string) error {
		if err := os.Chmod(filepath.Dir(instance), 0); err != nil {
			t.Fatal(err)
		}
		return os.ErrPermission
	}
	defer os.Chmod(filepath.Dir(instance), 0700)
	_, err = CommitBranchReview(repo, s, r, reviewReport(), opts, interrupted)
	if !errors.Is(err, os.ErrPermission) {
		t.Fatalf("lost publication failure %v", err)
	}
	archive := filepath.Join(*r.Contract.AgySessionDir, "scratch", worktree.ReviewArchiveDir, r.InstanceID, "r1.json")
	if _, err := os.Stat(reviewStaging(archive)); err != nil {
		t.Fatalf("ambiguous evidence prematurely discarded: %v", err)
	}
}

func TestReviewDirectorySyncFailure(t *testing.T) {
	dir := runtimeenv.ResolveCanonicalPath(t.TempDir())
	record := worktree.BranchReviewRecord{OutPath: filepath.Join(dir, "r1.json")}
	if err := os.WriteFile(reviewStaging(record.OutPath), []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(dir, 0300); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	b := snapshot.NewBranchInstanceSnapshot(reviewTarget, "fresh")
	r := worktree.BranchReviewSnapshot{TargetRef: reviewTarget}
	s := NewState(t.TempDir(), t.TempDir())
	if err := commitStagedReview(s, b, r, reviewReport(), record, reviewOptions(), nil); err == nil {
		t.Error("missing directory sync failure")
	}
}
