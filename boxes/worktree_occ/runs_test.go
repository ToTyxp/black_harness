package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"bbx-go/vocab"
)

func runData(id string, n int) map[string]any {
	return map[string]any{"run_id": id, "target_ref": "branch", "sequence": n}
}

func TestOCCRunsContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occruns.json")
	stateMust(t, err)
	s := NewState(t.TempDir(), "workspace")
	dir, err := s.Archive(vocab.RunLocksSubdir, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(filepath.Join(dir, "old.json"), runData("old", 1)))
	stateMust(t, WriteJSON(filepath.Join(dir, "new.json"), runData("new", 2)))
	stateMust(t, s.SaveRun(runData("new", 3)))
	for _, raw := range fixture["cases"].([]any) {
		row := raw.(map[string]any)
		id := row["id"].(string)
		data, err := s.Run(id, false)
		stateMust(t, err)
		want, _ := row["stored"].(map[string]any)
		if !reflect.DeepEqual(data, want) {
			t.Fatalf("run %s got %#v, want %#v", id, data, want)
		}
		taken, err := s.RunNameTaken(strings.ToUpper(id))
		stateMust(t, err)
		if taken != row["taken"] {
			t.Fatalf("run %s taken=%v", id, taken)
		}
	}
	check := func(key string, value any) {
		t.Helper()
		got, err := json.Marshal(value)
		stateMust(t, err)
		want, err := json.Marshal(fixture[key])
		stateMust(t, err)
		if string(got) != string(want) {
			t.Fatalf("%s=%s want %s", key, got, want)
		}
	}
	keys, err := s.EffectiveKeys(vocab.RunLocksSubdir)
	stateMust(t, err)
	check("keys", keys)
	archived, err := s.IterArchivedRuns()
	stateMust(t, err)
	check("archived", archived)
	all, hot, err := s.RunsByTarget()
	stateMust(t, err)
	check("all_runs", all)
	check("hot_runs", hot)
	rows, err := s.HotRuns()
	stateMust(t, err)
	if len(rows) != 1 || !reflect.DeepEqual(rows[0], hot["branch"]["new"]) {
		t.Fatal(rows)
	}
	timed, err := s.IterRunsWithMtime()
	stateMust(t, err)
	if len(timed) != 2 || !reflect.DeepEqual(timed[0].Data, rows[0]) || !reflect.DeepEqual(timed[1].Data, archived[0]) {
		t.Fatal(timed)
	}
	previous, err := s.RecordPath(vocab.RunLocksSubdir, "new")
	stateMust(t, err)
	stateMust(t, os.Rename(previous, filepath.Join(dir, "new.json")))
	relocated, err := s.openRun(previous, "new", true)
	stateMust(t, err)
	if !reflect.DeepEqual(relocated.Data, rows[0]) {
		t.Fatal(relocated)
	}
	stateMust(t, s.SaveRun(runData("old", 4)))
	stateMust(t, s.RefreshRunsByTarget(all, hot, []string{"new", "old", "unknown"}))
	if len(hot["branch"]) != 1 || !reflect.DeepEqual(hot["branch"]["old"], runData("old", 4)) || !reflect.DeepEqual(all["branch"]["old"], hot["branch"]["old"]) {
		t.Fatalf("refresh all=%v hot=%v", all, hot)
	}
}

func TestOCCRunNamesAndSelection(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	names, err := s.Archive(vocab.RunNamesSubdir, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(filepath.Join(names, "held.json"), map[string]any{}))
	taken, err := s.RunNameTaken("Held")
	stateMust(t, err)
	if !taken {
		t.Fatal("forgot reserved name")
	}
	dir, err := s.Archive(vocab.RunLocksSubdir, true)
	stateMust(t, err)
	for _, id := range []string{"a", "b", "c", "hot"} {
		path := filepath.Join(dir, id+".json")
		stateMust(t, WriteJSON(path, runData(id, 1)))
		when := time.Unix(1, 0)
		if id == "a" {
			when = time.Unix(2, 0)
		}
		stateMust(t, os.Chtimes(path, when, when))
	}
	stateMust(t, s.SaveRun(runData("hot", 2)))
	for limit, want := range map[int][]string{0: {"hot"}, 3: {"hot", "a", "c"}, 99: {"hot", "a", "c", "b"}} {
		total, rows, err := s.RecentRuns(limit)
		stateMust(t, err)
		var got []string
		for _, row := range rows {
			got = append(got, row.Data["run_id"].(string))
		}
		if total != 4 || !slices.Equal(got, want) {
			t.Fatalf("limit %d total %d ids %v", limit, total, got)
		}
	}
	_, _, err = s.selectRecent(nil, recordFiles{"moved": filepath.Join(dir, "gone")}, 1)
	if !os.IsNotExist(err) {
		t.Fatalf("failed stat was hidden: %v", err)
	}
}

