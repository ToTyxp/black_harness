package worktree_occ

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func statusRepository(t *testing.T, repo, ref string) {
	t.Helper()
	for _, args := range [][]string{
		{"init", "-q", "-b", "main"},
		{"-c", "user.name=History", "-c", "user.email=history@example.org", "commit", "--allow-empty", "-qm", "start"},
		{"update-ref", ref, "HEAD"},
	} {
		cmd := exec.Command("git", args...)
		cmd.Dir = repo
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + repo, "TMPDIR=" + os.TempDir(), "GIT_CONFIG_NOSYSTEM=1"}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
}

func TestOCCRunStatusContract(t *testing.T) {
	data, err := ReadJSON("../../tests/fixtures/occrunstatus.json")
	stateMust(t, err)
	s := NewState(t.TempDir(), "workspace")
	stateMust(t, s.SaveRun(rowMap(data["run"])))
	id := "a"
	for _, raw := range data["cases"].([]any) {
		row := rowMap(raw)
		history := row["history"].(bool)
		result, err := RunStatus(s, "x", &id, history)
		stateMust(t, err)
		if !reflect.DeepEqual(result, row["slice"]) {
			t.Fatalf("slice %v want %v", result, row["slice"])
		}
		if history {
			want := rowMap(row["expected"])
			var visits int
			n, rows, err := recentRunSummaries(s.Common, s, func(run map[string]any) error { visits++; return nil })
			stateMust(t, err)
			if visits != 1 || n != want["total_runs"] || !reflect.DeepEqual(rows, want["runs"]) {
				t.Fatalf("visits=%d total=%d runs=%v want %v", visits, n, rows, want)
			}
		}
	}
}

func TestRunStatusValidation(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run := runData("x", 1)
	stateMust(t, s.SaveRun(run))
	bad, absent := "..", "a"
	for _, tc := range []struct {
		id  string
		sid *string
	}{{"..", nil}, {"missing", nil}, {"x", &bad}, {"x", &absent}} {
		if _, err := RunStatus(s, tc.id, tc.sid, true); err == nil {
			t.Fatalf("accepted %+v", tc)
		}
	}
	f := recordExample(t)
	run["instance_id"] = f.instance["instance_id"]
	run["branch_contract"] = f.instance["contract"]
	run["target_ref"] = f.target
	run["delegation_generation"] = 1
	stateMust(t, f.state.SaveRun(run))
	result, err := RunStatus(f.state, "x", nil, false)
	stateMust(t, err)
	contract := rowMap(rowMap(result["run"])["branch_contract"])
	if contract["delegation_id"] != f.id {
		t.Fatal(result)
	}
	run["instance_id"] = "wrong"
	stateMust(t, f.state.SaveRun(run))
	_, err = RunStatus(f.state, "x", nil, true)
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	run["branch_contract"] = map[string]any{"unexpected": 1}
	if _, err = projectRun(f.state, run); err == nil {
		t.Fatal("invalid contract projected")
	}
}

func TestRunLiveness(t *testing.T) {
	f := recordExample(t)
	repo := t.TempDir()
	statusRepository(t, repo, f.target)
	current, err := liveInstance(repo, f.state, f.target)
	stateMust(t, err)
	run := map[string]any{"instance_id": f.instance["instance_id"], "delegation_generation": 1}
	if !isLiveRun(run, current) || runState(run, true) != "active" {
		t.Fatal(current)
	}
	run["partial_landed"] = map[string]any{"landed_oid": "partial"}
	if runState(run, true) != "partial" {
		t.Fatal("missing partial")
	}
	run["landed"] = map[string]any{"landed_oid": "complete"}
	if runState(run, true) != "landed" {
		t.Fatal("missing landing")
	}
	run["merged_verified_sha"] = "merged"
	if isLiveRun(run, current) || runState(run, false) != "merged" {
		t.Fatal("missing merge")
	}
	f.lease["state"] = "ABORTED"
	f.lease["generation"] = 2
	stateMust(t, WriteJSON(f.path, f.lease))
	if got, err := liveInstance(repo, f.state, f.target); err != nil || got != nil {
		t.Fatal(got, err)
	}
	parent, err := InstancePath(f.state, f.parent, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(parent, map[string]any{"target_ref": f.parent, "instance_id": "p", "contract": map[string]any{}}))
	if got, err := liveInstance(repo, f.state, f.parent); err != nil || got != nil {
		t.Fatal(got, err)
	}
	if !isLiveRun(map[string]any{"instance_id": "p"}, &liveBranch{id: "p"}) {
		t.Fatal("missing parent")
	}
}

func TestRecentRunOrder(t *testing.T) {
	if rankRuns(rankedRun{live: true}, rankedRun{}) >= 0 || rankRuns(rankedRun{}, rankedRun{live: true}) <= 0 || rankRuns(rankedRun{id: "b"}, rankedRun{id: "a"}) >= 0 {
		t.Fatal("incorrect live or tied ranking")
	}
	s := NewState(t.TempDir(), "workspace")
	stateMust(t, s.SaveRun(runData("x", 1)))
	fail := errors.New("leases unavailable")
	_, _, err := recentRunSummaries(s.Common, s, func(map[string]any) error { return fail })
	if !errors.Is(err, fail) {
		t.Fatal(err)
	}
	ordinary := runData("x", 1)
	ordinary["target_ref"] = "refs/heads/feat/x"
	stateMust(t, s.SaveRun(ordinary))
	path, err := InstancePath(s, ordinary["target_ref"].(string), true)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, map[string]any{}))
	_, _, err = recentRunSummaries(s.Common, s, func(map[string]any) error { return nil })
	stateRequireCode(t, err, "BAD_BRANCH_SNAPSHOT")
	stateMust(t, os.WriteFile(filepath.Join(s.Root, vocab.RunLocksSubdir, "bad.json"), []byte("bad"), 0600))
	_, _, err = recentRunSummaries(s.Common, s, func(map[string]any) error { return nil })
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	preview := runSummary(map[string]any{"goal": strings.Repeat("文", 200)}, false)
	if len(preview["goal"].(string)) >= 600 {
		t.Fatal("missing goal clipping")
	}
}
