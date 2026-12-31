package worktree_occ

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func gateTree(t *testing.T) (string, *State, childGate) {
	t.Helper()
	repo, _, base := replayTestRepo(t, "base", "base", "contract.txt", "task")
	target, err := ChildRef("plan")
	if err != nil {
		t.Fatal(err)
	}
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(t.TempDir(), "workspace"))
	state.ConfigDir = t.TempDir()
	contract := snapshot.DefaultBranchContract()
	contract.Goal = "parent"
	session := t.TempDir()
	contract.AgySessionDir = &session
	parent, _, _, _, err := Child(repo, state, target, contract, "")
	if err != nil {
		t.Fatal(err)
	}
	child := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/leaf", "leaf")
	child.Contract.BaseRef = target
	child.Contract.Goal = "child"
	child.Contract.Gate = "git ls-files"
	child.Contract.AgySessionDir = &session
	loaded, err := registeredParent(repo, state, &child, target)
	if err != nil {
		t.Fatalf("registered parent: %#v", err)
	}
	return repo, state, childGate{Child: child, Parent: loaded, Checkout: parent, Current: base}
}

func gateChange(t *testing.T, repo, path, value string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(repo, path), []byte(value), 0644); err != nil {
		t.Fatal(err)
	}
	rebaseGit(t, repo, "add", path)
	rebaseGit(t, repo, "-c", "user.name=test", "-c", "user.email=fixture@example.org", "commit", "-qm", "gate")
	return rebaseGit(t, repo, "rev-parse", "HEAD")
}

func TestOCCChildGateContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_child_gate.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := roundList(fixture["cases"])
	if len(cases) != 2 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing gate cases")
	}
	for _, raw := range cases {
		tc := roundObject(raw)
		repo, state, q := gateTree(t)
		q.Current = gateChange(t, q.Checkout, roundText(tc["parent"]), "parent\n")
		q.Verified = gateChange(t, repo, roundText(tc["child"]), "child\n")
		ask, _, _, err := prepareChild(repo, state, q, nil, nil, 0, nil, false)
		if code := roundText(tc["code"]); code != "" {
			var e *vocab.BbxError
			if !errors.As(err, &e) || e.Code != code || !reflect.DeepEqual(e.Details["overlap_files"], []string{roundText(roundList(tc["overlap_files"])[0])}) {
				t.Fatalf("overlap %#v", err)
			}
			continue
		}
		if err != nil || ask == nil || ask.Landing == q.Verified {
			t.Fatalf("missing composite: %+v %#v", ask, err)
		}
		_, row, timing, err := prepareChild(repo, state, q, nil, ask, 7, nil, false)
		if err != nil || !slices.Equal(row.MergeParents, []vocab.CommitOID{vocab.CommitOID(q.Current), vocab.CommitOID(q.Verified)}) ||
			!slices.Equal(row.ChangedFiles, []string{roundText(roundList(tc["changed_files"])[0])}) ||
			timing.ChildGateMS != 7 || timing.MergeConstructMS < ask.ConstructMS || string(row.ParentAfter) != ask.Landing {
			t.Fatalf("row %+v timing %+v error %#v", row, timing, err)
		}
		if parents := rebaseGit(t, repo, "show", "-s", "--format=%P", ask.Landing); parents != q.Current+" "+q.Verified {
			t.Fatal(parents)
		}
		if current := rebaseGit(t, q.Checkout, "rev-parse", "HEAD"); current != q.Current {
			t.Fatal("gate advanced checkout")
		}
	}
}
func TestChildGateFastForward(t *testing.T) {
	repo, state, q := gateTree(t)
	q.Verified = gateChange(t, repo, "change", "child")
	rebaseGit(t, repo, "update-ref", string(q.Child.TargetRef), q.Verified)
	if ref, err := RefOID(state.Common, string(q.Child.TargetRef)); err != nil || ref != q.Verified {
		t.Fatalf("child ref %q want %q: %v", ref, q.Verified, err)
	}
	if got := combinedProtection([]string{"a", "a", "b"}, []string{"b", "c", "a"}); !slices.Equal(got, []string{"a", "b", "c"}) {
		t.Fatalf("protection order %v", got)
	}
	q.Child.Contract.Protect = []string{"docs/**"}
	q.Parent.Contract.Protect = []string{"parent/**", "docs/**"}
	ask, _, _, err := prepareChild(repo, state, q, nil, nil, 0, nil, false)
	if err != nil || ask == nil || ask.Landing != q.Verified {
		t.Fatalf("wanted fast forward: %v %#v", ask, err)
	}
	changed := q
	changed.Parent.ContractVersion++
	_, _, _, err = prepareChild(repo, state, changed, nil, ask, 5, nil, false)
	requireRebaseError(t, err, "BRANCH_CAS_FAILED")
	other := *ask
	other.Landing = q.Current
	_, _, _, err = prepareChild(repo, state, q, nil, &other, 5, nil, false)
	requireRebaseError(t, err, "BRANCH_CAS_FAILED")
	next, row, timing, err := prepareChild(repo, state, q, nil, ask, 5, nil, false)
	if err != nil || next != nil || len(row.MergeParents) != 0 || timing.ChildGateMS != 5 {
		t.Fatalf("record %+v %+v %#v", row, timing, err)
	}
	saved, err := LoadBranchSnapshot(state, string(q.Child.TargetRef))
	if err != nil || saved == nil || saved.GateVerifiedSHA == nil || string(*saved.GateVerifiedSHA) != q.Verified {
		t.Fatalf("missing gate evidence %+v %#v", saved, err)
	}
	q.Child = *saved
	pending := map[string]any{"main_after": q.Verified, "parent_instance_id": q.Parent.InstanceID, "timing": map[string]any{"child_gate_ms": 9, "merge_construct_ms": 13, "cas_checkout_ms": 2}}
	next, _, timing, err = prepareChild(repo, state, q, pending, nil, 0, nil, false)
	if err != nil || next != nil || timing.ChildGateMS != 9 || timing.MergeConstructMS != 13 || timing.CASCheckoutMS != 2 {
		t.Fatalf("reused evidence %+v %#v", timing, err)
	}
	lease := &worktree.DelegationLease{ParentInstanceID: q.Parent.InstanceID, ParentContractVersion: q.Parent.ContractVersion, BaseSHA: q.Current, WriteScope: []string{"change"}, ReadPins: []worktree.ReadPin{}}
	if next, _, _, err := prepareChild(repo, state, q, nil, nil, 0, lease, false); err != nil || next == nil {
		t.Fatalf("delegation reused standalone evidence: %v %#v", next, err)
	}
	if next, _, _, err := prepareChild(repo, state, q, nil, nil, 0, lease, true); err != nil || next != nil {
		t.Fatalf("takeover: %v %#v", next, err)
	}
}
func TestChildGateParentOwnership(t *testing.T) {
	repo, state, q := gateTree(t)
	dest := string(q.Parent.TargetRef)
	_, err := registeredParent(repo, state, nil, dest)
	requireRebaseError(t, err, "COORDINATOR_MISMATCH")
	_, err = registeredParent(repo, state, &q.Child, "refs/heads/feat/absent")
	requireRebaseError(t, err, "CHILD_WORKTREE_REQUIRED")
	if _, err = registeredParent(filepath.Join(repo, "missing"), state, &q.Child, dest); err == nil {
		t.Fatal("absent repository accepted")
	}
	sealed := vocab.CommitOID(q.Current)
	q.Parent.MergedVerifiedSHA = &sealed
	if err := SaveBranchSnapshot(state, q.Parent, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	_, err = registeredParent(repo, state, &q.Child, dest)
	requireRebaseError(t, err, "BASE_BRANCH_SEALED")
	bad := NewState(t.TempDir(), t.TempDir())
	if err := os.Symlink(bad.Common, bad.Root); err != nil {
		t.Fatal(err)
	}
	if _, err := registeredParent(repo, bad, &q.Child, dest); err == nil {
		t.Fatal("invalid state")
	}
}

func TestChildGateDelegationAndOverlap(t *testing.T) {
	repo, _, q := gateTree(t)
	q.Verified = gateChange(t, repo, "change", "child")
	for _, p := range []string{"../invalid", "a/.Git/HEAD", "protected/a"} {
		if err := protect([]string{p}, []string{"protected/**"}); err == nil {
			t.Fatalf("accepted %q", p)
		}
	}
	domain := vocab.NewError("git", "GIT_FAILED", "original")
	if childFence(domain) != domain {
		t.Fatal("lost domain error")
	}
	lease := &worktree.DelegationLease{WriteScope: []string{"not-this"}}
	_, _, err := childDelta(repo, q, nil, lease)
	requireRebaseError(t, err, "DELEGATION_MISMATCH")
	lease.ParentInstanceID, lease.ParentContractVersion, lease.BaseSHA = q.Parent.InstanceID, q.Parent.ContractVersion, q.Current
	lease.ReadPins = []worktree.ReadPin{{Path: "missing", BlobOID: q.Current}}
	if _, _, err := childDelta(repo, q, nil, lease); err == nil {
		t.Fatal("missing read pin")
	}
	lease.ReadPins = []worktree.ReadPin{}
	_, _, err = childDelta(repo, q, nil, lease)
	requireRebaseError(t, err, "GIT_FENCE_DENY")
	if _, _, err := childFiles(repo, q, "missing", nil, nil); err == nil {
		t.Fatal("unknown diff base")
	}
	if err := checkParentOverlap(repo, "missing", q.Current, nil); err == nil {
		t.Fatal("unknown parent")
	}
	if err := auditChildDiff(repo, q.Current, "missing", nil, lease); err == nil {
		t.Fatal("unknown delegation tip")
	}
	if err := checkChildLanding(repo, q.Current, "missing", nil, nil); err == nil {
		t.Fatal("unknown link tree")
	}
	if err := protectMergedPaths(repo, q.Current, "missing", nil); err == nil {
		t.Fatal("unknown protected tip")
	}
	q.Verified = rebaseGit(t, repo, "-c", "user.name=test", "-c", "user.email=fixture@example.org", "commit-tree", "HEAD^{tree}", "-m", "unrelated")
	_, _, err = childDelta(repo, q, nil, nil)
	requireRebaseError(t, err, "MERGE_OVERLAP_REQUIRES_SYNC")
	q.Verified = "not-a-revision"
	if _, _, err := childDelta(repo, q, nil, nil); err == nil {
		t.Fatal("invalid revision")
	}
}

func TestChildGateMergeConstruction(t *testing.T) {
	repo, _, q := gateTree(t)
	q.Current = gateChange(t, q.Checkout, "both", "parent")
	q.Verified = gateChange(t, repo, "both", "child")
	_, err := mergeCommit(repo, q.Current, q.Verified, "leaf", nil)
	requireRebaseError(t, err, "MERGE_CONFLICT")
	_, err = createChildCommit(repo, q.Current, q.Verified, "leaf", nil, GitResult{ReturnCode: 19})
	var e *vocab.BbxError
	if !errors.As(err, &e) || e.Code != "GIT_FAILED" || e.ExitCode != 19 || e.Message != "merge-tree" {
		t.Fatalf("unexpected failure %#v", err)
	}
	_, err = createChildCommit(repo, q.Current, q.Verified, "leaf", []string{"both"}, GitResult{Stdout: []byte(q.Verified)})
	requireRebaseError(t, err, "GIT_FENCE_DENY")
	if _, err = childLanding(repo, q, map[string]any{"main_after": q.Current}, nil, nil, false); err == nil {
		t.Fatalf("accepted tip as merge")
	}
	_, err = childLanding(repo, q, map[string]any{"main_after": q.Current}, nil, nil, true)
	requireRebaseError(t, err, "MERGE_RECORD_CONFLICT")
	t.Setenv("PATH", t.TempDir())
	if _, _, err := childDelta(repo, q, nil, nil); err == nil {
		t.Fatal("merge-base launched without Git")
	}
	if _, err = mergeCommit(repo, q.Current, q.Verified, "leaf", nil); err == nil {
		t.Fatal("merge launched without Git")
	}
}

func TestChildGateRejectedBeforePublication(t *testing.T) {
	repo, state, q := gateTree(t)
	q.Verified = gateChange(t, repo, "change", "child")
	reject := func(request childGate, pending map[string]any, code string) {
		t.Helper()
		ask, _, _, err := prepareChild(repo, state, request, pending, nil, 0, nil, false)
		if ask != nil || err == nil {
			t.Fatalf("accepted %+v", request)
		}
		if code != "" {
			requireRebaseError(t, err, code)
		}
	}
	reject(q, map[string]any{"parent_instance_id": "other"}, "BRANCH_INSTANCE_MISMATCH")
	bad := q
	bad.Parent.TargetRef = "refs/heads/feat/missing"
	reject(bad, nil, "")
	bad = q
	bad.Current = q.Verified
	reject(bad, nil, "")
	bad = q
	bad.Child.Contract.Gate = "  "
	reject(bad, nil, "CHILD_GATE_FAILED")
	bad = q
	bad.Child.Contract.Protect = []string{"change"}
	reject(bad, nil, "GIT_FENCE_DENY")
	pending := map[string]any{"parent_instance_id": q.Parent.InstanceID, "main_after": q.Current}
	reject(q, pending, "MERGE_RECORD_CONFLICT")
	pending["main_after"], pending["timing"] = q.Verified, "bad"
	if _, _, _, err := prepareChild(repo, state, q, pending, nil, 0, nil, true); err == nil {
		t.Fatal("invalid timing")
	}
	bad = q
	invalid := math.NaN()
	bad.Parent.Contract.DeadlineTS = &invalid
	if _, err := freezeChildGate(bad); err == nil {
		t.Fatal("invalid snapshot")
	}
	q.Child.Contract.Protect = []string{"original"}
	ask, _, _, err := prepareChild(repo, state, q, nil, nil, 0, nil, false)
	if err != nil {
		t.Fatal(err)
	}
	q.Child.Contract.Protect[0] = "new"
	if ask.Child.Contract.Protect[0] != "original" || sameChildRequest(q, *ask) {
		t.Fatal("gate referenced mutable scope")
	}
	blocked := NewState(t.TempDir(), t.TempDir())
	if err = os.Symlink(blocked.Common, blocked.Root); err != nil {
		t.Fatal(err)
	}
	q.Child.Contract.Protect[0] = "original"
	if _, _, _, err := prepareChild(repo, blocked, q, nil, ask, 5, nil, false); err == nil {
		t.Fatal("lost evidence silently accepted")
	}
	if err = os.Symlink("../outside", filepath.Join(repo, "link")); err != nil {
		t.Fatal(err)
	}
	rebaseGit(t, repo, "add", "link")
	rebaseGit(t, repo, "-c", "user.name=test", "-c", "user.email=fixture@example.org", "commit", "-qm", "link")
	q.Verified = rebaseGit(t, repo, "rev-parse", "HEAD")
	reject(q, nil, "GIT_FENCE_DENY")
}