func TestOCCLandingJournal(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	for _, key := range []string{"pending_landing", "pending_f3_landing"} {
		run := runData("valid", 1)
		run[key] = map[string]any{"oid": "base"}
		got, err := PendingLanding(run)
		stateMust(t, err)
		if got["oid"] != "base" {
			t.Fatal(got)
		}
	}
	for _, run := range []map[string]any{
		{"run_id": "x", "pending_landing": map[string]any{}, "pending_f3_landing": map[string]any{}},
		{"run_id": "x", "pending_landing": "invalid"},
	} {
		stateMust(t, s.SaveRun(run))
		_, err := s.Run("x", true)
		stateRequireCode(t, err, "BAD_STATE_RECORD")
	}
	stateMust(t, WriteJSON(filepath.Join(s.Root, vocab.RunLocksSubdir, "case.json"), runData("CASE", 1)))
	_, err := s.Run("case", true)
	stateRequireCode(t, err, "RUN_ID_CASE_CONFLICT")
	_, err = s.Run("missing", true)
	stateRequireCode(t, err, "RUN_NOT_FOUND")
	if err = s.SaveRun(runData("../bad", 1)); err == nil {
		t.Fatal("invalid ID accepted")
	}
}

func TestOCCInvalidRunRoots(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	stateMust(t, os.WriteFile(s.Root, nil, 0600))
	code := func(err error) {
		t.Helper()
		stateRequireCode(t, err, "BAD_STATE_PATH")
	}
	code(s.SaveRun(runData("x", 1)))
	_, err := s.Run("x", true)
	code(err)
	_, err = s.openRun(filepath.Join(s.Root, vocab.RunLocksSubdir, "x.json"), "x", true)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	_, err = s.RunNameTaken("x")
	code(err)
	_, err = s.HotRuns()
	code(err)
	_, err = s.IterRunsWithMtime()
	code(err)
	_, err = s.IterArchivedRuns()
	code(err)
	_, _, err = s.RunsByTarget()
	code(err)
	_, _, err = s.RecentRuns(3)
	code(err)
	code(s.RefreshRunsByTarget(nil, nil, nil))
	stateMust(t, os.Remove(s.Root))
	stateMust(t, os.Mkdir(s.Root, 0700))
	stateMust(t, os.WriteFile(filepath.Join(s.Root, vocab.ArchiveSubdir), nil, 0600))
	_, err = s.RunNameTaken("x")
	code(err)
	_, err = s.Run("x", true)
	code(err)
	_, err = s.openRun(filepath.Join(s.Root, vocab.RunLocksSubdir, "x.json"), "x", true)
	code(err)
}

func TestOCCBrokenRunRecords(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	dir, err := s.Subdir(vocab.RunLocksSubdir, true)
	stateMust(t, err)
	_, err = s.RecordPath(vocab.RunLocksSubdir, strings.Repeat("a", 4096))
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	path := filepath.Join(dir, "x.json")
	stateMust(t, os.WriteFile(path, []byte("{"), 0600))
	check := func(err error) {
		t.Helper()
		stateRequireCode(t, err, "BAD_STATE_RECORD")
	}
	_, err = s.Records(vocab.RunLocksSubdir)
	check(err)
	_, _, err = s.RunsByTarget()
	check(err)
	check(s.RefreshRunsByTarget(nil, nil, []string{"x"}))
	_, err = s.IterRunsWithMtime()
	check(err)
	cold, err := s.Archive(vocab.RunLocksSubdir, true)
	stateMust(t, err)
	stateMust(t, os.Rename(path, filepath.Join(cold, "x.json")))
	_, _, err = s.RunsByTarget()
	check(err)
	check(s.RefreshRunsByTarget(nil, nil, []string{"x"}))
	stateMust(t, os.Chmod(dir, 0))
	t.Cleanup(func() { stateMust(t, os.Chmod(dir, 0700)) })
	_, err = s.files(vocab.RunLocksSubdir, false)
	var domain *vocab.BbxError
	if !errors.As(err, &domain) || domain.Code != "BAD_STATE_RECORD" {
		t.Fatalf("bad scan returned %v", err)
	}
}
