package worktree_occ

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func statusFixture(t *testing.T) (*State, string, map[string]any) {
	t.Helper()
	s := NewState(t.TempDir(), t.TempDir())
	repo := t.TempDir()
	data, err := ReadJSON("../../tests/fixtures/occstatus.json")
	stateMust(t, err)
	instance := rowMap(data["instance"])
	target := instance["target_ref"].(string)
	statusRepository(t, repo, target)
	path, err := InstancePath(s, target, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, instance))
	dir, err := s.Subdir(vocab.MergesSubdir, true)
	stateMust(t, err)
	stateMust(t, WriteJSON(filepath.Join(dir, "entry.json"), data["merge"]))
	return s, repo, data
}

func TestOCCStatusContract(t *testing.T) {
	state, repo, fixture := statusFixture(t)
	head, err := Head(repo)
	stateMust(t, err)
	for _, raw := range fixture["cases"].([]any) {
		row := rowMap(raw)
		var branch *string
		if v, ok := row["branch"].(string); ok {
			branch = &v
		}
		result, err := RepositoryStatus(repo, state, branch, row["history"].(bool))
		stateMust(t, err)
		want := rowMap(row["expected"])
		for _, entry := range want["branches"].([]any) {
			b := rowMap(entry)
			for _, key := range []string{"head_sha", "base_sha", "main_base_sha"} {
				b[key] = head
			}
		}
		a, err := json.Marshal(result)
		stateMust(t, err)
		b, err := json.Marshal(want)
		stateMust(t, err)
		if string(a) != string(b) {
			t.Fatalf("status %s want %s", a, b)
		}
	}
}

func TestOCCStatusMerges(t *testing.T) {
	state, _, _ := statusFixture(t)
	dir, err := state.Subdir(vocab.MergesSubdir, false)
	stateMust(t, err)
	file := filepath.Join(dir, "new.json")
	history := filepath.Join(dir, "new.history")
	record := map[string]any{"target_ref": "refs/heads/feat/new", "instance_id": "inst", "verified_sha": "abc", "dest_ref": "other"}
	stateMust(t, WriteJSON(file, record))
	n, rows, err := recentMerges(state)
	stateMust(t, err)
	if n != 2 || rowMap(rows[1])["merged_at"] != nil || rowMap(rows[1])["dest_ref"] != "other" {
		t.Fatal(n, rows)
	}
	record["merged_at"] = "2026-08-02"
	record["instance_id"] = "other"
	stateMust(t, WriteJSON(history, record))
	_, rows, err = recentMerges(state)
	stateMust(t, err)
	if rowMap(rows[1])["merged_at"] != nil {
		t.Fatal("used another instance's time")
	}
	record["instance_id"] = "inst"
	stateMust(t, WriteJSON(history, record))
	_, rows, err = recentMerges(state)
	stateMust(t, err)
	if rowMap(rows[0])["merged_at"] != "2026-08-02" {
		t.Fatal(rows)
	}
	stateMust(t, os.WriteFile(history, []byte("bad"), 0600))
	_, _, err = recentMerges(state)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	stateMust(t, WriteJSON(file, map[string]any{"merged_child": false}))
	if _, _, err = recentMerges(state); err == nil {
		t.Fatal("invalid merged child accepted")
	}
	stateMust(t, os.WriteFile(file, []byte("bad"), 0600))
	_, _, err = recentMerges(state)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}

func TestOCCStatusErrors(t *testing.T) {
	state, repo, fixture := statusFixture(t)
	target := rowMap(fixture["instance"])["target_ref"].(string)
	bad := "main"
	_, err := RepositoryStatus(repo, state, &bad, true)
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	if _, err := activeBranches(filepath.Join(repo, "missing"), state, nil); err == nil {
		t.Fatal("missing git accepted")
	}
	stateMust(t, os.WriteFile(filepath.Join(state.Root, vocab.DelegationsSubdir), nil, 0600))
	_, err = RepositoryStatus(repo, state, nil, false)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	path, err := InstancePath(state, target, false)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, map[string]any{}))
	_, err = activeBranches(repo, state, &target)
	stateRequireCode(t, err, "BAD_BRANCH_SNAPSHOT")
	_, err = activeBranches(repo, state, nil)
	stateRequireCode(t, err, "BAD_BRANCH_SNAPSHOT")
	broken := NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(broken.Root, nil, 0600))
	_, _, err = recentMerges(broken)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	leases := statusLeases{}
	for _, history := range []bool{true, false} {
		err = leases.populate(repo, broken, map[string]any{}, history)
		stateRequireCode(t, err, "BAD_STATE_PATH")
	}
}

