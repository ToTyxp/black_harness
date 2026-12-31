package worktree_occ

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func TestOCCSnapshotContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Snapshot, Loaded worktree.BranchInstanceSnapshot
			Stored           json.RawMessage
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_snapshot.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing snapshot fixture")
	}
	for _, c := range f.Cases {
		state := NewState(t.TempDir(), "/workspace")
		target := string(c.Snapshot.TargetRef)
		if b, err := LoadBranchSnapshot(state, target); err != nil || b != nil {
			t.Fatalf("missing instance %v %v", b, err)
		}
		preflight, model := 2, 10
		opts := SaveSnapshotOptions{ReviewStartedAt: "2026-12-01T08:00:00+00:00", PreflightGateMS: &preflight, ReviewLLMMS: &model}
		if err := SaveBranchSnapshot(state, c.Snapshot, opts); err != nil {
			t.Fatal(err)
		}
		path, err := InstancePath(state, target, false)
		if err != nil {
			t.Fatal(err)
		}
		stored, err := ReadJSON(path)
		if err != nil {
			t.Fatal(err)
		}
		gate := stored["gate_evidence"].(map[string]any)
		start := gate["created_at"]
		times := gate["review_times"].(map[string]any)["review.md"].(map[string]any)
		if start == nil || times["ended_at"] == nil {
			t.Fatal("missing timestamps")
		}
		delete(gate, "created_at")
		delete(times, "ended_at")
		want, err := jsonstrict.Decode(c.Stored)
		if err != nil || !reflect.DeepEqual(stored, want) {
			t.Fatalf("stored=%#v want=%#v %v", stored, want, err)
		}
		b, err := LoadBranchSnapshot(state, target)
		if err != nil || !reflect.DeepEqual(b, &c.Loaded) {
			t.Fatalf("loaded=%+v want=%+v err=%v", b, c.Loaded, err)
		}
		if list, err := BranchSnapshots(state); err != nil || len(list) != 1 || !reflect.DeepEqual(list[0], *b) {
			t.Fatalf("snapshots=%v %v", list, err)
		}
		if err := SaveBranchSnapshot(state, *b, SaveSnapshotOptions{EndedAt: "done"}); err != nil {
			t.Fatal(err)
		}
		stored, err = ReadJSON(path)
		if err != nil {
			t.Fatal(err)
		}
		history := stored["gate_evidence"].(map[string]any)
		if history["ended_at"] != "done" || history["created_at"] != start || history["review_times"] == nil {
			t.Fatalf("lost review history: %v", history)
		}
	}
}

