package integration

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/assembly/lead"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestRelayFrozenDispatch(t *testing.T) {
	raw, err := os.ReadFile("../fixtures/agyrelay.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Gate    string
			Protect []string
			Exit    int
			Payload map[string]any
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatalf("dispatch fixture: %v", err)
	}
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	port := lead.New(dir)
	for _, c := range f.Cases {
		b := snapshot.BranchInstanceSnapshot{TargetRef: "refs/heads/feat/a", InstanceID: "instance", ContractVersion: 2, Coordinator: "codex",
			Contract: snapshot.BranchContract{Gate: c.Gate, Protect: c.Protect}}
		_, err := port.Dispatch(dir, b, "flash", nil, nil, nil)
		failure, ok := err.(*vocab.BbxError)
		if !ok || failure.ExitCode != c.Exit || !reflect.DeepEqual(failure.Payload(), c.Payload) {
			t.Fatalf("got %#v, want %#v", err, c)
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "leads")); !os.IsNotExist(err) {
		t.Fatalf("preflight created state: %v", err)
	}
}
