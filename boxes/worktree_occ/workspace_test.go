package worktree_occ

import (
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func newWorkspace(t *testing.T) (string, *State) {
	t.Helper()
	repo := gitTestRepo(t)
	gitTestCommit(t, repo, "file", "base")
	primary, state, err := Repository(repo, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return primary, state
}

func TestOCCWorkspaceContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Fields              []string
			Identifier, Matches bool
			Version             int
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/occ_workspace.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing identity oracle")
	}
	for _, c := range f.Cases {
		repo, state := newWorkspace(t)
		state.WorkspaceRoot = "unbound"
		locks := state.Locks()
		release, err := locks.PolicyLock()
		if err != nil {
			t.Fatal(err)
		}
		defer release()
		if state.WorkspaceRoot != workspaceRoot(repo, pathWorkspaceID(state.Common)) {
			t.Fatal("unbound root was not repaired")
		}
		key, err := WorkspaceID(state.Common)
		if err != nil || (key == pathWorkspaceID(state.Common)) != c.Identifier {
			t.Fatalf("wrong identity %s, %v", key, err)
		}
		path, record, expected, err := CheckWorkspaceBinding(state, key)
		if err != nil || !slices.Equal(slices.Sorted(maps.Keys(record)), c.Fields) || record["version"] != c.Version || maps.Equal(record, expected) != c.Matches {
			t.Fatalf("binding=%v %v", record, err)
		}
		if err := bindWorkspace(state, key, path, expected); err != nil {
			t.Fatal(err)
		}
		if err := publishWorkspaceID(state, key); err != nil {
			t.Fatal(err)
		}
		if err := publishWorkspaceID(state, "another"); err == nil {
			t.Fatal("replaced existing identity")
		}
		nested, err := locks.PolicyLock()
		if err != nil {
			t.Fatal(err)
		}
		nested()
	}
}

