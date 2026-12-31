package cli

import (
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestLimitContract(t *testing.T) {
	digits := strings.Repeat("0", vocab.MaxIntegerDigits-1) + "1"
	if n, err := PositiveLimit("+"+digits, "--max-attempts"); err != nil || *n != 1 {
		t.Fatal(n, err)
	}
	if _, err := PositiveLimit("0"+digits, "--max-attempts"); err == nil {
		t.Fatal("accepted oversized decimal")
	}
	var sample struct {
		Cases []struct {
			Flag, Raw, Code, Error string
			Status                 int
			Value                  *float64
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/clilimits.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &sample); err != nil || len(sample.Cases) != 19 {
		t.Fatal(err)
	}
	for _, tc := range sample.Cases {
		var n *float64
		var err error
		if tc.Flag == "--deadline-ts" {
			n, err = Deadline(tc.Raw)
		} else {
			var m *int
			m, err = PositiveLimit(tc.Raw, tc.Flag)
			if m != nil {
				v := float64(*m)
				n = &v
			}
		}
		if tc.Status == 0 {
			if err != nil || n == nil || tc.Value == nil || *n != *tc.Value {
				t.Fatalf("%s %q: %v, %v", tc.Flag, tc.Raw, n, err)
			}
		} else {
			var failure *vocab.BbxError
			if !errors.As(err, &failure) || failure.ExitCode != tc.Status || failure.Code != tc.Code || failure.Message != tc.Error {
				t.Fatalf("%q: %v", tc.Raw, err)
			}
		}
	}
	if n, e := PositiveLimit(nil, "--max-attempts"); e != nil || n != nil {
		t.Fatal(n, e)
	}
	if n, e := Deadline(nil); e != nil || n != nil {
		t.Fatal(n, e)
	}
}

type budgetCheck struct {
	worktree.WorktreeOccPort
	attempts int
	err      error
}

func (b *budgetCheck) CheckBudget(c worktree.BranchContract, model, effort *string, n int) error {
	if model == nil || *model != "chosen" || effort != nil {
		return errors.New("wrong inputs")
	}
	b.attempts = n
	return b.err
}
func TestRequestedLimitIsValidated(t *testing.T) {
	args := grammar.Namespace{Values: map[string]any{"model": "chosen", "reset": true}}
	if Text(args, "model") != "chosen" || !Flag(args, "reset") || OptionalText(args, "absent") != nil {
		t.Fatal(args)
	}
	n := 3
	contract := worktree.BranchContract{MaxAttempts: &n}
	check := new(budgetCheck)
	rt := &container.RuntimeContainer{OCC: check}
	value, err := AttemptLimit(rt, args, contract, nil, 4)
	if value != 3 || check.attempts != 3 || err != nil {
		t.Fatal(value, err)
	}
	requested := 5
	check.err = errors.New("too many")
	if _, err := AttemptLimit(rt, args, contract, &requested, 4); !errors.Is(err, check.err) || check.attempts != 5 {
		t.Fatal(err)
	}
}
