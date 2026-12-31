package integration

import (
	"bbx-go/assembly/cli"
	"bbx-go/contracts/cli/grammar"
	"testing"
)

func TestBranchNumericInputs(t *testing.T) {
	parsed, err := grammar.Parse([]string{"bbx", "branch", ".", "--branch", "feature", "--gate", "go test ./...", "--goal", "one", "--max-attempts", "2", "--deadline-ts", "1e3", "--reset"})
	if err != nil {
		t.Fatal(err)
	}
	args, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	attempts, err := cli.PositiveLimit(args.Values["max_attempts"], "--max-attempts")
	if err != nil || attempts == nil || *attempts != 2 {
		t.Fatal(attempts, err)
	}
	d, err := cli.Deadline(args.Values["deadline_ts"])
	if err != nil || d == nil || *d != 1000 || cli.OptionalText(args, "base") != nil || !cli.Flag(args, "reset") || cli.Text(args, "goal") != "one" {
		t.Fatal(args, err)
	}
}
