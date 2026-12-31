package worktree_occ

import (
	"cmp"
	"maps"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func mergedAt(path string, receipt map[string]any) (any, error) {
	if suppliedString(receipt["merged_at"]) {
		return receipt["merged_at"], nil
	}
	history, err := ReadJSON(strings.TrimSuffix(path, filepath.Ext(path)) + ".history")
	if err != nil {
		return nil, err
	}
	for _, key := range []string{"target_ref", "instance_id", "verified_sha"} {
		if !suppliedString(receipt[key]) || !suppliedString(history[key]) {
			return nil, nil
		}
	}
	if mergeOwner(history) != mergeOwner(receipt) {
		return nil, nil
	}
	return history["merged_at"], nil
}

type rankedMerge struct {
	date  string
	mtime int64
	sha   string
	row   map[string]any
}

func rankMerges(a, b rankedMerge) int {
	return cmp.Or(cmp.Compare(b.date, a.date), cmp.Compare(b.mtime, a.mtime), cmp.Compare(b.sha, a.sha))
}

func recentMerges(state *State) (int, []any, error) {
	files, err := state.files(vocab.MergesSubdir, false)
	if err != nil {
		return 0, nil, err
	}
	return summarizeMerges(files)
}

func summarizeMerges(files recordFiles) (int, []any, error) {
	ranked := make([]rankedMerge, 0, len(files))
	for _, path := range slices.Sorted(maps.Values(files)) {
		entry, err := ReadJSONWithMtime(path)
		if err != nil {
			return 0, nil, err
		}
		if entry == nil {
			continue
		}
		row := entry.Data
		if _, child := row["merged_child"]; child {
			if _, err = ReceiptChild(row); err != nil {
				return 0, nil, err
			}
		}
		at, err := mergedAt(path, row)
		if err != nil {
			return 0, nil, err
		}
		date, _ := at.(string)
		sha, _ := row["verified_sha"].(string)
		dest, ok := row["dest_ref"]
		if !ok {
			dest = vocab.MainRef
		}
		runs, _ := specStrings(row["run_ids"])
		summary := map[string]any{
			"verified_sha": row["verified_sha"], "target_ref": row["target_ref"],
			"dest_ref": dest, "main_after": row["main_after"], "merged_at": at,
			"runs": specArray(runs[:min(len(runs), worktree.StatusSlicePreviewLimit)]),
		}
		ranked = append(ranked, rankedMerge{date, entry.MtimeNS, sha, summary})
	}
	slices.SortFunc(ranked, rankMerges)
	merges := make([]any, min(len(ranked), worktree.StatusRunsLimit))
	for i := range merges {
		merges[i] = ranked[i].row
	}
	return len(ranked), merges, nil
}

type activeBranch struct {
	snapshot worktree.BranchInstanceSnapshot
	head     string
}

func activeBranches(repo string, state *State, branch *string) ([]activeBranch, error) {
	var snapshots []worktree.BranchInstanceSnapshot
	if branch == nil {
		all, err := BranchSnapshots(state)
		if err != nil {
			return nil, err
		}
		snapshots = all
	} else {
		ref, err := ChildRef(*branch)
		if err != nil {
			return nil, err
		}
		one, err := LoadBranchSnapshot(state, ref)
		if err != nil {
			return nil, err
		}
		if one != nil {
			snapshots = append(snapshots, *one)
		}
	}
	var active []activeBranch
	for _, snapshot := range snapshots {
		if snapshot.MergedVerifiedSHA != nil && *snapshot.MergedVerifiedSHA != "" {
			continue
		}
		oid, err := RefOID(repo, string(snapshot.TargetRef))
		if err != nil {
			return nil, err
		}
		if oid != "" {
			active = append(active, activeBranch{snapshot, oid})
		}
	}
	return active, nil
}

type statusKey struct{ target, instance string }
type statusLeases map[statusKey][]any

func (leases statusLeases) collect(run map[string]any) error {
	target, _ := run["target_ref"].(string)
	id, _ := run["instance_id"].(string)
	key := statusKey{target, id}
	if _, ok := leases[key]; !ok {
		return nil
	}
	rows, err := OpenInRun(run)
	if err != nil {
		return err
	}
	return leases.appendRows(key, rows)
}

func (leases statusLeases) appendRows(key statusKey, rows []worktree.ScopeLease) error {
	for _, row := range rows {
		wire, err := RecordMap(row)
		if err != nil {
			return err
		}
		leases[key] = append(leases[key], wire)
	}
	return nil
}

func (leases statusLeases) includeDelegations(active []activeBranch, state *State) ([]worktree.DelegationLease, error) {
	if len(active) == 0 {
		return nil, nil
	}
	parents := make(map[string]bool)
	for _, branch := range active {
		b := branch.snapshot
		parents[b.InstanceID] = true
		leases[statusKey{string(b.TargetRef), b.InstanceID}] = []any{}
	}
	all, err := EffectiveDelegations(state)
	if err != nil {
		return nil, err
	}
	var deputies []worktree.DelegationLease
	for _, lease := range all {
		if parents[lease.ParentInstanceID] {
			target, err := ChildRef(lease.ChildBranch)
			if err != nil {
				return nil, err
			}
			leases[statusKey{target, lease.ChildInstanceID}] = []any{}
			deputies = append(deputies, lease)
		}
	}
	return deputies, nil
}

func (leases statusLeases) delegationSummaries(deputies []worktree.DelegationLease) map[string][]any {
	byParent := make(map[string][]any)
	for _, lease := range deputies {
		target, _ := ChildRef(lease.ChildBranch)
		children := leases[statusKey{target, lease.ChildInstanceID}]
		unknown := 0
		for _, child := range children {
			if rowMap(child)["state"] == "UNKNOWN" {
				unknown++
			}
		}
		byParent[lease.ParentInstanceID] = append(byParent[lease.ParentInstanceID], map[string]any{
			"delegation_id": lease.DelegationID, "generation": lease.Generation,
			"parent_branch": lease.ParentBranch, "child_branch": lease.ChildBranch,
			"state": string(lease.State), "write_scope": specArray(lease.WriteScope),
			"frozen_draft_sha": specOptional(lease.FrozenDraftSHA), "merged_oid": specOptional(lease.MergedOID),
			"takeover_oid": specOptional(lease.TakeoverOID), "open_child_leases": len(children), "unknown_child_leases": unknown,
		})
	}
	return byParent
}

func statusSHA(value string) any {
	if value == "" {
		return nil
	}
	return value
}

func (active activeBranch) summary(repo string, state *State, main string, leases, delegations []any) (map[string]any, error) {
	b := active.snapshot
	contract := b.Contract
	base := main
	if contract.BaseRef != vocab.MainRef {
		oid, err := RefOID(repo, contract.BaseRef)
		if err != nil {
			return nil, err
		}
		base = oid
	}
	result := map[string]any{
		"branch": vocab.ShortBranchName(b.TargetRef), "target_ref": string(b.TargetRef),
		"instance_id": b.InstanceID, "contract_version": b.ContractVersion, "coordinator": b.Coordinator,
		"open_leases": leases, "delegations": append([]any{}, delegations...),
		"head_sha": active.head, "main_base_sha": statusSHA(main), "configured": contract.Configured(),
		"base_ref": contract.BaseRef, "base_sha": statusSHA(base), "latest_review": nil,
	}
	wire, err := RecordMap(b)
	if err != nil {
		return nil, err
	}
	limits := rowMap(wire["contract"])
	for _, key := range []string{"frozen_model", "max_effort", "max_attempts", "max_parallel", "deadline_ts", "plan", "goal", "gate", "protect"} {
		result[key] = limits[key]
	}
	if contract.DelegationID != nil && *contract.DelegationID != "" {
		lease, err := ForChild(state, b)
		if err != nil {
			return nil, err
		}
		result["delegation_id"], result["delegation_state"] = lease.DelegationID, string(lease.State)
	}
	if reviews, _ := wire["reviews"].([]any); len(reviews) > 0 {
		result["latest_review"] = reviews[len(reviews)-1]
	}
	result["review_status"], err = ReviewStatus(repo, b, active.head, base)
	return result, err
}

func (leases statusLeases) populate(repo string, state *State, result map[string]any, history bool) error {
	if history {
		total, runs, err := recentRunSummaries(repo, state, leases.collect)
		if err != nil {
			return err
		}
		n, merges, err := recentMerges(state)
		if err != nil {
			return err
		}
		result["runs"], result["total_runs"], result["merges"], result["total_merges"] = runs, total, merges, n
		return nil
	}
	runs, err := state.HotRuns()
	if err != nil {
		return err
	}
	for _, run := range runs {
		if err = leases.collect(run); err != nil {
			return err
		}
	}
	return nil
}

func RepositoryStatus(repo string, state *State, branch *string, history bool) (map[string]any, error) {
	active, err := activeBranches(repo, state, branch)
	if err != nil {
		return nil, err
	}
	result := map[string]any{"branches": []any{}}
	if len(active) == 0 && !history {
		return result, nil
	}
	leases := statusLeases{}
	deputies, err := leases.includeDelegations(active, state)
	if err != nil {
		return nil, err
	}
	if err = leases.populate(repo, state, result, history); err != nil {
		return nil, err
	}
	if len(active) == 0 {
		return result, nil
	}
	return branchSummaries(repo, state, result, active, leases, leases.delegationSummaries(deputies))
}

func branchSummaries(repo string, state *State, result map[string]any, active []activeBranch, leases statusLeases, delegations map[string][]any) (map[string]any, error) {
	main, err := RefOID(repo, vocab.MainRef)
	if err != nil {
		return nil, err
	}
	branches := make([]any, len(active))
	for i, a := range active {
		b := a.snapshot
		branches[i], err = a.summary(repo, state, main, leases[statusKey{string(b.TargetRef), b.InstanceID}], delegations[b.InstanceID])
		if err != nil {
			return nil, err
		}
	}
	result["branches"] = branches
	return result, nil
}
