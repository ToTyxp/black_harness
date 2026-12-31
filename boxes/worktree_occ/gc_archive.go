package worktree_occ

import (
	"cmp"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func gcMoveCold(s *State, kind, key string) error {
	root, e1 := s.Subdir(kind, false)
	target, e2 := s.Archive(kind, true)
	if err := errors.Join(e1, e2); err != nil {
		return err
	}
	name := key + ".json"
	if err := os.Rename(filepath.Join(root, name), filepath.Join(target, name)); err != nil {
		return err
	}
	return errors.Join(atomicio.SyncDirectory(target), atomicio.SyncDirectory(root))
}

func gcReserveRunName(s *State, id string) error {
	dir, err := s.Archive(vocab.RunNamesSubdir, true)
	if err != nil {
		return err
	}
	path := filepath.Join(dir, strings.ToLower(id)+".json")
	row, err := ReadJSON(path)
	if err != nil {
		return err
	}
	if row == nil {
		return WriteJSON(path, map[string]any{"run_id": id})
	}
	if row["run_id"] != id {
		return vocab.NewError("gc", "RUN_ID_CASE_CONFLICT", id)
	}
	return nil
}

func gcUnreported(item map[string]any) bool {
	lease, _ := item["lease"].(map[string]any)
	return lease["state"] == "ESCALATED" && item["reported"] != true
}

func gcArchiveRun(s *State, locks *Locks, run map[string]any) error {
	id := run["run_id"].(string)
	unlock, err := locks.RunLock(id)
	if err != nil {
		return err
	}
	defer unlock()
	items := run["slices"].(map[string]any)
	for _, sid := range slices.Sorted(maps.Keys(items)) {
		release, err := locks.SliceLock(id, sid, true)
		if err != nil {
			return err
		}
		defer release()
	}
	current, err := s.Run(id, true)
	if err != nil || !reflect.DeepEqual(current, run) {
		return err
	}
	open, err := OpenInRun(run)
	if err != nil || len(open) > 0 {
		return err
	}
	for _, item := range items {
		if gcUnreported(item.(map[string]any)) {
			return nil
		}
	}
	if request, ok := run["request"].(map[string]any); ok && len(request) > 0 {
		if err := s.IndexRequest(request); err != nil {
			return err
		}
	}
	if err := gcReserveRunName(s, id); err != nil {
		return err
	}
	return gcMoveCold(s, vocab.RunLocksSubdir, id)
}

func gcArchiveRuns(s *State, locks *Locks, eligible map[string]bool) error {
	rows, err := s.IterRecordsWithMtime(vocab.RunLocksSubdir)
	if err != nil {
		return err
	}
	slices.SortFunc(rows, func(a, b TimedRecord) int {
		return cmp.Or(cmp.Compare(b.MtimeNS, a.MtimeNS), cmp.Compare(b.Data["run_id"].(string), a.Data["run_id"].(string)))
	})
	for _, row := range rows[min(len(rows), worktree.StatusRunsLimit):] {
		if eligible[row.Data["instance_id"].(string)] {
			if err := gcArchiveRun(s, locks, row.Data); err != nil {
				return err
			}
		}
	}
	return nil
}
