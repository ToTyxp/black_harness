package worktree_occ

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestInlineRoundUsesActualGitCandidate(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("BBX_CONFIG_DIR", filepath.Join(home, "config"))
	t.Setenv("BBX_CACHE_DIR", filepath.Join(home, "cache"))
	repo, _, base := replayTestRepo(t, "src/f", "start\n", "src/g", "other\n")
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	state.Primary, state.ConfigDir = repo, filepath.Join(home, "config")
	run, item := replayInput(base)
	target, err := ChildRef("topic")
	if err != nil {
		t.Fatal(err)
	}
	rebaseGit(t, repo, "update-ref", target, base)
	branch := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_inline")
	branch.Contract.Goal = "apply edit"
	if err := SaveBranchSnapshot(state, branch, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	item["spec"] = map[string]any{"instance_id": branch.InstanceID, "intent": "edit frozen file", "scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}, "verify_cmd": "git ls-files", "edits": []any{map[string]any{"op": "replace", "path": "src/f", "new": "final\n"}}}
	contract, err := StoredContract(branch.Contract)
	if err != nil {
		t.Fatal(err)
	}
	run["target_ref"], run["instance_id"], run["branch_contract"] = target, branch.InstanceID, contract
	run["contract_version"], run["child_wt"] = branch.ContractVersion, repo
	if _, err = SaveRun(state, run); err != nil {
		t.Fatal(err)
	}
	rounds := NewSliceRounds(func(runner.TurnRequest) (runner.TurnResult, error) {
		t.Fatal("inline edits reached worker")
		return runner.TurnResult{}, nil
	}, nil, nil, state.ConfigDir, nil)
	result, err := rounds.Run(RoundRequest{Repo: repo, State: state, RunID: "R", SID: "S", MaxAttempts: vocab.IntegerOf(1)})
	if err != nil || result["ok"] != true || result["fence_ok"] != true {
		t.Fatalf("inline outcome %+v %#v", result, err)
	}
	oid := roundText(result["pinned_oid"])
	if oid == "" || rebaseGit(t, repo, "show", oid+":src/f") != "final" || rebaseGit(t, repo, "rev-parse", oid+"^") != base {
		t.Fatalf("bad candidate %s", oid)
	}
	if raw, err := os.ReadFile(filepath.Join(repo, "src/f")); err != nil || string(raw) != "start\n" {
		t.Fatal("changed live checkout")
	}
	saved, err := state.Run("R", true)
	if err != nil {
		t.Fatal(err)
	}
	current := roundObject(roundObject(saved["slices"])["S"])
	if current["head_sha"] != oid || current["attempts_used"] != 0 {
		t.Fatalf("unexpected publication or model usage: %v", current)
	}
	expected := json.Number("1")
	replayed, err := rounds.Run(RoundRequest{Repo: repo, State: state, RunID: "R", SID: "S", MaxAttempts: vocab.IntegerOf(1), Reverify: true, AutoStage: true, ExpectRound: &expected})
	if err != nil || replayed["ok"] != true || replayed["staged"] != true || replayed["pinned_oid"] != oid || replayed["round_id"] != "r2" || replayed["candidate_round_id"] != "r1" {
		t.Fatalf("reverify: %+v %#v", replayed, err)
	}
	if got := rebaseGit(t, repo, "rev-parse", StagedRef("R", "S")); got != oid {
		t.Fatalf("staged %s want %s", got, oid)
	}
	if got := rebaseGit(t, repo, "rev-parse", target); got != base {
		t.Fatalf("advanced target before landing: %s", got)
	}
}