func TestSnapshotGate(t *testing.T) {
	repo := gitTestRepo(t)
	oid := vocab.CommitOID(gitTestCommit(t, repo, "x", "old"))
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	target := "refs/heads/feat/x"
	gitTestLine(t, repo, "branch", "feat/x", "HEAD")
	b := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_"+strings.Repeat("a", 32))
	b.Contract.Gate = "go test"
	b.Contract.Protect = nil
	b.Reviews = nil
	b.MergedChildren = nil
	b.GateVerifiedSHA, b.GateVerifiedContractVersion = &oid, &b.ContractVersion
	if err := SaveBranchSnapshot(state, b, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	loaded, err := LoadBranchSnapshot(state, target)
	if err != nil || loaded == nil || loaded.GateVerifiedSHA == nil || *loaded.GateVerifiedSHA != oid {
		t.Fatalf("expected verified gate: %v %v", loaded, err)
	}
	gitTestLine(t, repo, "branch", "-D", "feat/x")
	loaded, err = LoadBranchSnapshot(state, target)
	if err != nil || loaded == nil || loaded.GateVerifiedSHA != nil {
		t.Fatalf("stale gate: %v %v", loaded, err)
	}
	gitTestLine(t, repo, "symbolic-ref", target, "refs/heads/missing")
	if _, err := LoadBranchSnapshot(state, target); err == nil {
		t.Fatal("unresolvable gate")
	}
	b.Contract.DelegationDepth = 2
	b.Contract.AllowedScope = []string{"secret"}
	contract, err := StoredContract(b.Contract)
	if err != nil || contract["delegation_depth"] != nil || contract["allowed_scope"] != nil {
		t.Fatalf("stored authority leaked: %v %v", contract, err)
	}
}

func TestSnapshotSideEvidence(t *testing.T) {
	row := map[string]any{
		"target_ref": "refs/heads/feat/topic", "instance_id": "inst_1", "merged_verified_sha": "abc",
		"reviews":         []any{map[string]any{"round": 1, "contract_version": 2, "reviewed_sha": "a", "main_base_sha": "b", "diff_stat": "diff", "out_path": "r", "verdict": "PASS", "intent_aligned": true}},
		"review_evidence": map[string]any{"1": map[string]any{"reviewed_sha": "a", "main_base_sha": "b", "contract_version": 2, "review_mode": "gate", "merged_child_count": 1}},
		"merged_children": []any{map[string]any{"child_ref": "x", "instance_id": "i", "verified_sha": "c", "parent_before": "b", "parent_after": "a"}},
		"child_evidence":  map[string]any{"c:a": map[string]any{"instance_id": "i", "parent_before": "b", "changed_files": []any{"x.go"}, "merge_parents": []any{"a"}}},
	}
	data := &InstanceRecord{Record: row}
	b, ok := restoreSnapshot(nil, data)
	if !ok || b.MergedVerifiedSHA == nil || *b.MergedVerifiedSHA != "abc" || b.Reviews[0].MergedChildCount != 1 || len(b.MergedChildren[0].ChangedFiles) != 1 {
		t.Fatalf("failed to restore evidence %+v", b)
	}
	e := row["review_evidence"].(map[string]any)["1"].(map[string]any)
	e["merged_child_count"] = 2
	if b, ok := restoreSnapshot(nil, data); !ok || b.Reviews[0].MergedChildCount != 0 {
		t.Fatal("invalid child count")
	}
	e["reviewed_sha"] = "stale"
	if b, ok := restoreSnapshot(nil, data); !ok || b.Reviews[0].ReviewMode != nil {
		t.Fatal("stale review evidence attached")
	}
	child := row["merged_children"].([]any)[0]
	row["merged_children"] = []any{child, child}
	if b, ok := restoreSnapshot(nil, data); !ok || len(b.MergedChildren[0].ChangedFiles) != 0 {
		t.Fatal("ambiguous child evidence")
	}
	for k, v := range map[string]any{"target_ref": nil, "contract_version": "bad", "coordinator": 1, "reviews": []any{nil}, "merged_children": "bad", "review_evidence": map[string]any{"1": map[string]any{"unknown": 42}}} {
		prev, had := row[k]
		row[k] = v
		if _, ok := restoreSnapshot(nil, data); ok {
			t.Errorf("accepted invalid %s", k)
		}
		if had {
			row[k] = prev
		} else {
			delete(row, k)
		}
	}
	if _, ok := evidenceIndex(map[string]any{"key": map[string]any{"parent_instance_id": false}}, 1, false); ok {
		t.Fatal("accepted bad retired evidence")
	}
	if childEvidenceStrings([]any{1}) {
		t.Fatal("non-string path")
	}
	if _, ok := snapshotChildren(map[string]any{"merged_children": []any{map[string]any{}}}); ok {
		t.Fatal("missing child fields")
	}
	review := row["reviews"].([]any)[0].(map[string]any)
	for _, bad := range []any{nil, "invalid"} {
		review["round"] = bad
		if _, ok := snapshotReviews(row, 0); ok {
			t.Fatal("invalid review round")
		}
	}
}

func TestSnapshotFailures(t *testing.T) {
	s := NewState(t.TempDir(), t.TempDir())
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "inst_example")
	if err := SaveBranchSnapshot(s, b, SaveSnapshotOptions{Replaces: "stale"}); err == nil {
		t.Fatal("missing previous instance")
	}
	if err := SaveBranchSnapshot(s, b, SaveSnapshotOptions{ReviewStartedAt: "start"}); err == nil {
		t.Fatal("no review when starting interval")
	}
	nan := math.NaN()
	b.Contract.DeadlineTS = &nan
	if err := SaveBranchSnapshot(s, b, SaveSnapshotOptions{}); err == nil {
		t.Fatal("invalid duration")
	}
	b.Contract.DeadlineTS = nil
	path, err := InstancePath(s, string(b.TargetRef), true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := SaveBranchSnapshot(s, b, SaveSnapshotOptions{}); err == nil {
		t.Fatal("overwrote corrupt file")
	}
	if _, err := BranchSnapshots(s); err == nil {
		t.Fatal("ignored corrupt file")
	}
	s = NewState(t.TempDir(), t.TempDir())
	if err := os.WriteFile(s.Root, []byte("file"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadBranchSnapshot(s, string(b.TargetRef)); err == nil {
		t.Fatal("bad state root")
	}
	if err := SaveBranchSnapshot(s, b, SaveSnapshotOptions{}); err == nil {
		t.Fatal("bad state root")
	}
	if _, err := BranchSnapshots(s); err == nil {
		t.Fatal("bad state root")
	}
}

func TestSnapshotInaccessibleStorage(t *testing.T) {
	state := NewState(t.TempDir(), t.TempDir())
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "inst_example")
	if children, ok := snapshotChildren(map[string]any{}); !ok || len(children) != 0 {
		t.Fatalf("missing children: %v", children)
	}
	if err := os.Chmod(state.Common, 0500); err != nil {
		t.Fatal(err)
	}
	err := SaveBranchSnapshot(state, b, SaveSnapshotOptions{})
	if restore := os.Chmod(state.Common, 0700); restore != nil {
		t.Fatal(restore)
	}
	if err == nil {
		t.Fatal("failed instance directory creation was hidden")
	}
	dir, err := state.Subdir(vocab.InstancesSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(dir, 0100); err != nil {
		t.Fatal(err)
	}
	_, err = BranchSnapshots(state)
	if restore := os.Chmod(dir, 0700); restore != nil {
		t.Fatal(restore)
	}
	if err == nil {
		t.Fatal("failed scan was hidden")
	}
}
