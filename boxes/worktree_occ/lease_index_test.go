package worktree_occ

import (
	"errors"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"syscall"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func leaseIndexCases(t *testing.T) []any {
	t.Helper()
	fixture, err := ReadJSON("../../tests/fixtures/occleaseindex.json")
	leaseOK(t, err)
	cases := fixture["cases"].([]any)
	if len(cases) != 6 {
		t.Fatal("missing index fixtures")
	}
	return cases
}

func TestOCCLeaseIndex(t *testing.T) {
	root := t.TempDir()
	s := NewState(root, root)
	index := filepath.Join(s.Root, "leases", "run+one.json")
	for _, example := range leaseIndexCases(t) {
		c := leaseObject(example)
		run := leaseObject(c["run"])
		warning, err := SaveRun(s, run)
		if err != nil || warning != leaseText(c["warning"]) {
			t.Fatalf("saving run: warning %q, %v", warning, err)
		}
		stored, err := ReadJSON(index)
		leaseOK(t, err)
		if !reflect.DeepEqual(stored, leaseObject(c["stored"])) {
			t.Fatalf("wrong projection: %v", stored)
		}
		live, err := OpenFor(s, "refs/heads/branch", nil)
		leaseOK(t, err)
		var states []string
		for _, lease := range live {
			states = append(states, string(lease.State))
		}
		if !slices.Equal(states, leaseScope(c["open"])) {
			t.Fatal("open mismatch", states, c["open"])
		}
		before, err := Runs(s)
		leaseOK(t, err)
		if len(before) != 1 || !reflect.DeepEqual(before[0], run) {
			t.Fatal("authoritative snapshot mutated")
		}
		if stored != nil {
			info, err := os.Stat(index)
			leaseOK(t, err)
			if warning := ProjectLeases(s, run); warning != "" {
				t.Fatal(warning)
			}
			after, err := os.Stat(index)
			leaseOK(t, err)
			if !os.SameFile(info, after) {
				t.Fatal("rewrote unchanged projection")
			}
			leaseOK(t, os.WriteFile(index, []byte("{"), 0600))
			if warning := ProjectLeases(s, run); warning != "" {
				t.Fatal(warning)
			}
			got, err := ReadJSON(index)
			if err != nil || !reflect.DeepEqual(got, stored) {
				t.Fatal("projection not repaired", err)
			}
		}
	}
}

func TestOCCGroupAnchor(t *testing.T) {
	root := t.TempDir()
	s := NewState(root, root)
	run := leaseObject(leaseObject(leaseIndexCases(t)[2])["run"])
	item := leaseObject(leaseObject(run["slices"])["one"])
	anchor := maps.Clone(leaseObject(item["lease"]))
	anchor["state"] = "SUBMITTED"
	other := maps.Clone(anchor)
	other["slice_id"] = "two"
	other["lease_id"] = "L2"
	run["publication_leases"] = []any{other}
	run["pending_f3_landing"] = map[string]any{"mode": "absorb_group", "anchor_lease": anchor}
	group, err := GroupRows(run, nil)
	if err != nil || len(group) != 2 || group[0]["lease_id"] != "L" || group[1]["lease_id"] != "L2" {
		t.Fatalf("group %v %v", group, err)
	}
	open, err := OpenInRun(run)
	if err != nil || len(open) != 2 || open[0].State != worktree.LeaseSubmitted || open[1].LeaseID != "L2" {
		t.Fatalf("open %v %v", open, err)
	}
	leaseOK(t, s.SaveRun(run))
	for id, sid := range map[string]string{"L": "one", "L2": "two"} {
		rid, slot, err := LocateLease(s, id, "")
		if err != nil || rid != "run" || slot != sid {
			t.Fatalf("locate %s = %s %s %v", id, rid, slot, err)
		}
	}
	for _, target := range []string{"other", "refs/heads/branch"} {
		_, _, err := LocateLease(s, "missing", target)
		leaseCode(t, err, "LEASE_NOT_FOUND")
	}
	other["generation"] = "bad"
	if out, err := OpenInRun(run); err == nil || out != nil {
		t.Fatal("malformed publication row accepted")
	}
	anchor["lease_id"] = "changed"
	_, err = GroupRows(run, nil)
	leaseCode(t, err, "LEASE_MISMATCH")
	_, err = OpenFor(s, "refs/heads/branch", []map[string]any{run})
	leaseCode(t, err, "LEASE_MISMATCH")
	if warning := ProjectLeases(s, run); warning != "LEASE_MISMATCH" {
		t.Fatal(warning)
	}
}

func TestOCCSnapshotAuthority(t *testing.T) {
	root := t.TempDir()
	s := NewState(root, root)
	run := leaseObject(leaseObject(leaseIndexCases(t)[1])["run"])
	leaseOK(t, os.Mkdir(s.Root, 0700))
	index := filepath.Join(s.Root, "leases")
	leaseOK(t, os.Symlink(root, index))
	warning, err := SaveRun(s, run)
	if err != nil || warning != "BAD_STATE_PATH" {
		t.Fatalf("unexpected projection failure %q %v", warning, err)
	}
	if stored, err := s.Run("run", true); err != nil || !reflect.DeepEqual(stored, run) {
		t.Fatal("run not committed", err)
	}
	leaseOK(t, os.Remove(index))
	leaseOK(t, os.MkdirAll(index+"/run+one.json", 0700))
	if warning := ProjectLeases(s, run); warning == "" {
		t.Fatal("write error ignored")
	}
	if err := projectOne(index+"/run+one.json", worktree.ScopeLease{}, false); err == nil {
		t.Fatal("removed a directory")
	}
	run["run_id"] = "../unsafe"
	if warning := ProjectLeases(s, run); warning == "" {
		t.Fatal("unsafe run")
	}
	run["run_id"] = "run"
	leaseObject(run["slices"])["/unsafe"] = map[string]any{}
	if warning := ProjectLeases(s, run); warning == "" {
		t.Fatal("unsafe slice")
	}
	s = NewState(filepath.Join(root, "missing"), root)
	if _, err := SaveRun(s, run); err == nil {
		t.Fatal("save failed silently")
	}
	s = NewState(t.TempDir(), root)
	leaseOK(t, os.Symlink(root, s.Root))
	if _, err := Runs(s); err == nil {
		t.Fatal("read linked root")
	}
	if _, _, err := LocateLease(s, "L", ""); err == nil {
		t.Fatal("searched linked root")
	}
	if _, err := OpenFor(s, "target", nil); err == nil {
		t.Fatal("read linked root")
	}
	for err, want := range map[error]string{fs.ErrPermission: "PermissionError", fs.ErrNotExist: "FileNotFoundError", fs.ErrExist: "FileExistsError", syscall.EISDIR: "IsADirectoryError", syscall.ENOTDIR: "NotADirectoryError", errors.New("unknown"): "OSError"} {
		if got := indexWarning(err); got != want {
			t.Errorf("%v -> %s", err, got)
		}
	}
}
