package integration

import (
	"os"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestCLIPlanSessionHandoff(t *testing.T) {
	root := runtimeenv.ResolvePath(t.TempDir())
	t.Setenv("HOME", root)
	expected := root + "/.gemini/antigravity/brain/Plan_1"
	if err := os.MkdirAll(expected, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(expected+"/plan.md", []byte("test plan"), 0600); err != nil {
		t.Fatal(err)
	}
	plan, err := cli.SourceFile(expected+"/plan.md", "--plan", "review")
	if err != nil {
		t.Fatal(err)
	}
	got, err := cli.SessionFromPlan(&plan, nil)
	if err != nil || got == nil || *got != expected || container.FindAGYSession("Plan_1") != expected {
		t.Fatalf("plan %q, session %v, error %v", plan, got, err)
	}
}
