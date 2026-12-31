package worktree_occ

import (
	"errors"
	"path/filepath"
	"reflect"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

type gcPlan struct {
	owners                                     map[string]gcRefOwner
	selected, known, settled, cleared, changed map[string]bool
	groups                                     map[string][]map[string]any
}

func (v gcOwnership) gcPlan(runs []map[string]any, ids []string) (gcPlan, error) {
	p := gcPlan{owners: map[string]gcRefOwner{}, selected: v.selection(ids), known: map[string]bool{}, settled: map[string]bool{}, cleared: map[string]bool{}, changed: map[string]bool{}, groups: map[string][]map[string]any{}}
	for path, record := range v.pending {
		ref := PendingMergeRef(ReceiptPath(path))
		id, _ := record["instance_id"].(string)
		oid, _ := record["main_after"].(string)
		p.owners[ref] = gcRefOwner{id, []string{oid}, false}
	}
	for _, lease := range v.delegations {
		var expected []string
		if lease.FrozenDraftSHA != nil {
			expected = []string{*lease.FrozenDraftSHA}
		}
		p.owners[DraftRef(lease)] = gcRefOwner{lease.ChildInstanceID, expected, !gcKeepDelegation(lease, v.active)}
	}
	for _, run := range runs {
		rid, _ := run["run_id"].(string)
		if _, err := vocab.ParseRunID(rid, "gc"); err != nil {
			return p, err
		}
		p.known[rid] = true
		id := run["instance_id"].(string)
		if len(p.selected) > 0 && !p.selected[id] {
			continue
		}
		stable, err := gcBatchStable(run, !v.active[id])
		if err != nil {
			return p, err
		}
		cleared := gcBatchRefs(run, v.merged[id], stable, p.owners)
		if cleared {
			p.settled[rid] = true
		}
		p.cleared[id] = cleared && (len(p.groups[id]) == 0 || p.cleared[id])
		p.groups[id] = append(p.groups[id], run)
	}
	return p, nil
}

// A lease can change outside a GC scan. Re-read identities and receipts
// before touching refs, the run archive, or any lock associated with a run.
func (p gcPlan) recheck(repo string, state *State, before gcOwnership) error {
	main, e1 := RefOID(repo, vocab.MainRef)
	receipts, e2 := state.Records(vocab.MergesSubdir)
	pending, e3 := gcPending(state)
	runs, e4 := Runs(state)
	if err := errors.Join(e1, e2, e3, e4); err != nil {
		return err
	}
	after := map[string]map[string]any{}
	current := map[string][]map[string]any{}
	for _, row := range receipts {
		after[row["instance_id"].(string)] = row
	}
	for _, row := range pending {
		p.changed[row["instance_id"].(string)] = true
	}
	for _, run := range runs {
		id := run["instance_id"].(string)
		current[id] = append(current[id], run)
	}
	for id, group := range p.groups {
		if p.changed[id] || main != before.main || !reflect.DeepEqual(current[id], group) || !reflect.DeepEqual(after[id], before.receipts[id]) {
			p.changed[id] = true
			delete(p.cleared, id)
			for _, run := range group {
				delete(p.settled, run["run_id"].(string))
			}
		}
	}
	for ref, owner := range p.owners {
		if p.changed[owner.instance] {
			owner.disposed = false
			p.owners[ref] = owner
		}
	}
	return nil
}

func (p gcPlan) sealed(v gcOwnership) map[string]bool {
	sealed := map[string]bool{}
	for id := range v.merged {
		if !v.active[id] && !p.changed[id] {
			sealed[id] = true
		}
	}
	return sealed
}

func (p gcPlan) archiveEligible(out gcReport, sealed map[string]bool) map[string]bool {
	eligible := map[string]bool{}
	for id, clear := range p.cleared {
		if clear && sealed[id] {
			eligible[id] = true
		}
	}
	for _, raw := range out["refs"].([]any) {
		ref := raw.(map[string]any)
		if ref["reclaimable"] != true {
			if owner, ok := p.owners[ref["ref"].(string)]; ok {
				delete(eligible, owner.instance)
			}
		}
	}
	return eligible
}

func (out gcReport) collectRecasts(state *State, runs []map[string]any, p gcPlan, v gcOwnership, apply bool) error {
	for _, run := range runs {
		id, rid := run["instance_id"].(string), run["run_id"].(string)
		if !p.settled[rid] || !gcRunMerged(v.merged[id], rid) {
			continue
		}
		paths, err := gcDirs(filepath.Join(state.WorkspaceRoot, rid), ".recast-*")
		if err != nil {
			return err
		}
		for _, path := range paths {
			if err := out.path("archives", path, true, apply, atomicio.RemoveTreeOwned); err != nil {
				return err
			}
		}
	}
	return nil
}
