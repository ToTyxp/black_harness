package worktree_occ

import (
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"time"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

// Repair only linked, canonical worker roots. Never follow a redirect at the
// checkout or at its reciprocal .git file.
func repairWorktrees(repo string, state *State) error {
	children, err := Directory(filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir), false)
	if err != nil {
		return err
	}
	delegated, err := Directory(filepath.Join(children, vocab.DelegationWorktreesDir), false)
	if err != nil {
		return err
	}
	for _, parent := range []string{children, delegated} {
		dirs, err := Scan(parent, "*", false)
		if err != nil {
			return err
		}
		for _, child := range dirs {
			info, err := os.Lstat(filepath.Join(child, ".git"))
			if err == nil && info.Mode().IsRegular() && runtimeenv.ResolveCanonicalPath(child) == child {
				if _, err := Git(repo, "worktree", "repair", "--", child); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func relocateWorker(previous, state *State, runID, sid string, item map[string]any) error {
	old := WorkerPath(previous, runID, sid)
	path, _ := item["wt_real"].(string)
	if item["slice_id"] != sid || path != old {
		return vocab.NewError("state", "WORKER_PATH_DENY", path)
	}
	current := WorkerPath(state, runID, sid)
	item["wt_real"] = current
	for _, k := range []string{"pending_rebase", "pending_recast"} {
		pending, _ := item[k].(map[string]any)
		if archive, _ := pending["archive"].(string); archive != "" && filepath.Dir(archive) == filepath.Dir(old) {
			pending["archive"] = filepath.Join(filepath.Dir(current), filepath.Base(archive))
		}
	}
	return nil
}

func relocateRuns(state *State, oldCommon string) error {
	root := filepath.Join(filepath.Dir(filepath.Dir(oldCommon)), filepath.Base(state.WorkspaceRoot))
	if root == state.WorkspaceRoot {
		return nil
	}
	previous := NewState(state.Common, root)
	rows, err := state.IterRunsWithMtime()
	if err != nil {
		return err
	}
	for _, row := range rows {
		if err := relocateRun(previous, state, row); err != nil {
			return err
		}
	}
	return nil
}

func relocateRun(previous, state *State, row TimedRecord) error {
	run := row.Data
	rid, err := vocab.ParseRunID(run["run_id"], "state")
	if err != nil {
		return err
	}
	id := string(rid)
	target, _ := run["target_ref"].(string)
	if run["child_wt"] != ChildPath(previous, target) {
		return nil
	}
	locks := state.Locks()
	release, err := locks.RunLock(id)
	if err != nil {
		return err
	}
	defer release()
	items, ok := run["slices"].(map[string]any)
	if !ok {
		return vocab.NewError("state", "BAD_STATE_RECORD", id)
	}
	for _, sid := range slices.Sorted(maps.Keys(items)) {
		if _, err := vocab.ParseSliceID(sid, "state"); err != nil {
			return err
		}
		unlock, err := locks.SliceLock(id, sid, true)
		if err != nil {
			return err
		}
		defer unlock()
	}
	current, err := state.Run(id, true)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(current, run) {
		return vocab.NewError("state", "RUN_CHANGED", id)
	}
	run["child_wt"] = ChildPath(state, target)
	for sid, raw := range items {
		item, _ := raw.(map[string]any)
		if err := relocateWorker(previous, state, id, sid, item); err != nil {
			return err
		}
	}
	return rewriteRun(state, id, row)
}

// Keep archived rows archived, preserving their position in the recent window.
func rewriteRun(state *State, id string, row TimedRecord) error {
	path, err := state.RecordPath(vocab.RunLocksSubdir, id)
	if err != nil {
		return err
	}
	if err := WriteJSON(path, row.Data); err != nil {
		return err
	}
	return os.Chtimes(path, time.Time{}, time.Unix(0, row.MtimeNS))
}
