package worktree_occ

import (
	"errors"
	"maps"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type gcOwnership struct {
	main                      string
	targets, active           map[string]bool
	receipts, merged, pending map[string]map[string]any
	snapshots                 []worktree.BranchInstanceSnapshot
	delegations               []worktree.DelegationLease
}

// Read the identity before either branch discovery or the ownership recheck
// can consume a pending merge. A vanished journal is a normal concurrent exit.
func gcReadPending(path string) (map[string]any, error) {
	row, err := ReadJSON(path)
	if err != nil || len(row) == 0 {
		return row, err
	}
	if id, _ := row["instance_id"].(string); id == "" {
		return nil, vocab.NewError("gc", "MERGE_RECORD_CONFLICT", path)
	}
	return row, nil
}

func gcPending(state *State) (map[string]map[string]any, error) {
	dir, err := state.Subdir(vocab.MergesSubdir, false)
	if err != nil {
		return nil, err
	}
	paths, err := Scan(dir, ".*.pending", false)
	if err != nil {
		return nil, err
	}
	pending := map[string]map[string]any{}
	for _, path := range paths {
		row, err := gcReadPending(path)
		if err != nil {
			return nil, err
		}
		if len(row) > 0 {
			pending[path] = row
		}
	}
	return pending, nil
}

// Discovery and the pre-deletion scan both read fresh JSON. An earlier valid
// observation never guarantees that the next record belongs to a known owner.
func gcRuns(state *State) ([]map[string]any, error) {
	runs, err := Runs(state)
	if err != nil {
		return nil, err
	}
	for _, run := range runs {
		id, _ := run["instance_id"].(string)
		target, _ := run["target_ref"].(string)
		rid, _ := run["run_id"].(string)
		items, _ := run["slices"].(map[string]any)
		if id == "" || rid == "" || target == "" || items == nil {
			return nil, vocab.NewError("gc", "RUN_CHANGED", rid)
		}
		for _, item := range items {
			if row, _ := item.(map[string]any); row == nil {
				return nil, vocab.NewError("gc", "RUN_CHANGED", rid)
			}
		}
	}
	return runs, nil
}

func gcReceipts(state *State) (map[string]map[string]any, error) {
	receipts, err := state.Records(vocab.MergesSubdir)
	if err != nil {
		return nil, err
	}
	byInstance := map[string]map[string]any{}
	for _, receipt := range receipts {
		identity, _ := receipt["instance_id"].(string)
		target, _ := receipt["target_ref"].(string)
		after, _ := receipt["main_after"].(string)
		if identity == "" || target == "" || !vocab.CommitOIDRE.MatchString(after) {
			return nil, vocab.NewError("gc", "MERGE_RECORD_CONFLICT", identity)
		}
		byInstance[identity] = receipt
	}
	return byInstance, nil
}

func gcOwners(repo string, state *State, runs []map[string]any, busy map[string]bool) (gcOwnership, error) {
	main, e1 := RefOID(repo, vocab.MainRef)
	receipts, e2 := gcReceipts(state)
	pending, e3 := gcPending(state)
	snapshots, e4 := BranchSnapshots(state)
	delegations, e5 := EffectiveDelegations(state)
	trees, e6 := Worktrees(repo)
	refs, e7 := Line(repo, "for-each-ref", "--format=%(refname)", "refs/heads/")
	if err := errors.Join(e1, e2, e3, e4, e5, e6, e7); err != nil {
		return gcOwnership{}, err
	}
	v := gcOwnership{main: main, pending: pending, snapshots: snapshots, delegations: delegations,
		active: map[string]bool{}, targets: map[string]bool{}, receipts: receipts, merged: map[string]map[string]any{}}
	for _, entry := range trees {
		v.targets[entry.Branch] = true
	}
	for ref := range strings.Lines(refs) {
		v.targets[strings.TrimSuffix(ref, "\n")] = true
	}
	if err := v.classifyMerges(repo); err != nil {
		return gcOwnership{}, err
	}
	return v, v.markActive(runs, busy)
}

const gcReachabilityThreshold = 3

func (v gcOwnership) classifyMerges(repo string) error {
	reachable := map[string]bool{}
	bulk := v.main != "" && len(v.receipts) > gcReachabilityThreshold
	if bulk {
		lines, err := Line(repo, "rev-list", v.main, "--")
		if err != nil {
			return err
		}
		for _, oid := range strings.Fields(lines) {
			reachable[oid] = true
		}
	}
	for _, id := range slices.Sorted(maps.Keys(v.receipts)) {
		row := v.receipts[id]
		after, _ := row["main_after"].(string)
		merged := reachable[after]
		if v.main != "" && !bulk {
			var err error
			merged, err = Ancestor(repo, after, v.main)
			if err != nil {
				return err
			}
		}
		if merged {
			v.merged[id] = row
		} else {
			v.active[id] = true
		}
	}
	return nil
}

func (v gcOwnership) markActive(runs []map[string]any, busy map[string]bool) error {
	for _, row := range v.pending {
		id, _ := row["instance_id"].(string)
		v.active[id] = true
	}
	for _, s := range v.snapshots {
		if v.merged[s.InstanceID] == nil && v.targets[string(s.TargetRef)] {
			v.active[s.InstanceID] = true
		}
	}
	for _, run := range runs {
		open, err := OpenInRun(run)
		if err != nil {
			return err
		}
		id := run["instance_id"].(string)
		if len(open) > 0 || busy[run["run_id"].(string)] || v.protectRun(run, v.merged[id]) {
			v.active[id] = true
		}
	}
	for _, lease := range v.delegations {
		if lease.State == worktree.DelegationActive {
			v.active[lease.ParentInstanceID] = true
			v.active[lease.ChildInstanceID] = true
		}
	}
	return nil
}

func gcRunMerged(row map[string]any, rid string) bool {
	ids, _ := row["run_ids"].([]any)
	return slices.Contains(ids, any(rid))
}

func (v gcOwnership) protectRun(run, merged map[string]any) bool {
	target := run["target_ref"].(string)
	verified, _ := run["merged_verified_sha"].(string)
	if merged == nil {
		return v.targets[target] || verified != ""
	}
	return merged["target_ref"] != target || gcRunMerged(merged, run["run_id"].(string)) && merged["verified_sha"] != verified
}

func gcKeepDelegation(lease worktree.DelegationLease, active map[string]bool) bool {
	return lease.State == worktree.DelegationActive || lease.State == worktree.DelegationEscalated && (lease.TakeoverOID == nil || *lease.TakeoverOID == "") && active[lease.ParentInstanceID]
}

func (v gcOwnership) selection(ids []string) map[string]bool {
	selected := map[string]bool{}
	parents := map[string]bool{}
	for _, id := range ids {
		selected[id] = true
		if v.merged[id] != nil {
			parents[id] = true
		}
	}
	for id, row := range v.merged {
		parent, _ := row["parent_instance_id"].(string)
		if parents[parent] {
			selected[id] = true
		}
	}
	return selected
}

func (v gcOwnership) unbound(trees []WorktreeEntry) map[string]bool {
	registered, parents := map[string]bool{}, map[string]bool{}
	for _, s := range v.snapshots {
		ref := string(s.TargetRef)
		registered[ref] = true
		if v.active[s.InstanceID] {
			parents[ref] = true
		}
	}
	deputies := map[string]bool{}
	for _, entry := range trees {
		parent, _, _ := strings.Cut(entry.Branch, vocab.DelegationBranchSep)
		if !registered[entry.Branch] && parents[parent] {
			deputies[entry.Branch] = true
		}
	}
	return deputies
}

func (v gcOwnership) history(state *State, runs []map[string]any) []string {
	paths := map[string]bool{}
	for _, receipt := range v.merged {
		paths[ChildPath(state, receipt["target_ref"].(string))] = true
	}
	for _, run := range runs {
		if p, ok := run["child_wt"].(string); ok {
			paths[filepath.Clean(p)] = true
		}
	}
	return slices.Sorted(maps.Keys(paths))
}
