package worktree_occ

import (
	"path/filepath"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
)

func TestOCCConstructorContract(t *testing.T) {
	data, err := ReadJSON("../../tests/fixtures/occconstructor.json")
	stateMust(t, err)
	row := rowMap(data["cases"].([]any)[0])
	_, repo := engineRepo(t)
	config := t.TempDir()
	var checked string
	e := NewWorktreeOccEngine(nil, EngineOptions{ConfigDir: config, Fence: func(path string) error { checked = path; return nil }})
	if e.ConfigDir != runtimeenv.ResolvePath(config) || e.Rounds == nil {
		t.Fatal("configuration not bound")
	}
	options, _ := batchExample(t)
	_, err = e.BatchInit(repo, options)
	stateMust(t, err)
	if checked != filepath.Join(repo, ".git") {
		t.Fatal(checked)
	}
	primary, err := e.PrimaryWorktree(repo)
	stateMust(t, err)
	b, err := e.ActiveBranch(repo, "task")
	stateMust(t, err)
	if (primary == repo) != row["primary_is_repo"] || b.Contract.Goal != row["goal"] || b.Coordinator != row["coordinator"] {
		t.Fatal(primary, b)
	}
	defaults := NewWorktreeOccEngine(nil, EngineOptions{})
	if defaults.ConfigDir != runtimeenv.ResolvePath(runtimeenv.ResolveConfigDir(nil)) {
		t.Fatal(defaults.ConfigDir)
	}
}
