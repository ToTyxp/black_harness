package integration

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestBranchSnapshotWire(t *testing.T) {
	ref, err := vocab.ParseBranchRef("refs/heads/demo", true, "branch")
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile("../fixtures/branchsnapshot.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct{ Instance map[string]any }
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(snapshot.NewBranchInstanceSnapshot(ref, "inst"))
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err := json.Unmarshal(encoded, &got); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, fixture.Instance) {
		t.Fatalf("wire snapshot %s, want %v", encoded, fixture.Instance)
	}
}
