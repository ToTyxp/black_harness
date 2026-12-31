package codexrunner

import (
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestRunnerGC(t *testing.T) {
	r := local(t, options(t))
	c := sample(t, "runnergc")
	for _, apply := range []bool{false, true} {
		got, err := r.GC(apply)
		must(t, err)
		key := "preview"
		if apply {
			key = "applied"
		}
		if !reflect.DeepEqual(observed(t, got), c[key]) {
			t.Fatal(got)
		}
	}
	config := r.options.ConfigDir
	prefix := runtimeenv.SandboxPrefix("turn", config)
	mk := func(name string) string {
		path := filepath.Join(r.options.TurnTmpRoot, name)
		must(t, os.Mkdir(path, 0700))
		return path
	}
	cold := mk(prefix + "old")
	foreign := mk("turn-elsewhere")
	mk("turn-stops")
	mk("other")
	preview, err := r.GC(false)
	must(t, err)
	if !slices.Equal(preview["turn_tmp"].([]string), []string{cold}) || !slices.Equal(preview["retained"].([]string), []string{foreign}) {
		t.Fatal(preview)
	}
	must(t, os.WriteFile(filepath.Join(cold, "data"), nil, 0600))
	_, err = r.GC(true)
	must(t, err)
	if directDirectory(cold) || !directDirectory(foreign) {
		t.Fatal("incorrect reclamation")
	}
}

func TestOfflineFence(t *testing.T) {
	r := local(t, options(t))
	id := runner.AttemptIdentity{RequestID: "request", AttemptID: "attempt", LeaseID: "lease", Generation: 1}
	lock, err := r.tryLock(transport.LaunchLock, true)
	must(t, err)
	proof, err := r.FenceOfflineUnstarted(id)
	must(t, err)
	if proof.Confirmed {
		t.Fatal("fenced through busy lock")
	}
	must(t, lock.Close())
	proof, err = r.FenceOfflineUnstarted(id)
	must(t, err)
	if !proof.ProvesUnstarted(id) {
		t.Fatal(proof)
	}
	replay, _ := r.FenceOfflineUnstarted(id)
	if replay.Reason != "binding_unknown" {
		t.Fatal("replaced proof")
	}
	bad, _ := r.FenceOfflineUnstarted(runner.AttemptIdentity{})
	if bad.Reason != "pool_unavailable" {
		t.Fatal("invalid fence")
	}
}

func TestColdLogThreshold(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "logs_2.sqlite")
	must(t, os.WriteFile(p, nil, 0600))
	must(t, os.Truncate(p, runner.CodexHomeMaxLogDBBytes-1))
	if logs, err := coldLogs(dir, true); err != nil || len(logs) != 0 {
		t.Fatal(logs, err)
	}
	must(t, os.Symlink(p, p+"-wal"))
	if logs, err := coldLogs(dir, true); err != nil || len(logs) != 0 {
		t.Fatal(logs, err)
	}
	must(t, os.Remove(p+"-wal"))
	must(t, os.WriteFile(p+"-wal", []byte("x"), 0600))
	for _, apply := range []bool{false, true} {
		logs, err := coldLogs(dir, apply)
		must(t, err)
		if !slices.Equal(logs, []string{p, p + "-wal"}) {
			t.Fatal(logs)
		}
	}
	if err := removeLogs(dir, []string{p}); err == nil {
		t.Fatal("vanished log not reported")
	}
	must(t, os.Chmod(dir, 0000))
	defer os.Chmod(dir, 0700)
	if _, err := coldLogs(dir, false); err == nil {
		t.Fatal("read denied")
	}
}

func TestReplacedAndActiveDirectories(t *testing.T) {
	dir := t.TempDir()
	var live string
	r := withPeer(t, func(message) message {
		s := poolStatus()
		s["active_sandboxes"] = []any{message{"cwd": dir, "turn_tmp": live}}
		return s
	})
	r.options.TurnTmpRoot = dir
	live = filepath.Join(dir, runtimeenv.SandboxPrefix("turn", r.options.ConfigDir)+"active")
	must(t, os.Mkdir(live, 0700))
	got, err := r.GC(true)
	must(t, err)
	if !slices.Equal(got["retained"].([]string), []string{live}) {
		t.Fatal(got)
	}
	candidates, err := tempCandidates(dir)
	must(t, err)
	entries, err := os.ReadDir(dir)
	must(t, err)
	must(t, os.Rename(live, live+"-changed"))
	missing, err := inspectCandidates(dir, entries)
	must(t, err)
	if len(missing) != 0 {
		t.Fatal("vanished candidate")
	}
	other := local(t, options(t))
	other.options.ConfigDir = r.options.ConfigDir
	reclaimed, retained, err := other.sweep(candidates, true)
	must(t, err)
	if len(reclaimed)+len(retained) != 0 {
		t.Fatal("reported deleted directory")
	}
	must(t, os.Mkdir(live, 0700))
	_, retained, err = other.sweep(candidates, true)
	must(t, err)
	if !slices.Equal(retained, []string{live}) {
		t.Fatal("replaced inode removed")
	}
	must(t, os.Chmod(dir, 0000))
	defer os.Chmod(dir, 0700)
	if _, err := inspectCandidates(dir, entries); err == nil {
		t.Fatal("inaccessible candidate")
	}
	if _, _, err := other.sweep(candidates, true); err == nil {
		t.Fatal("inaccessible sweep")
	}
}

func TestGCErrors(t *testing.T) {
	r := local(t, options(t))
	root := r.options.TurnTmpRoot
	if paths, err := tempCandidates(root + "-missing"); err != nil || len(paths) != 0 {
		t.Fatal(paths, err)
	}
	defer os.Chmod(root, 0700)
	path := filepath.Join(root, runtimeenv.SandboxPrefix("turn", r.options.ConfigDir)+"test")
	must(t, os.Mkdir(path, 0700))
	for _, mode := range []os.FileMode{0000, 0500} {
		must(t, os.Chmod(root, mode))
		if _, err := r.GC(true); err == nil {
			t.Errorf("expected GC error in mode %o", mode)
		}
	}
	must(t, os.Chmod(root, 0700))
	starts := filepath.Join(r.options.ConfigDir, "turn-starts")
	must(t, os.Mkdir(starts, 0000))
	defer os.Chmod(starts, 0700)
	if _, err := r.GC(false); err == nil {
		t.Error("inaccessible start directory")
	}
}
