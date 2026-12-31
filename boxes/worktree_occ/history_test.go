package worktree_occ

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestOCCHistoryContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Start, Ended     string
			Preflight, Model int
			Interval         json.RawMessage
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_history.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing instance timing evidence")
	}
	for _, c := range f.Cases {
		s := NewState(t.TempDir(), t.TempDir())
		b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "inst_first")
		b.Reviews = []worktree.BranchReviewRecord{{Round: 1, OutPath: "review.md"}}
		if err := SaveBranchSnapshot(s, b, SaveSnapshotOptions{ReviewStartedAt: c.Start, EndedAt: c.Ended, PreflightGateMS: &c.Preflight, ReviewLLMMS: &c.Model}); err != nil {
			t.Fatal(err)
		}
		times, err := InstanceHistory(s, b)
		if err != nil || times["ended_at"] != c.Ended {
			t.Fatalf("timing %v %v", times, err)
		}
		interval := times["review_times"].(map[string]any)["review.md"].(map[string]any)
		if interval["ended_at"] == nil {
			t.Fatal("missing completion")
		}
		interval["ended_at"] = "end"
		expect, err := jsonstrict.Decode(c.Interval)
		if err != nil || !reflect.DeepEqual(expect, interval) {
			t.Fatalf("saved timing %v expected %v %v", interval, expect, err)
		}
		interval["preflight_gate_ms"] = true
		got, err := ReviewInterval(interval)
		if err != nil || !reflect.DeepEqual(got, expect) {
			t.Fatalf("receipt timing %v %v", got, err)
		}
		delete(interval, "started_at")
		if _, err := ReviewInterval(interval); err == nil {
			t.Fatal("missing start accepted")
		}
		b.InstanceID = "inst_second"
		next, err := InstanceHistory(s, b)
		if err != nil || next["created_at"] == nil || next["review_times"] != nil {
			t.Fatalf("inherited timing %v %v", next, err)
		}
	}
}
