package worktree_occ

import (
	"cmp"
	"errors"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/vocab"
)

// PendingLanding rejects competing publication journals regardless of their writer.
func PendingLanding(run map[string]any) (map[string]any, error) {
	row := run["pending_f3_landing"]
	if other := run["pending_landing"]; other != nil {
		if row != nil {
			id, _ := run["run_id"].(string)
			return nil, vocab.NewError("state", "BAD_STATE_RECORD", "Conflicting landing journals: "+id)
		}
		row = other
	}
	journal, ok := row.(map[string]any)
	if row != nil && !ok {
		return nil, vocab.NewError("state", "BAD_STATE_RECORD", "Invalid landing journal")
	}
	return journal, nil
}

func readRunWithMtime(path, id string, required bool) (*TimedRecord, error) {
	row, err := ReadJSONWithMtime(path)
	if err != nil {
		return nil, err
	}
	if row == nil {
		if required {
			return nil, vocab.NewError("state", "RUN_NOT_FOUND", id)
		}
		return nil, nil
	}
	if row.Data["run_id"] != id {
		return nil, vocab.NewError("state", "RUN_ID_CASE_CONFLICT", id)
	}
	if _, err := PendingLanding(row.Data); err != nil {
		return nil, err
	}
	return row, nil
}

func (s *State) SaveRun(run map[string]any) error {
	dir, err := s.Subdir(vocab.RunLocksSubdir, true)
	if err != nil {
		return err
	}
	id, err := vocab.ParseRunID(run["run_id"], "state")
	if err != nil {
		return err
	}
	return WriteJSON(filepath.Join(dir, string(id)+".json"), run)
}

func (s *State) RecordPath(name, key string) (string, error) {
	dir, err := s.Subdir(name, false)
	if err != nil {
		return "", err
	}
	path := filepath.Join(dir, key+".json")
	if _, err = os.Lstat(path); err == nil {
		return path, nil
	}
	if !errors.Is(err, fs.ErrNotExist) {
		return "", vocab.NewError("state", "BAD_STATE_RECORD", path)
	}
	cold, err := s.Archive(name, false)
	if err != nil {
		return "", err
	}
	return filepath.Join(cold, filepath.Base(path)), nil
}

func (s *State) runSnapshot(id string, required bool) (*TimedRecord, error) {
	path, err := s.RecordPath(vocab.RunLocksSubdir, id)
	if err != nil {
		return nil, err
	}
	return s.openRun(path, id, required)
}

func (s *State) openRun(path, id string, required bool) (*TimedRecord, error) {
	if filepath.Dir(path) == filepath.Join(s.Root, vocab.RunLocksSubdir) {
		row, err := readRunWithMtime(path, id, false)
		if err != nil || row != nil {
			return row, err
		}
		// GC may have moved the file after RecordPath. Only ENOENT reaches here.
		path, err = s.RecordPath(vocab.RunLocksSubdir, id)
		if err != nil {
			return nil, err
		}
	}
	return readRunWithMtime(path, id, required)
}

func (s *State) Run(id string, required bool) (map[string]any, error) {
	row, err := s.runSnapshot(id, required)
	if row == nil {
		return nil, err
	}
	return row.Data, nil
}

type recordFiles map[string]string

func (s *State) files(name string, archived bool) (recordFiles, error) {
	location := s.Subdir
	if archived {
		location = s.Archive
	}
	dir, err := location(name, false)
	if err != nil {
		return nil, err
	}
	paths, err := Scan(dir, "*.json", false)
	if err != nil {
		return nil, err
	}
	files := make(recordFiles, len(paths))
	for _, path := range paths {
		files[strings.TrimSuffix(filepath.Base(path), ".json")] = path
	}
	return files, nil
}

func (s *State) catalog(name string) (hot, cold recordFiles, err error) {
	hot, err = s.files(name, false)
	if err != nil {
		return nil, nil, err
	}
	cold, err = s.files(name, true)
	return hot, cold, err
}

func (s *State) EffectiveKeys(name string) ([]string, error) {
	hot, cold, err := s.catalog(name)
	if err != nil {
		return nil, err
	}
	maps.Copy(cold, hot)
	return slices.Sorted(maps.Keys(cold)), nil
}

func (s *State) IterRecordsWithMtime(name string) ([]TimedRecord, error) {
	files, err := s.files(name, false)
	if err != nil {
		return nil, err
	}
	var records []TimedRecord
	for _, id := range slices.Sorted(maps.Keys(files)) {
		row, err := ReadJSONWithMtime(files[id])
		if err != nil {
			return nil, err
		}
		if row != nil {
			records = append(records, *row)
		}
	}
	return records, nil
}

func (s *State) Records(name string) ([]map[string]any, error) {
	rows, err := s.IterRecordsWithMtime(name)
	if err != nil {
		return nil, err
	}
	data := make([]map[string]any, len(rows))
	for i, row := range rows {
		data[i] = row.Data
	}
	return data, nil
}

func (s *State) RunNameTaken(id string) (bool, error) {
	hot, err := s.Records(vocab.RunLocksSubdir)
	if err != nil {
		return false, err
	}
	for _, row := range hot {
		found, _ := row["run_id"].(string)
		if strings.EqualFold(id, found) {
			return true, nil
		}
	}
	dir, err := s.Archive(vocab.RunNamesSubdir, false)
	if err != nil {
		return false, err
	}
	reserved, err := ReadJSON(filepath.Join(dir, strings.ToLower(id)+".json"))
	if err != nil || reserved != nil {
		return reserved != nil, err
	}
	cold, err := s.files(vocab.RunLocksSubdir, true)
	for key := range cold {
		if strings.EqualFold(key, id) {
			return true, nil
		}
	}
	return false, err
}

