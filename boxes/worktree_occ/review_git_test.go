package worktree_occ

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func reviewGraph(t *testing.T) (string, string, string, string, string) {
	t.Helper()
	repo, base := verifyRepo(t)
	gitTestLine(t, repo, "checkout", "-qb", "topic")
	branch := gitTestCommit(t, repo, "feature", "one\n")
	gitTestLine(t, repo, "checkout", "-q", "main")
	upstream := gitTestCommit(t, repo, "other", "upstream\n")
	gitTestLine(t, repo, "checkout", "-q", "topic")
	gitTestLine(t, repo, "merge", "--no-ff", "-m", "sync", upstream)
	return repo, base, branch, upstream, gitTestLine(t, repo, "rev-parse", "HEAD")
}

func TestReviewGitFacts(t *testing.T) {
	repo, base, branch, upstream, head := reviewGraph(t)
	g := newReviewGit(repo)
	if !g.zeroOverlapSync(base, branch, upstream, head) || !g.zeroOverlapSync(base, branch, upstream, branch) || g.err != nil {
		t.Fatalf("clean sync: %v", g.err)
	}
	if g.zeroOverlapSync(base, branch, base, head) || g.zeroOverlapSync(base, branch, upstream, upstream) {
		t.Error("invalid sync")
	}
	if g.uniqueBase(branch, upstream) != base || g.uniqueBase(upstream, branch) != base {
		t.Error("asymmetric merge base")
	}
	row := worktree.MergedChildRecord{ParentBefore: vocab.CommitOID(branch), VerifiedSHA: vocab.CommitOID(upstream), ParentAfter: vocab.CommitOID(head)}
	child, valid := g.childFacts(row)
	if !valid || !slices.Equal(child.ChangedFiles, []string{"other"}) || !slices.Equal(child.MergeParents, []vocab.CommitOID{row.ParentBefore, row.VerifiedSHA}) {
		t.Fatalf("child %+v %v %v", child, valid, g.err)
	}
	mismatch := row
	mismatch.ChangedFiles = []string{"manual"}
	if _, ok := g.childFacts(mismatch); ok {
		t.Error("accepted stale derived paths")
	}
	mismatch.ParentAfter = vocab.CommitOID(base)
	if _, ok := g.childFacts(mismatch); ok {
		t.Error("accepted reversed ancestry")
	}
	mismatch.ParentAfter, mismatch.ParentBefore = row.ParentAfter, row.VerifiedSHA
	mismatch.VerifiedSHA = row.ParentBefore
	if _, ok := g.childFacts(mismatch); ok {
		t.Error("accepted reversed merge parents")
	}
	ff := worktree.MergedChildRecord{ParentBefore: vocab.CommitOID(base), VerifiedSHA: vocab.CommitOID(branch), ParentAfter: vocab.CommitOID(branch)}
	final := gitTestCommit(t, repo, "tail", "after\n")
	children, ok, direct := g.trunkFacts([]worktree.MergedChildRecord{ff, row}, base, final, nil)
	if !ok || len(children) != 2 || !slices.Equal(direct, []string{"tail"}) || g.err != nil {
		t.Fatalf("trunk %+v, %v %v", children, direct, g.err)
	}
	if _, valid, paths := g.trunkFacts([]worktree.MergedChildRecord{row, ff}, base, final, []string{"fallback"}); valid || !slices.Equal(paths, []string{"fallback"}) {
		t.Fatalf("broken chain: %v %v", valid, paths)
	}
	if _, valid, _ := g.trunkFacts([]worktree.MergedChildRecord{{}, ff}, base, head, nil); valid {
		t.Error("missing child accepted")
	}
	paths := map[string]bool{}
	g.intervalPaths(base, base, head, paths)
	if !paths["other"] || !paths["feature"] || g.err != nil {
		t.Fatalf("merge paths missing: %v %v", paths, g.err)
	}
	paths = map[string]bool{}
	g.intervalPaths(upstream, base, head, paths)
	if !paths["feature"] || paths["other"] || g.err != nil {
		t.Fatalf("upstream attributed as direct: %v %v", paths, g.err)
	}
	gitTestLine(t, repo, "checkout", "-q", "main")
	overlap := gitTestCommit(t, repo, "feature", "unrelated\n")
	if g.zeroOverlapSync(base, branch, overlap, branch) {
		t.Error("overlap accepted")
	}
	manual := gitTestLine(t, repo, "commit-tree", gitTestLine(t, repo, "rev-parse", branch+"^{tree}"), "-p", branch, "-p", upstream, "-m", "discard")
	paths = map[string]bool{}
	g.intervalPaths(upstream, base, manual, paths)
	if !paths["other"] || g.err != nil {
		t.Fatalf("manual resolution lost: %v %v", paths, g.err)
	}
	gitTestLine(t, repo, "checkout", "--orphan", "unrelated")
	unrelated := gitTestCommit(t, repo, "new", "unrelated\n")
	if g.zeroOverlapSync(unrelated, branch, overlap, branch) {
		t.Error("unrelated base accepted")
	}
	if g.zeroOverlapSync(base, unrelated, upstream, unrelated) {
		t.Error("missing merge base accepted")
	}
	join := gitTestLine(t, repo, "commit-tree", gitTestLine(t, repo, "rev-parse", head+"^{tree}"), "-p", branch, "-p", unrelated, "-m", "join")
	if _, ok := g.childFacts(worktree.MergedChildRecord{ParentBefore: vocab.CommitOID(branch), ParentAfter: vocab.CommitOID(join), VerifiedSHA: vocab.CommitOID(unrelated)}); ok {
		t.Error("unrelated histories accepted")
	}
	unavailable := newReviewGit(filepath.Join(repo, "missing"))
	unavailable.output("log")
	if unavailable.mergedExactly(base, branch, "") || unavailable.err == nil {
		t.Error("lost Git error")
	}
}

