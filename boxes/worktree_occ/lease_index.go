package worktree_occ

import (
	"errors"
	"io/fs"
	"maps"
	"path/filepath"
	"reflect"
	"slices"
	"syscall"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

// SaveRun publishes the authoritative snapshot first. A failure updating the
// disposable lease index is only a warning; it cannot revoke a ticket.
func SaveRun(state *State, run map[string]any) (string, error) {
	if err := state.SaveRun(run); err != nil {
		return "", err
	}
	return ProjectLeases(state, run), nil
}

func ProjectLeases(state *State, run map[string]any) string {
	return indexWarning(writeLeaseIndex(state, run))
}

func indexWarning(err error) string {
	var domain *vocab.BbxError
	switch {
	case err == nil:
		return ""
	case errors.As(err, &domain):
		return domain.Code
	case errors.Is(err, fs.ErrPermission):
		return "PermissionError"
	case errors.Is(err, fs.ErrNotExist):
		return "FileNotFoundError"
	case errors.Is(err, fs.ErrExist):
		return "FileExistsError"
	case errors.Is(err, syscall.EISDIR):
		return "IsADirectoryError"
	case errors.Is(err, syscall.ENOTDIR):
		return "NotADirectoryError"
	default:
		return "OSError"
	}
}

func writeLeaseIndex(state *State, run map[string]any) error {
	rows, err := OpenInRun(run)
	if err != nil {
		return err
	}
	active := make(map[string]worktree.ScopeLease)
	for _, lease := range rows {
		active[lease.SliceID] = lease
	}
	root, err := state.Subdir(vocab.LeasesSubdir, len(active) != 0)
	if err != nil {
		return err
	}
	id, err := vocab.ParseRunID(run["run_id"], "")
	if err != nil {
		return err
	}
	for _, sid := range slices.Sorted(maps.Keys(leaseObject(run["slices"]))) {
		sliceID, err := vocab.ParseSliceID(sid, "")
		if err != nil {
			return err
		}
		path := filepath.Join(root, string(id)+"+"+string(sliceID)+".json")
		row, found := active[sid]
		if err := projectOne(path, row, found); err != nil {
			return err
		}
	}
	return nil
}

func projectOne(path string, row worktree.ScopeLease, active bool) error {
	if !active {
		err := syscall.Unlink(path)
		if errors.Is(err, fs.ErrNotExist) {
			return nil
		}
		if err != nil {
			return err
		}
		return atomicio.SyncDirectory(filepath.Dir(path))
	}
	entry := map[string]any{"lease_id": row.LeaseID, "state": string(row.State), "branch": row.Branch, "run_id": row.RunID, "slice_id": row.SliceID, "generation": row.Generation}
	// A malformed or missing cache entry can always be rebuilt from the run.
	prev, _ := ReadJSON(path)
	if reflect.DeepEqual(prev, entry) {
		return nil
	}
	return WriteJSON(path, entry)
}

func groupAnchor(run, pending map[string]any) (map[string]any, error) {
	if pending["mode"] != "absorb_group" || pending["anchor_lease"] == nil {
		return nil, nil
	}
	anchor := leaseObject(pending["anchor_lease"])
	sid := leaseText(anchor["slice_id"])
	item := leaseObject(leaseObject(run["slices"])[sid])
	slot := leaseObject(item["lease"])
	if slot["state"] != "UNKNOWN" || !leaseFieldEqual(slot["lease_id"], anchor["lease_id"]) || anchor["state"] != "SUBMITTED" {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", sid)
	}
	return anchor, nil
}

func GroupRows(run, pending map[string]any) ([]map[string]any, error) {
	if len(pending) == 0 {
		pending = leaseObject(run["pending_f3_landing"])
	}
	anchor, err := groupAnchor(run, pending)
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]any, 0)
	if anchor != nil {
		rows = append(rows, anchor)
	}
	for _, raw := range leaseList(run["publication_leases"]) {
		rows = append(rows, leaseObject(raw))
	}
	return rows, nil
}

func OpenInRun(run map[string]any) ([]worktree.ScopeLease, error) {
	anchor, err := groupAnchor(run, leaseObject(run["pending_f3_landing"]))
	if err != nil {
		return nil, err
	}
	items := leaseObject(run["slices"])
	var active []map[string]any
	for _, sid := range slices.Sorted(maps.Keys(items)) {
		row := leaseObject(leaseObject(items[sid])["lease"])
		if anchor["slice_id"] == sid {
			row = anchor
		}
		if openLeaseRow(row) {
			active = append(active, row)
		}
	}
	for _, raw := range leaseList(run["publication_leases"]) {
		active = append(active, leaseObject(raw))
	}
	out := make([]worktree.ScopeLease, 0, len(active))
	for _, row := range active {
		lease, err := Projected(row)
		if err != nil {
			return nil, err
		}
		out = append(out, lease)
	}
	return out, nil
}

func Runs(state *State) ([]map[string]any, error) {
	records, err := state.IterRunsWithMtime()
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]any, len(records))
	for i, record := range records {
		rows[i] = record.Data
	}
	return rows, nil
}

func OpenFor(state *State, target string, runs []map[string]any) ([]worktree.ScopeLease, error) {
	if runs == nil {
		hot, err := state.HotRuns()
		if err != nil {
			return nil, err
		}
		runs = hot
	}
	result := make([]worktree.ScopeLease, 0)
	for _, run := range runs {
		if run["target_ref"] == target {
			rows, err := OpenInRun(run)
			if err != nil {
				return nil, err
			}
			result = append(result, rows...)
		}
	}
	return result, nil
}

func LocateLease(state *State, leaseID, target string) (string, string, error) {
	runs, err := state.HotRuns()
	if err != nil {
		return "", "", err
	}
	for _, run := range runs {
		if target != "" && run["target_ref"] != target {
			continue
		}
		id := leaseText(run["run_id"])
		for sid, raw := range leaseObject(run["slices"]) {
			row := leaseObject(leaseObject(raw)["lease"])
			if row["lease_id"] == leaseID {
				return id, sid, nil
			}
		}
		if leaseObject(run["pending_f3_landing"])["mode"] == "absorb_group" || leaseObject(run["pending_landing"])["mode"] == "absorb_group" {
			for _, item := range leaseList(run["publication_leases"]) {
				row := leaseObject(item)
				if row["lease_id"] == leaseID {
					return id, leaseText(row["slice_id"]), nil
				}
			}
		}
	}
	return "", "", vocab.NewError("lease", "LEASE_NOT_FOUND", leaseID)
}
