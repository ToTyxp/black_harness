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
	if n, err := PositiveLimit("+"+digits, "--max-attempts"); err != nil || *n != vocab.IntegerOf(1) {
		t.Fatal(n, err)
	}
	if _, err := PositiveLimit("0"+digits, "--max-attempts"); err == nil {
		t.Fatal("accepted oversized decimal")
	}
	var sample struct {
		Cases []struct {
			Flag, Raw, Code, Error string
			Status                 int
			Value                  *json.Number
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/clilimits.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &sample); err != nil || len(sample.Cases) != 35 {
		t.Fatal(err)
	}
	for _, tc := range sample.Cases {
		var err error
		if tc.Flag == "--deadline-ts" {
			var n *float64
			n, err = Deadline(tc.Raw)
			if tc.Status == 0 {
				if tc.Value == nil {
					t.Fatalf("missing deadline for %q", tc.Raw)
				}
				want, parseErr := tc.Value.Float64()
				if err != nil || parseErr != nil || n == nil || *n != want {
					t.Fatalf("%s %q: got %v / %v, want %v", tc.Flag, tc.Raw, n, err, tc.Value)
				}
			}
		} else {
			var n *vocab.Integer
			n, err = PositiveLimit(tc.Raw, tc.Flag)
			if tc.Status == 0 && (err != nil || n == nil || tc.Value == nil || n.String() != tc.Value.String()) {
				t.Fatalf("%s %q: got %v / %v, want %v", tc.Flag, tc.Raw, n, err, tc.Value)
			}
		}
		if tc.Status != 0 {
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

func TestUnboundedLimitsAtCommandBoundary(t *testing.T) {
	const attempts = "9223372036854775809"
	const parallel = "18446744073709551616"
	p := new(branchPorts)
	row, code, err := HandleBranch(p.runtime(), branchArgs(t, "--goal", "exact limits", "--max-attempts", "+000"+attempts, "--max-parallel", parallel))
	if err != nil || code != 0 {
		t.Fatalf("branch %d: %v", code, err)
	}
	contract, ok := row["contract"].(map[string]any)
	if !ok || contract["max_attempts"] != json.Number(attempts) || contract["max_parallel"] != json.Number(parallel) {
		t.Fatalf("lossy branch receipt: %v", row)
	}
	port := &sliceExecution{contract: contract, result: sliceRecord{"ok": true}}
	args := sliceArgs(t, "run", "--max-attempts", attempts)
	_, code, err = HandleRun(&container.RuntimeContainer{OCC: port}, args)
	if err != nil || code != 0 || port.budget.MaxAttempts == nil || port.budget.MaxParallel == nil || port.options.MaxAttempts == nil ||
		port.budget.MaxAttempts.String() != attempts || port.budget.MaxParallel.String() != parallel || port.attempts.String() != attempts ||
		port.attempts != *port.options.MaxAttempts {
		t.Fatalf("run handoff: %d %v, budget %+v, attempts %v", code, err, port.budget, port.attempts)
	}
}

type budgetCheck struct {
	worktree.WorktreeOccPort
	attempts vocab.Integer
	err      error
}

func (b *budgetCheck) CheckBudget(c worktree.BranchContract, model, effort *string, n vocab.Integer) error {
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
	n := vocab.IntegerOf(3)
	contract := worktree.BranchContract{MaxAttempts: &n}
	check := new(budgetCheck)
	rt := &container.RuntimeContainer{OCC: check}
	value, err := AttemptLimit(rt, args, contract, nil, 4)
	if value != n || check.attempts != n || err != nil {
		t.Fatal(value, err)
	}
	requested := vocab.IntegerOf(5)
	check.err = errors.New("too many")
	if _, err := AttemptLimit(rt, args, contract, &requested, 4); !errors.Is(err, check.err) || check.attempts != requested {
		t.Fatal(err)
	}
}
