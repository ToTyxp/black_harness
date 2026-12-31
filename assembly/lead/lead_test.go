package lead_test

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/assembly/lead"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestLeadBindingContract(t *testing.T) {
	dir := t.TempDir()
	port := lead.New(dir)
	out, err := port.GC(false, nil, nil)
	if err != nil || !reflect.DeepEqual(out, map[string]any{"applied": false, "bindings": []string{}}) {
		t.Fatalf("missing workspace: %v %v", out, err)
	}
	if err := os.Mkdir(filepath.Join(dir, "leads"), 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := port.GC(true, []string{"x"}, nil); err == nil || err.Error() != "Invalid sealed binding key" {
		t.Fatalf("wrong configuration directory: %v", err)
	}
}

func TestLeadCancellationIsPerInvocation(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	branch := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/child", "inst_cancel")
	branch.Coordinator = "codex"
	branch.Contract.Gate = "git status"
	done := make(chan struct{})
	close(done)
	call := lead.NewWithDone(dir, done)
	if _, err := call.Dispatch(dir, branch, "flash", nil, nil, nil); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled dispatch: %v", err)
	}
	var failure *vocab.BbxError
	if _, err := lead.New(dir).Dispatch(dir, branch, "flash", nil, nil, nil); !errors.As(err, &failure) || failure.Code != "AGY_UNAVAILABLE" {
		t.Fatalf("cancellation leaked: %v", err)
	}
}