func TestOCCStatusDelegates(t *testing.T) {
	f := recordExample(t)
	leases := statusLeases{}
	parent := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(f.parent), "p")
	deputies, err := leases.includeDelegations([]activeBranch{{snapshot: parent}}, f.state)
	stateMust(t, err)
	if len(deputies) != 1 {
		t.Fatal(deputies)
	}
	key := statusKey{f.target, f.instance["instance_id"].(string)}
	if err = leases.collect(map[string]any{"target_ref": "other"}); err != nil {
		t.Fatal(err)
	}
	lease := worktree.ScopeLease{RunID: "r", SliceID: "s", LeaseID: "l", RequestID: "rq", Branch: "feat/task--dep-x", InstanceID: key.instance, Generation: 1, State: worktree.LeaseUnknown, AttemptID: "a", WriteScope: []string{"src/**"}, ReadPins: []worktree.ReadPin{}}
	row, err := RecordMap(lease)
	stateMust(t, err)
	run := map[string]any{"target_ref": f.target, "instance_id": key.instance, "run_id": "r", "slices": map[string]any{"s": map[string]any{"lease": row}}}
	stateMust(t, f.state.SaveRun(run))
	stateMust(t, leases.populate(f.state.Common, f.state, map[string]any{}, false))
	summary := rowMap(leases.delegationSummaries(deputies)["p"][0])
	if summary["open_child_leases"] != 1 || summary["unknown_child_leases"] != 1 {
		t.Fatal(summary)
	}
	row["generation"] = "invalid"
	stateMust(t, f.state.SaveRun(run))
	if err := leases.populate("repo", f.state, map[string]any{}, false); err == nil {
		t.Fatal("invalid lease")
	}
	f.lease["child_branch"] = "main"
	stateMust(t, WriteJSON(f.path, f.lease))
	if _, err := leases.includeDelegations([]activeBranch{{snapshot: parent}}, f.state); err == nil {
		t.Fatal("invalid child branch accepted")
	}
}

func TestOCCBranchProjection(t *testing.T) {
	f := recordExample(t)
	repo := t.TempDir()
	statusRepository(t, repo, f.parent)
	oid, err := Head(repo)
	stateMust(t, err)
	child := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(f.target), f.instance["instance_id"].(string))
	instance, err := ReadInstance(f.state, f.record, false)
	stateMust(t, err)
	child.Contract = instance.Contract
	b := activeBranch{child, oid}
	result, err := b.summary(repo, f.state, "", nil, nil)
	stateMust(t, err)
	if result["base_sha"] != oid || result["main_base_sha"] != nil || result["delegation_id"] != f.id {
		t.Fatal(result)
	}
	if _, err := b.summary(filepath.Join(repo, "missing"), f.state, "", nil, nil); err == nil {
		t.Fatal("missing base lookup")
	}
	b.snapshot.Contract.DelegationDepth++
	_, err = b.summary(repo, f.state, "", nil, nil)
	stateRequireCode(t, err, "DELEGATION_MISMATCH")
	bad := math.NaN()
	b.snapshot.Contract.DeadlineTS = &bad
	if _, err = b.summary(repo, f.state, "", nil, nil); err == nil {
		t.Fatal("nonfinite deadline")
	}
	b.snapshot.Contract = snapshot.DefaultBranchContract()
	last := worktree.BranchReviewRecord{ReviewedSHA: vocab.CommitOID(oid), MainBaseSHA: vocab.CommitOID(oid), BaseRef: vocab.MainRef, Round: 1, ContractVersion: 1, Verdict: "PASS"}
	b.snapshot.Reviews = []worktree.BranchReviewRecord{last}
	result, err = b.summary(repo, f.state, oid, nil, nil)
	stateMust(t, err)
	want, err := RecordMap(last)
	stateMust(t, err)
	if !reflect.DeepEqual(result["latest_review"], want) {
		t.Fatal(result)
	}
}

func TestStatusPartialHistory(t *testing.T) {
	s, repo, data := statusFixture(t)
	if n, _, err := summarizeMerges(recordFiles{"gone": filepath.Join(s.Root, "gone")}); err != nil || n != 0 {
		t.Fatalf("stale merge %d %v", n, err)
	}
	dir, err := s.Subdir(vocab.MergesSubdir, false)
	stateMust(t, err)
	stateMust(t, os.WriteFile(filepath.Join(dir, "entry.json"), []byte("broken"), 0600))
	_, err = RepositoryStatus(repo, s, nil, true)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	leases := statusLeases{}
	if err = leases.appendRows(statusKey{}, []worktree.ScopeLease{{CreatedTS: math.NaN()}}); err == nil {
		t.Fatal("bad lease clock")
	}
	if _, err = branchSummaries(filepath.Join(repo, "missing"), s, map[string]any{}, nil, leases, nil); err == nil {
		t.Fatal("missing target repository")
	}
	bad := math.NaN()
	branch := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/task", "inst")
	branch.Contract.DeadlineTS = &bad
	if _, err = branchSummaries(repo, s, map[string]any{}, []activeBranch{{snapshot: branch}}, leases, nil); err == nil {
		t.Fatal("invalid branch deadline")
	}
	head, err := Head(repo)
	stateMust(t, err)
	instance := rowMap(data["instance"])
	instance["merged_verified_sha"] = head
	path, err := InstancePath(s, string(branch.TargetRef), false)
	stateMust(t, err)
	stateMust(t, WriteJSON(path, instance))
	name := "task"
	active, err := activeBranches(repo, s, &name)
	if err != nil || len(active) > 0 {
		t.Fatal(active, err)
	}
}
