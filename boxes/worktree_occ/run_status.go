package worktree_occ

import (
	"cmp"
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/textbudget"
	"bbx-go/vocab"
)

func projectRun(state *State, run map[string]any) (map[string]any, error) {
	contract := snapshot.DefaultBranchContract()
	if err := DecodeRecord(rowMap(run["branch_contract"]), &contract); err != nil {
		return nil, err
	}
	target, _ := run["target_ref"].(string)
	identity, _ := run["instance_id"].(string)
	lease, err := InstanceLease(state, target, identity, contract)
	if err != nil {
		return nil, err
	}
	result := maps.Clone(run)
	result["branch_contract"], err = RecordMap(RestoreContract(contract, lease))
	return result, err
}

func RunStatus(state *State, runID string, sliceID *string, history bool) (map[string]any, error) {
	id, err := vocab.ParseRunID(runID, "status")
	if err != nil {
		return nil, err
	}
	run, err := state.Run(string(id), true)
	if err != nil {
		return nil, err
	}
	if sliceID != nil {
		sid, err := vocab.ParseSliceID(*sliceID, "status")
		if err != nil {
			return nil, err
		}
		item, err := ItemFor(run, string(sid))
		if err != nil {
			return nil, err
		}
		run["slices"] = map[string]any{string(sid): item}
	}
	if !history {
		for _, raw := range rowMap(run["slices"]) {
			item := rowMap(raw)
			rounds := sliceRounds(item)
			if len(rounds) > 1 {
				item["rounds"] = rounds[len(rounds)-1:]
			}
		}
	}
	if _, delegated := run["delegation_generation"]; delegated {
		run, err = projectRun(state, run)
		if err != nil {
			return nil, err
		}
	}
	return map[string]any{"run": run}, nil
}

type liveBranch struct {
	id         string
	generation int
}

func liveInstance(repo string, state *State, target string) (*liveBranch, error) {
	record, err := instanceRecord(state, target, true)
	if record == nil {
		return nil, err
	}
	oid, err := RefOID(repo, target)
	if err != nil || oid == "" {
		return nil, err
	}
	current := &liveBranch{id: record.Record["instance_id"].(string)}
	if record.Lease != nil {
		if record.Lease.State != worktree.DelegationActive {
			return nil, nil
		}
		current.generation = record.Lease.Generation
	}
	return current, nil
}

func isLiveRun(run map[string]any, current *liveBranch) bool {
	if current == nil || suppliedString(run["merged_verified_sha"]) || run["instance_id"] != current.id {
		return false
	}
	generation, delegated := run["delegation_generation"]
	if current.generation != 0 {
		return generation == current.generation
	}
	return !delegated
}

func runState(run map[string]any, live bool) string {
	switch {
	case suppliedString(run["merged_verified_sha"]):
		return "merged"
	case !live:
		return "stale"
	case len(rowMap(run["landed"])) > 0:
		return "landed"
	case len(rowMap(run["partial_landed"])) > 0:
		return "partial"
	default:
		return "active"
	}
}

func runSummary(run map[string]any, live bool) map[string]any {
	target, _ := run["target_ref"].(string)
	goal, _ := run["goal"].(string)
	planned, _ := specStrings(run["planned_slices"])
	landing := publishedLanding(run)
	heads := rowMap(landing["slice_heads"])
	items := rowMap(run["slices"])
	ready, staged := 0, 0
	for _, id := range planned {
		if _, ok := heads[id]; ok || suppliedString(rowMap(items[id])["staged_oid"]) {
			ready++
		}
	}
	for _, item := range items {
		if suppliedString(rowMap(item)["staged_oid"]) {
			staged++
		}
	}
	return map[string]any{
		"run_id": run["run_id"], "target_ref": target, "branch": vocab.ShortBranchName(target),
		"child_wt": run["child_wt"], "base_sha": run["base_sha"],
		"goal":  textbudget.ClipUTF8(goal, worktree.StatusGoalPreviewChars),
		"state": runState(run, live), "planned_slices": specArray(planned[:min(len(planned), worktree.StatusSlicePreviewLimit)]),
		"total_slices": len(planned), "ready_slices": ready, "staged_slices": staged,
		"landed_oid": landing["landed_oid"], "merged_verified_sha": run["merged_verified_sha"],
	}
}

type rankedRun struct {
	live  bool
	mtime int64
	id    string
	row   map[string]any
}

func rankRuns(a, b rankedRun) int {
	if a.live != b.live {
		if a.live {
			return -1
		}
		return 1
	}
	return cmp.Or(cmp.Compare(b.mtime, a.mtime), cmp.Compare(b.id, a.id))
}

func recentRunSummaries(repo string, state *State, collect func(map[string]any) error) (int, []any, error) {
	total, recent, err := state.RecentRuns(worktree.StatusRunsLimit)
	if err != nil {
		return 0, nil, err
	}
	instances := map[string]*liveBranch{}
	ranked := make([]rankedRun, 0, len(recent))
	for _, record := range recent {
		run := record.Data
		if err = collect(run); err != nil {
			return 0, nil, err
		}
		target, _ := run["target_ref"].(string)
		if _, known := instances[target]; !known && !suppliedString(run["merged_verified_sha"]) {
			instances[target], err = liveInstance(repo, state, target)
			if err != nil {
				return 0, nil, err
			}
		}
		live := isLiveRun(run, instances[target])
		ranked = append(ranked, rankedRun{live, record.MtimeNS, run["run_id"].(string), runSummary(run, live)})
	}
	slices.SortFunc(ranked, rankRuns)
	rows := make([]any, min(len(ranked), worktree.StatusRunsLimit))
	for i := range rows {
		rows[i] = ranked[i].row
	}
	return total, rows, nil
}
