package worktree_occ

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestMergeRecoveryErrors(t *testing.T) {
	repo, state, j := journalScenario(t)
	record := j.Record
	target, tip := record["target_ref"].(string), record["verified_sha"].(string)
	a := mergeAttempt{mergeCycle: mergeCycle{mergeRequest: mergeRequest{target: target, verified: tip}}, dest: "refs/heads/missing"}
	_, err := a.mergeInto(repo, state)
	journalError(t, err, "MAIN_BRANCH_MISSING")
	a.subbranch = true
	_, err = a.missingDestination(repo, state)
	journalError(t, err, "BASE_BRANCH_MISSING")
	a.files = mergeFiles{path: j.Path, pendingPath: j.PendingPath, previous: record}
	if got, err := a.missingDestination(repo, state); err != nil || got.receipt.InstanceID != "inst_j" {
		t.Fatalf("published child %v %#v", got, err)
	}
	missing := filepath.Join(repo, "absent")
	_, err = a.missingDestination(missing, state)
	journalError(t, err, "GIT_FAILED")
	record["main_after"] = "bad"
	_, err = a.missingDestination(repo, state)
	journalError(t, err, "GIT_FAILED")
	_, err = a.mergeInto(repo, state)
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	a.dest = vocab.MainRef
	_, err = a.mergeInto(missing, state)
	journalError(t, err, "GIT_FAILED")
	_, err = a.mergeInto(repo, state)
	journalError(t, err, "GIT_FAILED")
	sibling := journalGit(t, repo, "commit-tree", tip+"^{tree}", "-p", tip, "-m", "later")
	record["main_after"] = sibling
	_, err = a.mergeInto(repo, state)
	journalError(t, err, "BASE_MOVED")
	a.subbranch = false
	_, err = a.mergeInto(repo, state)
	journalError(t, err, "MAIN_MOVED")
	a.files.previous = nil
	_, err = a.mergeInto(repo, state)
	journalError(t, err, "CHILD_SHA_MISMATCH")
	journalGit(t, repo, "update-ref", target, tip)
	_, _, err = a.checkedSource(repo, state)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	_, _, err = a.checkedSource(missing, state)
	journalError(t, err, "GIT_FAILED")
	if _, err := takeoverResult(state, target); err == nil {
		t.Fatal("unowned takeover")
	}
}

