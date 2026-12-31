package integration

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"reflect"
	"testing"

	"bbx-go/assembly/jobhost"
	"bbx-go/contracts/ports/worktree"
)

type observedCamp struct {
	worktree.WorktreeOccPort
	repo    string
	receipt worktree.SubmitResult
}

func (c *observedCamp) RunCamp(repo string, receipt worktree.SubmitResult) error {
	c.repo = repo
	c.receipt = receipt
	return nil
}

func TestJobHostRestoresOriginalBatch(t *testing.T) {
	data, err := os.ReadFile("../fixtures/jobhost.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases               []struct{ Receipt worktree.SubmitResult }
		ArgvReceipt         json.RawMessage
		Authorization, Repo string
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	if _, err := io.WriteString(writer, f.Authorization); err != nil {
		t.Fatal(err)
	}
	writer.Close()
	camp := &observedCamp{}
	build := func() (jobhost.Runtime, error) {
		return jobhost.Runtime{OCC: camp, OpenWriter: func(string, string) (*os.File, error) { return nil, nil }}, nil
	}
	var diag bytes.Buffer
	result := jobhost.Main([]string{"--", f.Repo, string(f.ArgvReceipt)}, reader, &diag, build)
	if result != 0 || diag.Len() != 0 || camp.repo != f.Repo || !reflect.DeepEqual(camp.receipt, f.Cases[1].Receipt) {
		t.Fatalf("IPC mismatch: %d %s %#v", result, &diag, camp)
	}
}