func readRunFiles(files recordFiles, required bool) ([]map[string]any, error) {
	var data []map[string]any
	for _, id := range slices.Sorted(maps.Keys(files)) {
		row, err := readRunWithMtime(files[id], id, required)
		if err != nil {
			return nil, err
		}
		if row != nil {
			data = append(data, row.Data)
		}
	}
	return data, nil
}

func (s *State) HotRuns() ([]map[string]any, error) {
	files, err := s.files(vocab.RunLocksSubdir, false)
	if err != nil {
		return nil, err
	}
	return readRunFiles(files, false)
}

// IterArchivedRuns excludes stale copies superseded by a hot transition.
func (s *State) IterArchivedRuns() ([]map[string]any, error) {
	hot, cold, err := s.catalog(vocab.RunLocksSubdir)
	if err != nil {
		return nil, err
	}
	for id := range hot {
		delete(cold, id)
	}
	return readRunFiles(cold, true)
}

func (s *State) loadRuns(ids []string) ([]TimedRecord, error) {
	rows := make([]TimedRecord, 0, len(ids))
	for _, id := range ids {
		row, err := s.runSnapshot(id, true)
		if err != nil {
			return nil, err
		}
		rows = append(rows, *row)
	}
	return rows, nil
}

func (s *State) IterRunsWithMtime() ([]TimedRecord, error) {
	ids, err := s.EffectiveKeys(vocab.RunLocksSubdir)
	if err != nil {
		return nil, err
	}
	return s.loadRuns(ids)
}

type RunsByTarget map[string]map[string]map[string]any

func (r RunsByTarget) set(target, id string, row map[string]any) {
	if r[target] == nil {
		r[target] = make(map[string]map[string]any)
	}
	r[target][id] = row
}

// RunsByTarget reads each effective run once in the caller's lock window.
func (s *State) RunsByTarget() (RunsByTarget, RunsByTarget, error) {
	hot, cold, err := s.catalog(vocab.RunLocksSubdir)
	if err != nil {
		return nil, nil, err
	}
	allRuns, hotRuns := RunsByTarget{}, RunsByTarget{}
	for _, id := range slices.Sorted(maps.Keys(hot)) {
		row, err := readRunWithMtime(hot[id], id, false)
		if err != nil {
			return nil, nil, err
		}
		if row != nil {
			target, _ := row.Data["target_ref"].(string)
			hotRuns.set(target, id, row.Data)
			allRuns.set(target, id, row.Data)
			delete(cold, id)
		}
	}
	archived, err := readRunFiles(cold, true)
	if err != nil {
		return nil, nil, err
	}
	for _, row := range archived {
		target, _ := row["target_ref"].(string)
		allRuns.set(target, row["run_id"].(string), row)
	}
	return allRuns, hotRuns, nil
}

func (s *State) RefreshRunsByTarget(all, hot RunsByTarget, ids []string) error {
	dir, err := s.Subdir(vocab.RunLocksSubdir, false)
	if err != nil {
		return err
	}
	for _, id := range slices.Sorted(slices.Values(ids)) {
		row, err := readRunWithMtime(filepath.Join(dir, id+".json"), id, false)
		if err != nil {
			return err
		}
		if row != nil {
			target, _ := row.Data["target_ref"].(string)
			all.set(target, id, row.Data)
			hot.set(target, id, row.Data)
			continue
		}
		run, err := s.Run(id, false)
		if err != nil {
			return err
		}
		if run != nil {
			target, _ := run["target_ref"].(string)
			all.set(target, id, run)
			delete(hot[target], id)
		}
	}
	return nil
}

func newestArchived(cold recordFiles, limit int) ([]string, error) {
	ids := slices.Sorted(maps.Keys(cold))
	mtimes := make(map[string]int64, len(ids))
	for _, id := range ids {
		info, err := os.Lstat(cold[id])
		if err != nil {
			return nil, err
		}
		mtimes[id] = info.ModTime().UnixNano()
	}
	slices.SortFunc(ids, func(a, b string) int {
		if mtimes[a] == mtimes[b] {
			return strings.Compare(b, a)
		}
		return cmp.Compare(mtimes[b], mtimes[a])
	})
	return ids[:min(limit, len(ids))], nil
}

// RecentRuns includes all hot runs, then fills any spare places from the archive.
func (s *State) RecentRuns(limit int) (int, []TimedRecord, error) {
	hot, cold, err := s.catalog(vocab.RunLocksSubdir)
	if err != nil {
		return 0, nil, err
	}
	return s.selectRecent(hot, cold, limit)
}

func (s *State) selectRecent(hot, cold recordFiles, limit int) (int, []TimedRecord, error) {
	for id := range hot {
		delete(cold, id)
	}
	ids := slices.Sorted(maps.Keys(hot))
	if len(ids) < limit {
		rest, err := newestArchived(cold, limit-len(ids))
		if err != nil {
			return 0, nil, err
		}
		ids = append(ids, rest...)
	}
	rows, err := s.loadRuns(ids)
	return len(hot) + len(cold), rows, err
}