func TestWorkspaceOwnerFailures(t *testing.T) {
	repo, state := newWorkspace(t)
	if err := EnsureWorkspaceIdentity(repo, state); err == nil {
		t.Fatal("missing lock root")
	}
	gitTestWrite(t, state.Root, vocab.WorkspaceIDFile, "bad")
	if _, err := state.Locks().PolicyLock(); err == nil {
		t.Fatal("invalid identity")
	}
	key := pathWorkspaceID(state.Common)
	gitTestWrite(t, state.Root, vocab.WorkspaceIDFile, key)
	gitTestWrite(t, state.WorkspaceRoot, vocab.WorkspaceBindingFile, "invalid")
	if err := EnsureWorkspaceIdentity(repo, state); err == nil {
		t.Fatal("bad binding")
	}
	other, st := newWorkspace(t)
	if err := os.WriteFile(st.WorkspaceRoot, []byte("occupied"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := EnsureWorkspaceIdentity(other, st); err == nil {
		t.Fatal("workspace root is a file")
	}
}

func TestWorkspaceMove(t *testing.T) {
	parent := runtimeenv.ResolveCanonicalPath(t.TempDir())
	original := filepath.Join(parent, "original")
	repo := filepath.Join(original, "project")
	if err := os.MkdirAll(repo, 0700); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "init", "-q", "-b", "main")
	gitTestLine(t, repo, "config", "user.name", "test")
	gitTestLine(t, repo, "config", "user.email", "test@example.invalid")
	gitTestCommit(t, repo, "file", "base")
	_, state, err := Repository(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	release, err := state.Locks().PolicyLock()
	if err != nil {
		t.Fatal(err)
	}
	target := "refs/heads/feat/x"
	_, _, _, err = PrepareChildWorktree(repo, state, target, vocab.MainRef, false)
	release()
	if err != nil {
		t.Fatal(err)
	}
	worker := WorkerPath(state, "r", "s")
	item := map[string]any{"slice_id": "s", "wt_real": worker, "pending_rebase": map[string]any{"archive": filepath.Join(filepath.Dir(worker), "archive")}}
	row := map[string]any{"run_id": "r", "target_ref": target, "child_wt": ChildPath(state, target), "slices": map[string]any{"s": item}}
	if err := state.SaveRun(row); err != nil {
		t.Fatal(err)
	}
	before, err := state.IterRunsWithMtime()
	if err != nil {
		t.Fatal(err)
	}
	moved := filepath.Join(parent, "moved")
	if err := os.Rename(original, moved); err != nil {
		t.Fatal(err)
	}
	repo = filepath.Join(moved, "project")
	_, next, err := Repository(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	release, err = next.Locks().PolicyLock()
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	if child, err := RegisteredChild(repo, next, target); err != nil || child != ChildPath(next, target) {
		t.Fatalf("repair: %q, %v", child, err)
	}
	after, err := next.IterRunsWithMtime()
	if err != nil || len(after) != 1 || before[0].MtimeNS != after[0].MtimeNS {
		t.Fatalf("mtime changed: %v %v %v", before, after, err)
	}
	run := after[0].Data
	slice := run["slices"].(map[string]any)["s"].(map[string]any)
	if run["child_wt"] != ChildPath(next, target) || slice["wt_real"] != WorkerPath(next, "r", "s") || slice["pending_rebase"].(map[string]any)["archive"] != filepath.Join(next.WorkspaceRoot, "r", "archive") {
		t.Fatalf("stale managed paths %v", run)
	}
}

func TestWorkspaceRepairFailures(t *testing.T) {
	repo, state := newWorkspace(t)
	release, err := state.Locks().PolicyLock()
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	if err := relocateRuns(state, state.Common); err != nil {
		t.Fatal(err)
	}
	key := pathWorkspaceID(state.Common)
	path, _, expected, err := CheckWorkspaceBinding(state, key)
	if err != nil {
		t.Fatal(err)
	}
	expected["common_git"] = filepath.Join(t.TempDir(), "old", ".git")
	if err := WriteJSON(path, expected); err != nil {
		t.Fatal(err)
	}
	children := filepath.Join(state.WorkspaceRoot, vocab.ChildWorktreesDir)
	if err := os.WriteFile(children, []byte("occupied"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := EnsureWorkspaceIdentity(repo, state); err == nil {
		t.Fatal("invalid child root")
	}
	if err := os.Remove(children); err != nil {
		t.Fatal(err)
	}
	delegated := filepath.Join(children, vocab.DelegationWorktreesDir)
	gitTestWrite(t, children, vocab.DelegationWorktreesDir, "occupied")
	if err := repairWorktrees(repo, state); err == nil {
		t.Fatal("invalid delegation root")
	}
	if err := os.Remove(delegated); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(children, 0100); err != nil {
		t.Fatal(err)
	}
	err = repairWorktrees(repo, state)
	if reset := os.Chmod(children, 0700); reset != nil {
		t.Fatal(reset)
	}
	if err == nil {
		t.Fatal("children scan error ignored")
	}
	gitTestWrite(t, children, "unregistered/.git", "bad")
	if err := repairWorktrees(repo+"/missing", state); err == nil {
		t.Fatal("repair error hidden")
	}
	if err := os.Remove(filepath.Join(children, "unregistered", ".git")); err != nil {
		t.Fatal(err)
	}
	gitTestWrite(t, state.Root, vocab.RunLocksSubdir, "invalid")
	if err := EnsureWorkspaceIdentity(repo, state); err == nil {
		t.Fatal("run catalog error hidden")
	}
	if err := rewriteRun(state, "r", TimedRecord{}); err == nil {
		t.Fatal("bad archive lookup")
	}
}

func TestWorkspaceRunRelocation(t *testing.T) {
	_, state := newWorkspace(t)
	oldCommon := filepath.Join(t.TempDir(), "old", ".git")
	prev := NewState(state.Common, filepath.Join(filepath.Dir(filepath.Dir(oldCommon)), filepath.Base(state.WorkspaceRoot)))
	target := "refs/heads/feat/x"
	row := TimedRecord{Data: map[string]any{"run_id": "r", "target_ref": target, "child_wt": ChildPath(prev, target)}}
	if err := relocateRun(prev, state, TimedRecord{}); err == nil {
		t.Fatal("missing run ID")
	}
	if err := relocateRun(prev, state, TimedRecord{Data: map[string]any{"run_id": "x"}}); err != nil {
		t.Fatalf("should leave foreign handles untouched: %v", err)
	}
	if err := relocateRun(prev, state, row); err == nil {
		t.Fatal("missing slices")
	}
	row.Data["slices"] = map[string]any{"bad/id": nil}
	if err := relocateRun(prev, state, row); err == nil {
		t.Fatal("invalid slice ID")
	}
	row.Data["slices"] = map[string]any{"s": map[string]any{"slice_id": "s", "wt_real": "other"}}
	if err := relocateRun(prev, state, row); err == nil {
		t.Fatal("missing record")
	}
	if err := state.SaveRun(row.Data); err != nil {
		t.Fatal(err)
	}
	if err := relocateRuns(state, oldCommon); err == nil {
		t.Fatal("non-managed worker should block relocation")
	}
	row.Data["changed"] = true
	if err := relocateRun(prev, state, row); err == nil {
		t.Fatal("concurrent record change should block relocation")
	}
	if err := rewriteRun(state, "r", TimedRecord{Data: map[string]any{"x": make(chan int)}}); err == nil {
		t.Fatal("invalid record write")
	}
	for _, slice := range []*string{nil, new(string)} {
		if slice != nil {
			*slice = "s"
		}
		path, err := state.LockPath("r", slice, true)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		if err := os.Mkdir(path, 0700); err != nil {
			t.Fatal(err)
		}
		if err := relocateRun(prev, state, row); err == nil {
			t.Fatal("acquisition error ignored")
		}
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
	}
}

func TestWorkspaceOrdinaryLock(t *testing.T) {
	state := NewState(t.TempDir(), t.TempDir())
	release, err := state.Locks().PolicyLock()
	if err != nil {
		t.Fatal(err)
	}
	release()
	if _, err := os.Stat(filepath.Join(state.Root, vocab.WorkspaceIDFile)); !os.IsNotExist(err) {
		t.Fatalf("plain state published repository identity: %v", err)
	}
	bad := NewState(t.TempDir(), t.TempDir())
	if err := os.WriteFile(bad.Root, []byte("occupied"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := bad.Locks().PolicyLock(); err == nil {
		t.Fatal("lock on invalid root")
	}
}

func TestWorkspacePublishCleanupAfterSyncFailure(t *testing.T) {
	dir := t.TempDir()
	final := filepath.Join(dir, "workspace_id")
	foreign := filepath.Join(dir, ".workspace_id-other")
	for _, name := range []string{final, foreign} {
		if err := os.WriteFile(name, []byte("prior"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Chmod(dir, 0300); err != nil {
		t.Fatal(err)
	}
	var published bool
	var writeErr error
	err := publishOnce(final, func(pending string) error {
		writeErr = atomicio.WriteBytesAtomic(pending, []byte("next"), 0600)
		_, statErr := os.Lstat(pending)
		published = statErr == nil
		return writeErr
	})
	if e := os.Chmod(dir, 0700); e != nil {
		t.Fatal(e)
	}
	if !published || writeErr == nil || !errors.Is(err, writeErr) {
		t.Fatalf("published=%v writeErr=%v result=%v", published, writeErr, err)
	}
	files, e := os.ReadDir(dir)
	if e != nil || len(files) != 2 {
		t.Fatalf("pending object leaked: %v, %v", files, e)
	}
	for _, name := range []string{final, foreign} {
		data, e := os.ReadFile(name)
		if e != nil || string(data) != "prior" {
			t.Fatalf("unrelated file changed: %s bytes=%q err=%v", name, data, e)
		}
	}
}
