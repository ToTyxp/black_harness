package container

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/runtimeenv"
)

type gcInventory struct {
	worktree.WorktreeOccPort
	repo    string
	applied bool
	row     map[string]any
	err     error
}

func (p *gcInventory) GC(repo string, apply bool, ids []string) (map[string]any, error) {
	if ids != nil {
		return nil, errors.New("unexpected targeted cleanup")
	}
	p.repo, p.applied = repo, apply
	return p.row, p.err
}

type gcRunner struct {
	runner.CodexRunnerPort
	applied bool
	err     error
}

func (p *gcRunner) GC(apply bool) (map[string]any, error) {
	p.applied = apply
	return map[string]any{"released": 2}, p.err
}

type gcRelay struct {
	lead.LeadPort
	applied         bool
	sealed, primary []string
	err             error
}

func (p *gcRelay) GC(apply bool, sealed, primary []string) (map[string]any, error) {
	p.applied, p.sealed, p.primary = apply, sealed, primary
	return map[string]any{"closed": 3}, p.err
}

func gcWorktrees(t *testing.T) string {
	t.Helper()
	root := runtimeenv.ResolveCanonicalPath(t.TempDir())
	for _, args := range [][]string{
		{"init", "-q", "-b", "main", "repo"},
		{"-C", "repo", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base", "--allow-empty"},
		{"-C", "repo", "worktree", "add", "--quiet", "-b", "child", filepath.Join(root, "child")},
	} {
		cmd := exec.Command("git", args...)
		cmd.Dir = root
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root, "GIT_CONFIG_NOSYSTEM=1"}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s %v", args, out, err)
		}
	}
	return root
}

func TestRuntimeGCContract(t *testing.T) {
	var f struct {
		Baseline  string
		Reference string `json:"reference_primary"`
		Cases     []struct {
			Repo            string
			Apply           bool
			Result          map[string]any
			RunnerApply     bool `json:"runner_apply"`
			RelayApply      bool `json:"relay_apply"`
			Sealed, Primary []string
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/rtgc.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) != 2 {
		t.Fatal("missing GC reference")
	}
	root := gcWorktrees(t)
	instances := []string{"inst_a", "inst_b"}
	for _, tc := range f.Cases {
		occ := &gcInventory{row: map[string]any{"sealed_instances": instances, "warnings": []any{"keep"}}}
		worker, relay := &gcRunner{}, &gcRelay{}
		rt := RuntimeContainer{OCC: occ, Runner: worker, Relay: relay}
		repo := filepath.Join(root, tc.Repo)
		result, err := rt.CollectGarbage(repo, tc.Apply)
		if err != nil {
			t.Fatal(err)
		}
		got, err := json.Marshal(result)
		if err != nil {
			t.Fatal(err)
		}
		want, err := json.Marshal(tc.Result)
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != string(want) || occ.row["runner"] != nil || occ.row["relay"] != nil {
			t.Errorf("result %s expected %s, original %v", got, want, occ.row)
		}
		if occ.repo != repo || occ.applied != tc.Apply || worker.applied != tc.RunnerApply || relay.applied != tc.RelayApply {
			t.Errorf("wrong dispatch %s %v %v %v", occ.repo, occ.applied, worker.applied, relay.applied)
		}
		// The absolute root is different in each checkout. Verify both the
		// frozen reference keys and the keys actually passed to the relay.
		keys := relayKeys(f.Reference, instances)
		actual := []string{runtimeenv.LeadBindingKey(filepath.Join(root, "repo"), "inst_a"), runtimeenv.LeadBindingKey(filepath.Join(root, "repo"), "inst_b")}
		if !slices.Equal(keys, tc.Sealed) || !slices.Equal(keys, tc.Primary) || !slices.Equal(actual, relay.sealed) || !slices.Equal(actual, relay.primary) {
			t.Errorf("wrong relay keys: %v %v", relay.sealed, relay.primary)
		}
		relay.primary[0] = "modified"
		if relay.sealed[0] != actual[0] {
			t.Fatal("shared mutable key slices")
		}
	}
}

func TestRuntimeGCFailures(t *testing.T) {
	repo := filepath.Join(gcWorktrees(t), "repo")
	fail := errors.New("cleanup failed")
	occ := &gcInventory{row: map[string]any{"sealed_instances": []string{}}, err: fail}
	rt := RuntimeContainer{OCC: occ}
	assert := func(want error) {
		t.Helper()
		got, err := rt.CollectGarbage(repo, true)
		if got != nil || err == nil || want != nil && !errors.Is(err, want) {
			t.Fatalf("GC result %v err %v", got, err)
		}
	}
	assert(fail)
	occ.err = nil
	delete(occ.row, "sealed_instances")
	assert(nil)
	occ.row["sealed_instances"] = []string{}
	rt.Runner = &gcRunner{err: fail}
	assert(fail)
	rt.Runner = &gcRunner{}
	rt.Relay = &gcRelay{err: fail}
	assert(fail)
	repo = t.TempDir()
	if err := os.WriteFile(filepath.Join(repo, ".git"), []byte("invalid pointer"), 0600); err != nil {
		t.Fatal(err)
	}
	rt.Runner = nil
	assert(nil)
}
