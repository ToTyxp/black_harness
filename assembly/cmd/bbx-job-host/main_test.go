package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"reflect"
	"strings"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/worktree"
)

type observedCamp struct {
	worktree.WorktreeOccPort
	repo    string
	receipt worktree.SubmitResult
}

func (c *observedCamp) RunCamp(repo string, receipt worktree.SubmitResult) error {
	c.repo, c.receipt = repo, receipt
	return nil
}

func TestJobMainContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/jobmain.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Repo, Authorization string
			Wire                json.RawMessage
			Receipt             worktree.SubmitResult
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	c := fixture.Cases[0]
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	if _, err := io.WriteString(writer, c.Authorization); err != nil {
		t.Fatal(err)
	}
	writer.Close()
	original, args, stdin := buildRuntime, os.Args, os.Stdin
	defer func() { buildRuntime, os.Args, os.Stdin = original, args, stdin }()
	root := t.TempDir()
	received := &observedCamp{}
	buildRuntime = func(container.RuntimeOptions) (*container.RuntimeContainer, error) {
		return &container.RuntimeContainer{OCC: received, RuntimeOptions: container.RuntimeOptions{SnapshotRoot: root, ConfigDir: root, LogDir: root}}, nil
	}
	os.Args = []string{"bbx-job-host", "--", c.Repo, string(c.Wire)}
	os.Stdin = reader
	main()
	if received.repo != c.Repo || !reflect.DeepEqual(received.receipt, c.Receipt) {
		t.Fatalf("handoff: %#v", received)
	}
	buildRuntime = func(container.RuntimeOptions) (*container.RuntimeContainer, error) { return nil, io.ErrUnexpectedEOF }
	if _, err := runtimeForCamp(); err != io.ErrUnexpectedEOF {
		t.Fatal(err)
	}
}

func TestJobMainDiagnostic(t *testing.T) {
	var diag bytes.Buffer
	result := 0
	launch([]string{"relative", "private receipt"}, nil, &diag, func(code int) { result = code })
	if result != 2 || !strings.Contains(diag.String(), "INVALID_ARGUMENTS") || strings.Contains(diag.String(), "private") {
		t.Fatalf("invalid arguments: exit %d, diag %s", result, &diag)
	}
}
