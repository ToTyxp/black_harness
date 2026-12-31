package worktree_occ

import (
	"errors"
	"reflect"
	"slices"
	"strings"
	"time"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

// Landing and ConstructMS are outputs of the first pass. Compare the
// original inputs again after the gate releases the policy lock.
type childGate struct {
	Child, Parent                        worktree.BranchInstanceSnapshot
	Checkout, Verified, Current, Landing string
	ConstructMS                          int
}

func sameChildRequest(a, b childGate) bool {
	a.Landing, a.ConstructMS = "", 0
	b.Landing, b.ConstructMS = "", 0
	return reflect.DeepEqual(a, b)
}

func registeredParent(repo string, state *State, child *worktree.BranchInstanceSnapshot, dest string) (worktree.BranchInstanceSnapshot, error) {
	parent, err := LoadBranchSnapshot(state, dest)
	if err != nil {
		return worktree.BranchInstanceSnapshot{}, err
	}
	path := ""
	if parent != nil {
		path, err = RegisteredChild(repo, state, dest)
		if err != nil {
			return worktree.BranchInstanceSnapshot{}, err
		}
	}
	if path == "" {
		return worktree.BranchInstanceSnapshot{}, vocab.NewError("merge", "CHILD_WORKTREE_REQUIRED", dest)
	}
	if parent.MergedVerifiedSHA != nil {
		return worktree.BranchInstanceSnapshot{}, vocab.NewError("merge", "BASE_BRANCH_SEALED", dest)
	}
	if child == nil || child.Coordinator != parent.Coordinator {
		return worktree.BranchInstanceSnapshot{}, vocab.NewError("merge", "COORDINATOR_MISMATCH", dest)
	}
	return *parent, nil
}

func childFence(err error) error {
	var domain *vocab.BbxError
	if errors.As(err, &domain) {
		return err
	}
	return vocab.NewError("merge", "GIT_FENCE_DENY", err.Error())
}

func protect(paths, patterns []string) error {
	for _, path := range paths {
		if pathrules.IsMetadataPath(path) {
			return vocab.NewError("merge", "GIT_FENCE_DENY", "Protected path: "+path)
		}
		matched, err := pathrules.MatchesPathGlobs(path, patterns)
		if err != nil {
			return childFence(err)
		}
		if matched {
			return vocab.NewError("merge", "GIT_FENCE_DENY", "Protected path: "+path)
		}
	}
	return nil
}

func auditPaths(paths, patterns []string, lease *worktree.DelegationLease) error {
	scope := map[string]any{"allowed": lease.WriteScope, "protected": patterns}
	for _, path := range paths {
		if err := hooks.CheckPath(path, scope); err != nil {
			return childFence(err)
		}
	}
	return nil
}

func childDelta(repo string, q childGate, patterns []string, lease *worktree.DelegationLease) ([]string, bool, error) {
	git := newReviewGit(repo)
	base := git.uniqueBase(q.Current, q.Verified)
	if git.err != nil {
		return nil, false, git.err
	}
	if lease != nil {
		if lease.ParentInstanceID != q.Parent.InstanceID || lease.ParentContractVersion != q.Parent.ContractVersion || base != lease.BaseSHA {
			return nil, false, vocab.NewError("merge", "DELEGATION_MISMATCH", string(q.Child.TargetRef))
		}
		if _, err := ReadPins(repo, q.Current, lease.ReadPins); err != nil {
			return nil, false, err
		}
	} else if base == "" {
		return nil, false, vocab.NewError("merge", "MERGE_OVERLAP_REQUIRES_SYNC", string(q.Child.TargetRef))
	}
	return childFiles(repo, q, base, patterns, lease)
}

func childFiles(repo string, q childGate, base string, patterns []string, lease *worktree.DelegationLease) ([]string, bool, error) {
	files, err := DiffPaths(repo, base, q.Verified)
	if err != nil {
		return nil, false, err
	}
	paths := files
	if lease != nil {
		paths, err = Touched(repo, base, q.Verified, files)
		if err == nil {
			err = auditPaths(paths, patterns, lease)
		}
	} else {
		err = protect(files, patterns)
	}
	if err != nil {
		return nil, false, err
	}
	if q.Current != base {
		if err := checkParentOverlap(repo, base, q.Current, paths); err != nil {
			return nil, false, err
		}
	}
	return files, q.Current == base, nil
}

func checkParentOverlap(repo, base, current string, paths []string) error {
	parent, err := DiffPaths(repo, base, current)
	if err != nil {
		return err
	}
	names := map[string]bool{}
	for _, path := range parent {
		names[pathrules.Fold(path)] = true
	}
	var overlap []string
	for _, path := range paths {
		if names[pathrules.Fold(path)] {
			overlap = append(overlap, path)
		}
	}
	if len(overlap) > 0 {
		slices.Sort(overlap)
		failure := vocab.NewError("merge", "MERGE_OVERLAP_REQUIRES_SYNC", strings.Join(overlap, ", "))
		failure.Details = map[string]any{"overlap_files": overlap}
		return failure
	}
	return nil
}

func mergeCommit(repo, current, verified, target string, patterns []string) (string, error) {
	merged, err := MergeTree(repo, false, current, verified)
	if err != nil {
		return "", err
	}
	return createChildCommit(repo, current, verified, target, patterns, merged)
}

func createChildCommit(repo, current, verified, target string, patterns []string, merged GitResult) (string, error) {
	if merged.ReturnCode == 1 {
		return "", vocab.NewError("merge", "MERGE_CONFLICT", target)
	}
	if merged.ReturnCode != 0 {
		detail := strings.TrimSpace(string(merged.Stderr))
		if detail == "" {
			detail = "merge-tree"
		}
		failure := vocab.NewError("git", "GIT_FAILED", detail)
		failure.ExitCode = merged.ReturnCode
		return "", failure
	}
	tree := strings.TrimSpace(string(merged.Stdout))
	if err := protectMergedPaths(repo, current, tree, patterns); err != nil {
		return "", err
	}
	return Line(repo, "-c", "user.name="+WorkerGitName, "-c", "user.email="+WorkerGitEmail, "commit-tree", "--no-gpg-sign", tree, "-p", current, "-p", verified, "-m", "Merge "+target)
}

func protectMergedPaths(repo, current, after string, patterns []string) error {
	paths, err := DiffPaths(repo, current, after)
	if err != nil {
		return err
	}
	return protect(paths, patterns)
}

func childLanding(repo string, q childGate, pending map[string]any, gated *childGate, patterns []string, fast bool) (string, error) {
	if fast {
		if len(pending) > 0 && pending["main_after"] != q.Verified {
			return "", vocab.NewError("merge", "MERGE_RECORD_CONFLICT", q.Verified)
		}
		return q.Verified, nil
	}
	if len(pending) == 0 && gated == nil {
		return mergeCommit(repo, q.Current, q.Verified, string(q.Child.TargetRef), patterns)
	}
	after, _ := pending["main_after"].(string)
	if len(pending) == 0 {
		after = gated.Landing
	}
	if err := checkComposite(repo, q.Current, q.Verified, after); err != nil {
		return "", err
	}
	return after, protectMergedPaths(repo, q.Current, after, patterns)
}

func checkChildLanding(repo, current, after string, patterns []string, lease *worktree.DelegationLease) error {
	allowed := []string{"**"}
	if lease != nil {
		allowed = lease.WriteScope
	}
	scope := map[string]any{"allowed": allowed, "protected": patterns}
	if err := CheckChangedLinks(repo, current, after, scope); err != nil {
		return childFence(err)
	}
	if lease == nil {
		return nil
	}
	return auditChildDiff(repo, current, after, patterns, lease)
}

func auditChildDiff(repo, current, after string, patterns []string, lease *worktree.DelegationLease) error {
	paths, err := DiffPaths(repo, current, after)
	if err != nil {
		return err
	}
	return auditPaths(paths, patterns, lease)
}

func combinedProtection(parent, child []string) []string {
	patterns := []string{}
	seen := map[string]bool{}
	for _, pattern := range slices.Concat(parent, child) {
		if !seen[pattern] {
			patterns = append(patterns, pattern)
			seen[pattern] = true
		}
	}
	return patterns
}

// The caller releases the branch locks while running the gate. Freeze
// nested slices and pointers so changes to either contract are observable.
func freezeChildGate(q childGate) (*childGate, error) {
	record, err := RecordMap(q)
	if err != nil {
		return nil, err
	}
	var frozen childGate
	return &frozen, DecodeRecord(record, &frozen)
}

func prepareChild(repo string, state *State, q childGate, pending map[string]any, gated *childGate, gateMS int, lease *worktree.DelegationLease, takeover bool) (ask *childGate, row worktree.MergedChildRecord, timing worktree.MergeTiming, err error) {
	if gated != nil && !sameChildRequest(q, *gated) {
		err = vocab.NewError("merge", "BRANCH_CAS_FAILED", string(q.Child.TargetRef))
		return
	}
	target := string(q.Parent.TargetRef)
	if len(pending) > 0 && pending["parent_instance_id"] != q.Parent.InstanceID {
		err = vocab.NewError("merge", "BRANCH_INSTANCE_MISMATCH", target)
		return
	}
	checkout, err := CheckoutForUpdate(repo, target, true)
	if err != nil {
		return
	}
	expected := q.Current
	if len(pending) > 0 {
		expected, _ = pending["main_after"].(string)
	}
	if _, err = NeedsCheckoutUpdate(checkout, target, q.Current, expected, len(pending) > 0); err != nil {
		return
	}
	if strings.TrimSpace(q.Child.Contract.Gate) == "" {
		err = vocab.NewError("merge", "CHILD_GATE_FAILED", "Child gate is required")
		return
	}
	start := time.Now()
	patterns := combinedProtection(q.Parent.Contract.Protect, q.Child.Contract.Protect)
	files, fast, err := childDelta(repo, q, patterns, lease)
	if err != nil {
		return
	}
	after, err := childLanding(repo, q, pending, gated, patterns, fast)
	if err != nil {
		return
	}
	if gated != nil && gated.Landing != after {
		err = vocab.NewError("merge", "BRANCH_CAS_FAILED", string(q.Child.TargetRef))
		return
	}
	if err = checkChildLanding(repo, q.Current, after, patterns, lease); err != nil {
		return
	}
	cacheable := fast && lease == nil
	child := q.Child
	cached := cacheable && child.GateVerifiedSHA != nil && string(*child.GateVerifiedSHA) == q.Verified && child.GateVerifiedContractVersion != nil && *child.GateVerifiedContractVersion == child.ContractVersion
	if !takeover && !cached && gated == nil {
		q.Landing, q.ConstructMS = after, int(time.Since(start).Milliseconds())
		ask, err = freezeChildGate(q)
		return
	}
	verified, current := vocab.CommitOID(q.Verified), vocab.CommitOID(q.Current)
	if gated != nil && cacheable {
		child.GateVerifiedSHA = &verified
		child.GateVerifiedContractVersion = &child.ContractVersion
		if err = SaveBranchSnapshot(state, child, SaveSnapshotOptions{}); err != nil {
			return
		}
	}
	parents := []vocab.CommitOID{}
	if !fast {
		parents = []vocab.CommitOID{current, verified}
	}
	row = worktree.MergedChildRecord{ChildRef: child.TargetRef, InstanceID: child.InstanceID, VerifiedSHA: verified,
		ParentBefore: current, ParentAfter: vocab.CommitOID(after), ChangedFiles: append([]string{}, files...), MergeParents: parents}
	if data, present := pending["timing"]; present {
		record, ok := data.(map[string]any)
		if !ok {
			err = mergeConflict(q.Verified)
			return
		}
		err = DecodeRecord(record, &timing)
	} else {
		timing.MergeConstructMS = int(time.Since(start).Milliseconds())
		if gated != nil {
			timing.MergeConstructMS += gated.ConstructMS
		}
		timing.ChildGateMS = gateMS
	}
	return
}
