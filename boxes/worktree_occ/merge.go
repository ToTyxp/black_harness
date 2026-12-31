package worktree_occ

import (
	"cmp"
	"maps"
	"reflect"
	"slices"
	"time"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type mergeCycle struct {
	mergeRequest
	approved     *worktree.BranchInstanceSnapshot
	confirmation *worktree.MergeConfirmation
	gated        *childGate
	gateMS       int
}

type mergeDecision struct {
	receipt  worktree.MergeReceipt
	takeover map[string]any
	confirm  *worktree.MergeConfirmation
	branch   *worktree.BranchInstanceSnapshot
	gate     *childGate
}

type mergeConfirm func(worktree.MergeConfirmation) (bool, error)

func Merge(repo string, state *State, branch, verifiedSHA string, cleanup bool, confirm func(worktree.MergeConfirmation) (bool, error)) (worktree.MergeReceipt, error) {
	result, err := mergeBranchToBase(repo, state, branch, verifiedSHA, mergeRequest{cleanup: cleanup}, confirm)
	return result.receipt, err
}

func MergeBranch(repo string, state *State, branch, verifiedSHA string, cleanup bool) (worktree.MergeReceipt, error) {
	result, err := mergeBranchToBase(repo, state, branch, verifiedSHA, mergeRequest{cleanup: cleanup, subbranch: true}, nil)
	return result.receipt, err
}

func Takeover(repo string, state *State, branch, draftSHA string) (map[string]any, error) {
	result, err := mergeBranchToBase(repo, state, branch, draftSHA, mergeRequest{subbranch: true, takeover: true}, nil)
	return result.takeover, err
}

func mergeBranchToBase(repo string, state *State, branch, sha string, m mergeRequest, confirm mergeConfirm) (mergeDecision, error) {
	target, err := ChildRef(branch)
	if err != nil {
		return mergeDecision{}, err
	}
	verified, err := vocab.ParseCommitOID(sha, "merge")
	if err != nil {
		return mergeDecision{}, err
	}
	// Takeover binds the caller's exact draft spelling to the frozen lease.
	if m.takeover && string(verified) != sha {
		return mergeDecision{}, vocab.NewError("delegate", "DRAFT_MISMATCH", target)
	}
	m.target, m.verified = target, string(verified)
	cycle := mergeCycle{mergeRequest: m}
	for {
		result, err := cycle.lockedDecision(repo, state)
		if err != nil || (result.gate == nil && result.confirm == nil) {
			return result, err
		}
		// Neither the human nor the child checkout gate runs under an OCC lock.
		if err := cycle.authorize(state, result, confirm); err != nil {
			return mergeDecision{}, err
		}
	}
}

func (m *mergeCycle) authorize(state *State, result mergeDecision, confirm mergeConfirm) error {
	if gate := result.gate; gate != nil {
		start := time.Now()
		policy := reviewpolicy.GetReviewPolicy().Preflight.GateExecution
		checked, err := VerifyAt(gate.Checkout, gate.Child.Contract.Gate, gate.Landing, string(gate.Parent.TargetRef), gate.Current, &policy, state.ConfigDir)
		if err == nil && !checked.OK {
			failure := vocab.NewError("merge", "CHILD_GATE_FAILED", cmp.Or(checked.OutputTail, checked.Reason))
			failure.Details["gate_result"] = VerifyDict(checked)
			return failure
		}
		if err == nil {
			m.gated, m.gateMS = gate, int(time.Since(start).Milliseconds())
		}
		return err
	}
	if confirm != nil {
		prompt := *result.confirm
		prompt.HotspotAdvisories = slices.Clone(prompt.HotspotAdvisories)
		yes, err := confirm(prompt)
		if err != nil {
			return err
		}
		if yes {
			m.approved, m.confirmation = result.branch, result.confirm
			return nil
		}
	}
	return vocab.NewError("merge", "MERGE_CONFIRMATION_REQUIRED", m.target)
}

func (m mergeRequest) files(repo string, state *State, b *worktree.BranchInstanceSnapshot) (mergeFiles, error) {
	dir, err := state.Subdir(vocab.MergesSubdir, true)
	if err != nil {
		return mergeFiles{}, err
	}
	tip, err := RefOID(repo, m.target)
	if err != nil {
		return mergeFiles{}, err
	}
	id := ""
	if b != nil {
		id = b.InstanceID
	}
	files, err := mergeRecords(dir, m.target, id, m.verified, tip)
	if err != nil || files.pending == nil {
		return files, err
	}
	dest, _ := files.pending["dest_ref"].(string)
	tip, err = RefOID(repo, cmp.Or(dest, vocab.MainRef))
	if err != nil {
		return files, err
	}
	lost, err := DiscardStale(repo, files.pendingPath, files.pending, tip)
	if lost {
		files.pending = nil
	}
	return files, err
}

type mergeAttempt struct {
	mergeCycle
	files    mergeFiles
	dest     string
	d        *worktree.DelegationLease
	snapshot *worktree.BranchInstanceSnapshot
	runs     map[string]map[string]any
}

func (m mergeCycle) lockedDecision(repo string, state *State) (mergeDecision, error) {
	var empty mergeDecision
	locks := state.Locks()
	unlock, err := locks.PolicyLock()
	if err != nil {
		return empty, err
	}
	defer unlock()
	before, err := LoadBranchSnapshot(state, m.target)
	if err != nil {
		return empty, err
	}
	files, err := m.files(repo, state, before)
	if err != nil {
		return empty, err
	}
	prior := files.record()
	dest, _ := prior["dest_ref"].(string)
	if before != nil {
		dest = before.Contract.BaseRef
	}
	dest = cmp.Or(dest, vocab.MainRef)
	d, err := m.delegation(repo, state, before, prior)
	if err != nil {
		return empty, err
	}
	if err := m.checkDestination(dest); err != nil {
		return empty, err
	}
	a := mergeAttempt{mergeCycle: m, files: files, dest: dest, d: d}
	pending, err := IncludedPendingMerges(repo, state, []string{dest}, []string{m.target, dest})
	if err != nil {
		return empty, err
	}
	needed, err := pendingOwners(pending, "")
	if err != nil {
		return empty, err
	}
	all, hot, err := state.RunsByTarget()
	if err != nil {
		return empty, err
	}
	if m.subbranch {
		for id := range all[dest] {
			needed[id] = true
		}
	}
	for id := range all[m.target] {
		needed[id] = true
	}
	for _, id := range slices.Sorted(maps.Keys(needed)) {
		runUnlock, err := locks.RunLock(id)
		if err != nil {
			return empty, err
		}
		defer runUnlock()
	}
	return a.recoverAndMerge(repo, state, pending, all, hot)
}

func (a mergeAttempt) recoverAndMerge(repo string, state *State, pending []PendingMerge, all, hot RunsByTarget) (mergeDecision, error) {
	var empty mergeDecision
	recovered, err := FinishIncludedMerges(repo, state, pending, a.files.pendingPath)
	if err == nil && len(recovered) > 0 {
		err = state.RefreshRunsByTarget(all, hot, slices.Sorted(maps.Keys(recovered)))
	}
	if err != nil {
		return empty, err
	}
	a.runs = all[a.target]
	if err := RequireClear(state, a.target, "merge", runsAt(hot, a.target)); err != nil {
		return empty, err
	}
	if a.subbranch {
		owner, err := parentScopeOwner(state, a.d, a.files.previous)
		if err != nil {
			return empty, err
		}
		if err := requireParentClear(state, a.dest, owner, hot); err != nil {
			return empty, err
		}
	}
	a.snapshot, err = LoadBranchSnapshot(state, a.target)
	if err != nil {
		return empty, err
	}
	if a.approved != nil && !reflect.DeepEqual(a.approved, a.snapshot) {
		return empty, vocab.NewError("merge", "MERGE_CONFIRMATION_STALE", a.target)
	}
	result, err := a.mergeInto(repo, state)
	if err == nil && a.takeover {
		result.takeover, err = takeoverResult(state, a.target)
	}
	return result, err
}

func takeoverResult(state *State, target string) (map[string]any, error) {
	current, err := Lookup(state, target)
	if err != nil || current == nil {
		return nil, err
	}
	result, err := RecordMap(*current)
	if err == nil {
		result["ok"] = true
	}
	return result, err
}