func TestMergeInputs(t *testing.T) {
	repo, state, b, tip := reviewForMerge(t, "codex")
	target := string(b.TargetRef)
	a := mergeAttempt{mergeCycle: mergeCycle{mergeRequest: mergeRequest{target: target, verified: tip}}, snapshot: &b, dest: vocab.MainRef}
	base := journalGit(t, repo, "rev-parse", "HEAD")
	sealed := vocab.CommitOID(base)
	b.MergedVerifiedSHA = &sealed
	_, err := a.mergeInto(repo, state)
	journalError(t, err, "BRANCH_INSTANCE_SEALED")
	b.MergedVerifiedSHA = nil
	wt := ChildPath(state, target)
	dirty := filepath.Join(wt, "dirty")
	if err := os.WriteFile(dirty, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := a.checkedSource(repo, state); err == nil {
		t.Fatal("dirty checkout")
	}
	if err := os.Remove(dirty); err != nil {
		t.Fatal(err)
	}
	a.subbranch = true
	_, err = a.mergeInto(repo, state)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	a.subbranch = false
	p := publication{current: "unknown"}
	_, err = a.prepareMain(repo, wt, &p)
	journalError(t, err, "GIT_FAILED")
	p.current = journalGit(t, repo, "commit-tree", base+"^{tree}", "-p", base, "-m", "moved")
	_, err = a.prepareMain(repo, wt, &p)
	journalError(t, err, "NON_FAST_FORWARD")
	p.current = base
	a.dest = "refs/heads/missing"
	_, err = a.prepareMain(repo, wt, &p)
	journalError(t, err, "WORKTREE_MISMATCH")
	a.dest = vocab.MainRef
	if err := os.WriteFile(filepath.Join(repo, "dirty"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	_, err = a.prepareMain(repo, wt, &p)
	journalError(t, err, "DIRTY_WORKTREE")
	if err := os.Remove(filepath.Join(repo, "dirty")); err != nil {
		t.Fatal(err)
	}
	_, err = Merge(repo, state, target, tip, false, func(worktree.MergeConfirmation) (bool, error) {
		b.ContractVersion++
		return true, SaveBranchSnapshot(state, b, SaveSnapshotOptions{})
	})
	journalError(t, err, "MERGE_CONFIRMATION_STALE")
}
func TestMergePolicyFailures(t *testing.T) {
	repo, state, j := journalScenario(t)
	tip, target := j.Record["verified_sha"].(string), j.Record["target_ref"].(string)
	m := mergeRequest{target: target, verified: tip}
	cycle := mergeCycle{mergeRequest: m}
	bad := NewState(filepath.Join(repo, "file"), "")
	if _, err := cycle.lockedDecision(repo, bad); err == nil {
		t.Fatal("missing lock")
	}
	if _, err := m.files(repo, bad, nil); err == nil {
		t.Fatal("invalid merge dir")
	}
	if _, err := cycle.lockedDecision(filepath.Join(repo, "absent"), state); err == nil {
		t.Fatal("missing repo")
	}
	instance, err := InstancePath(state, target, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, instance, map[string]any{})
	if _, err := cycle.lockedDecision(repo, state); err == nil {
		t.Fatal("bad instance")
	}
	if err := os.Remove(instance); err != nil {
		t.Fatal(err)
	}
	marker(t, j.PendingPath, []any{})
	if _, err := cycle.lockedDecision(repo, state); err == nil {
		t.Fatal("bad pending")
	}
	j.Record["dest_ref"] = target
	j.Record["target_ref"] = "refs/heads/feat/y"
	journalGit(t, repo, "update-ref", target, tip)
	j.Record["run_ids"] = []any{"bad..id"}
	marker(t, j.PendingPath, j.Record)
	_, err = cycle.lockedDecision(repo, state)
	journalError(t, err, "BAD_RUN_ID")
	j.Record["run_ids"] = []any{"job"}
	marker(t, j.PendingPath, j.Record)
	if err := state.SaveRun(map[string]any{"run_id": "job", "target_ref": target, "instance_id": "old", "slices": map[string]any{}}); err != nil {
		t.Fatal(err)
	}
	_, err = cycle.lockedDecision(repo, state)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	existsJournal(t, j.Path, true)
	runs, err := state.Subdir(vocab.RunLocksSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, filepath.Join(runs, "bad.json"), []any{})
	if _, err = cycle.lockedDecision(repo, state); err == nil {
		t.Fatal("bad run")
	}
	if err := os.Remove(filepath.Join(runs, "bad.json")); err != nil {
		t.Fatal(err)
	}
	lock, err := state.LockPath("job", nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(lock, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err = cycle.lockedDecision(repo, state); err == nil {
		t.Fatal("bad run lock")
	}
}

func TestPendingDestinationMoved(t *testing.T) {
	repo, state, j := journalScenario(t)
	tip := j.Record["verified_sha"].(string)
	m := mergeRequest{target: j.Record["target_ref"].(string), verified: tip}
	pending := filepath.Join(filepath.Dir(j.Path), "."+tip+".pending")
	j.Record["main_after"] = journalGit(t, repo, "commit-tree", tip+"^{tree}", "-p", j.Record["main_before"].(string), "-m", "lost")
	marker(t, pending, j.Record)
	files, err := m.files(repo, state, nil)
	if err != nil || files.pending != nil {
		t.Fatal("lost CAS", files, err)
	}
	existsJournal(t, pending, false)
	dest := "refs/heads/alias"
	journalGit(t, repo, "symbolic-ref", dest, vocab.MainRef)
	j.Record["dest_ref"] = dest
	marker(t, pending, j.Record)
	_, err = m.files(repo, state, nil)
	journalError(t, err, "SYMBOLIC_REF_DENY")
}

func TestMergeEvidenceFailure(t *testing.T) {
	repo, state, b, tip := reviewForMerge(t, "agy")
	target := string(b.TargetRef)
	a := mergeAttempt{mergeCycle: mergeCycle{mergeRequest: mergeRequest{target: target, verified: tip}}, snapshot: &b, dest: vocab.MainRef}
	p := publication{source: target, current: journalGit(t, repo, "rev-parse", "HEAD"), after: tip}
	a.runs = map[string]map[string]any{"job": {"instance_id": b.InstanceID, "pending_landing": map[string]any{"x": 1}, "pending_f3_landing": map[string]any{"x": 2}}}
	if _, err := a.publishMerge(repo, state, p); err == nil {
		t.Fatal("both journals accepted")
	}
	a.runs = nil
	if _, _, err := a.mergeEvidence(repo, NewState(filepath.Join(repo, "file"), ""), p); err == nil {
		t.Fatal("history ignored")
	}
	if _, err := publishedReviews(b.Reviews, map[string]any{"r1.json": map[string]any{}}); err == nil {
		t.Fatal("missing review interval")
	}
	a.files.path = filepath.Join(repo, "missing", "receipt.json")
	record := map[string]any{"main_after": "not-an-oid"}
	if err := a.prepareMerge(repo, record, nil); err == nil {
		t.Fatal("bad ref")
	}
	record["main_after"] = tip
	if err := a.prepareMerge(repo, record, nil); err == nil {
		t.Fatal("bad history")
	}
	p.source = "refs/heads/unknown"
	if _, err := a.publishMerge(repo, state, p); err == nil {
		t.Fatal("unverified source")
	}
	p.source = target
	p.advisories = []string{"advisory"}
	dir, err := state.Subdir(vocab.MergesSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	a.files, err = mergeRecords(dir, target, b.InstanceID, tip, tip)
	if err != nil {
		t.Fatal(err)
	}
	out, err := a.publishMerge(repo, state, p)
	if err != nil || strings.Join(out.receipt.HotspotAdvisories, "") != "advisory" {
		t.Fatal(out, err)
	}
}

func TestMergeUsesFrozenDraft(t *testing.T) {
	repo, state, _, base := mergeScenario(t, "agy")
	p := deliveryBranch(t, repo, state, "refs/heads/feat/task", vocab.MainRef, "agy")
	parentWT := ChildPath(state, string(p.TargetRef))
	draftWork := filepath.Join(t.TempDir(), "source")
	journalGit(t, repo, "worktree", "add", "--detach", "-q", draftWork, base)
	if err := os.Mkdir(filepath.Join(draftWork, "src"), 0700); err != nil {
		t.Fatal(err)
	}
	draft := replayCommit(t, draftWork, "src/draft.txt", "accepted")
	d := journalDelegation(t, state, "ESCALATED")
	d.ParentInstanceID = p.InstanceID
	d.ParentContractVersion = p.ContractVersion
	d.FrozenDraftSHA = &draft
	d.BaseSHA = base
	d.Gate = "go version"
	if err := SaveDelegation(state, d); err != nil {
		t.Fatal(err)
	}
	target := vocab.HeadsPrefix + d.ChildBranch
	child := worktree.BranchInstanceSnapshot{TargetRef: vocab.BranchRef(target), InstanceID: d.ChildInstanceID, ContractVersion: 1, Coordinator: "agy",
		Contract: worktree.BranchContract{BaseRef: string(p.TargetRef), Gate: d.Gate, Protect: []string{}, AllowedScope: []string{}}, Reviews: []worktree.BranchReviewRecord{}, MergedChildren: []worktree.MergedChildRecord{}}
	if err := SaveBranchSnapshot(state, child, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	journalGit(t, repo, "update-ref", DraftRef(d), draft)
	run := map[string]any{"instance_id": p.InstanceID, "target_ref": string(p.TargetRef), "run_id": "parent", "slices": map[string]any{}}
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	_, err := Takeover(repo, state, d.ChildBranch, strings.Repeat("A", 40))
	journalError(t, err, "DRAFT_MISMATCH")
	result, err := Takeover(repo, state, d.ChildBranch, draft)
	if err != nil || result["takeover_oid"] != draft || result["ok"] != true {
		t.Fatalf("takeover: %v %#v", result, err)
	}
	if current := journalGit(t, parentWT, "rev-parse", "HEAD"); current != draft {
		t.Fatalf("parent remained %s", current)
	}
}

func TestMergeRecoveryBoundaries(t *testing.T) {
	repo, state, j := journalScenario(t)
	target, tip := j.Record["target_ref"].(string), j.Record["verified_sha"].(string)
	a := mergeAttempt{mergeCycle: mergeCycle{mergeRequest: mergeRequest{target: target, verified: tip}}, dest: vocab.MainRef}
	if _, err := mergeHotspots(repo, repo, "bad-base", tip); err == nil {
		t.Fatal("missing hotspot base")
	}
	marker(t, j.Path, map[string]any{})
	_, err := a.recoverAndMerge(repo, state, []PendingMerge{j}, nil, RunsByTarget{})
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	d := worktree.DelegationLease{ChildBranch: vocab.ShortBranchName(target), ChildInstanceID: "inst_j"}
	_, err = a.recoverAndMerge(repo, state, nil, nil, siblingRuns(d))
	journalError(t, err, "OPEN_LEASES")
	a.subbranch = true
	a.files.previous = map[string]any{"delegation_id": "unknown"}
	if _, err := a.recoverAndMerge(repo, state, nil, nil, RunsByTarget{}); err == nil {
		t.Fatal("missing scope owner")
	}
	a.files.previous = nil
	a.dest = "refs/heads/feat/parent"
	d.ChildBranch = "feat/parent"
	_, err = a.recoverAndMerge(repo, state, nil, nil, siblingRuns(d))
	journalError(t, err, "OPEN_LEASES")
	a.subbranch = false
	path, err := InstancePath(state, target, true)
	if err != nil {
		t.Fatal(err)
	}
	marker(t, path, map[string]any{"instance_id": "broken"})
	if _, err := a.recoverAndMerge(repo, state, nil, nil, RunsByTarget{}); err == nil {
		t.Fatal("lost state failure")
	}
}

func TestChildGateDenied(t *testing.T) {
	repo, state, child, base := mergeScenario(t, "agy")
	child.Contract.Gate = "go version -unknown"
	cycle := mergeCycle{}
	gate := childGate{Child: child, Parent: child, Checkout: repo, Current: base, Landing: base}
	err := cycle.authorize(state, mergeDecision{gate: &gate}, nil)
	journalError(t, err, "CHILD_GATE_FAILED")
	gate.Checkout = filepath.Join(repo, "absent")
	if err := cycle.authorize(state, mergeDecision{gate: &gate}, nil); err == nil {
		t.Fatal("missing gate checkout accepted")
	}
}
