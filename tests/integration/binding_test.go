package integration

import (
	"path/filepath"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestRuntimeBindsIsolatedPorts(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("CODEX_HOME", filepath.Join(root, "unused"))
	t.Setenv("CODEX_BIN", filepath.Join(root, "absent"))
	rt, err := container.BuildRuntime(container.RuntimeOptions{ConfigDir: filepath.Join(root, "config"), LogDir: filepath.Join(root, "logs"), SnapshotRoot: root})
	if err != nil {
		t.Fatal(err)
	}
	if err := rt.OCC.CheckBudget(snapshot.DefaultBranchContract(), nil, nil, vocab.IntegerOf(1)); err != nil {
		t.Fatal(err)
	}
	id := container.RecordRejectionAt(rt.Ledger, "INVALID_ARGUMENTS", root, false, 2)
	stats, err := rt.Ledger.SummarizeRecent("", 10)
	if err != nil || id == "" || stats.AnomalyCount != 1 {
		t.Fatal(id, err, stats)
	}
}
