package cli

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"reflect"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
)

type gcCommandOCC struct {
	worktree.WorktreeOccPort
	repo    string
	applied bool
	err     error
}

func (o *gcCommandOCC) GC(repo string, apply bool, ids []string) (map[string]any, error) {
	o.repo, o.applied = repo, apply
	return map[string]any{"removed": 2, "archives": 1, "sealed_instances": []string{}, "warnings": []any{}}, o.err
}

type gcCommandRunner struct{ runner.CodexRunnerPort }

func (gcCommandRunner) GC(bool) (map[string]any, error) {
	return map[string]any{"collected": "runner"}, nil
}

type gcCommandRelay struct{ lead.LeadPort }

func (gcCommandRelay) GC(bool, []string, []string) (map[string]any, error) {
	return map[string]any{"collected": "relay"}, nil
}

func TestCLIGCContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Apply, Applied bool
			Payload        json.RawMessage
			Code           int
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/cli_gc.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) != 2 {
		t.Fatal("missing GC dry-run or apply fixture")
	}
	repo := t.TempDir()
	cmd := exec.Command("git", "init", "-q", "-b", "main", repo)
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + repo, "TMPDIR=" + repo, "GIT_CONFIG_NOSYSTEM=1"}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git init: %s %v", out, err)
	}
	for _, tc := range f.Cases {
		argv := []string{"bbx", "gc", repo}
		if tc.Apply {
			argv = append(argv, "--apply")
		}
		args, err := grammar.Parse(argv)
		if err != nil {
			t.Fatal(err)
		}
		occ := &gcCommandOCC{}
		rt := container.RuntimeContainer{OCC: occ, Runner: gcCommandRunner{}, Relay: gcCommandRelay{}}
		got, code, err := HandleGC(&rt, args)
		if err != nil {
			t.Fatal(err)
		}
		actual, err := AsDict(got)
		if err != nil {
			t.Fatal(err)
		}
		want, err := jsonstrict.Decode(tc.Payload)
		if err != nil {
			t.Fatal(err)
		}
		if code != tc.Code || !reflect.DeepEqual(actual, want) || occ.applied != tc.Applied || occ.repo != repo {
			t.Fatalf("gc %v=%v code=%d applied=%v", argv, actual, code, occ.applied)
		}
		occ.err = errors.New("GC denied")
		if got, code, err := HandleGC(&rt, args); got != nil || code == 0 || !errors.Is(err, occ.err) {
			t.Fatalf("failure hidden %v %d %v", got, code, err)
		}
	}
}