func TestReviewDiffDiagnostics(t *testing.T) {
	repo, base := verifyRepo(t)
	gitTestCommit(t, repo, "+first", "<<<<<<< HEAD\n\n")
	tip := gitTestCommit(t, repo, "normal", "fake:42: trailing whitespace.  \n \tfake:99: leftover conflict marker\n")
	check, err := reviewDiffCheck(repo, base+"..."+tip)
	if err != nil || !slices.Equal(check.ConflictMarkers, []string{"+first:1: leftover conflict marker"}) || len(check.WhitespaceWarnings) != 3 {
		t.Fatalf("diagnostics %+v %v", check, err)
	}
	if _, err := reviewDiffCheck(repo, base+"...missing"); err == nil {
		t.Error("missing revision accepted")
	}
	t.Setenv("PATH", t.TempDir())
	if _, err := reviewDiffCheck(repo, base); err == nil {
		t.Error("missing git accepted")
	}
}

func TestReviewIncrementalSnapshot(t *testing.T) {
	repo, base, branch, upstream, head := reviewGraph(t)
	r := worktree.BranchReviewSnapshot{ChildWT: repo, SandboxCWD: repo, BaseRef: vocab.MainRef, ContractVersion: 1, HeadSHA: vocab.CommitOID(head), MainBaseSHA: vocab.CommitOID(upstream),
		Reviews:        []worktree.BranchReviewRecord{{ContractVersion: 1, ReviewedSHA: vocab.CommitOID(branch), MainBaseSHA: vocab.CommitOID(base), BaseRef: vocab.MainRef}},
		MergedChildren: []worktree.MergedChildRecord{{ParentBefore: vocab.CommitOID(base), ParentAfter: vocab.CommitOID(branch), VerifiedSHA: vocab.CommitOID(branch)}}}
	if err := collectReviewFacts(&r); err != nil {
		t.Fatal(err)
	}
	if !r.IncrementalAncestorValid || !r.ZeroOverlapSyncProven || !r.MergedChildrenChainValid || !slices.Equal(r.PriorCoveredLandings, []vocab.CommitOID{vocab.CommitOID(branch)}) {
		t.Fatalf("incremental %+v", r)
	}
	r.SandboxCWD = t.TempDir()
	r.HeadSHA = "unknown"
	if err := collectReviewFacts(&r); err == nil {
		t.Error("bad checkout accepted")
	}
	if _, _, err := openFrozenReview(r, t.TempDir()); err == nil {
		t.Error("missing revision accepted")
	}
	if _, err := os.Stat(repo); err != nil || !strings.HasPrefix(string(r.BaseRef), "refs/") {
		t.Errorf("review peer: %v", err)
	}
}
