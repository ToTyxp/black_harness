package snapshot

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func TestBranchLimitWirePrecision(t *testing.T) {
	for _, digits := range []string{
		"9223372036854775808", "9223372036854775809", "18446744073709551616",
		"1" + strings.Repeat("0", 309), strings.Repeat("9", vocab.MaxIntegerDigits),
	} {
		var contract BranchContract
		payload := []byte(`{"max_attempts":` + digits + `,"max_parallel":` + digits + `}`)
		if err := json.Unmarshal(payload, &contract); err != nil {
			t.Fatal(err)
		}
		if !contract.Configured() || contract.MaxAttempts == nil || contract.MaxParallel == nil ||
			contract.MaxAttempts.String() != digits || contract.MaxParallel.String() != digits {
			t.Fatalf("lost %d-digit branch limit", len(digits))
		}
		wire, err := json.Marshal(contract)
		if err != nil {
			t.Fatal(err)
		}
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(wire, &fields); err != nil {
			t.Fatal(err)
		}
		if string(fields["max_attempts"]) != digits || string(fields["max_parallel"]) != digits {
			t.Fatalf("limits were rounded or quoted: %s", wire)
		}
	}
}

func TestBranchSnapshotContract(t *testing.T) {
	data, err := os.ReadFile("../../../../tests/fixtures/branchsnapshot.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Coordinators []string
		Instance     BranchInstanceSnapshot
		Cases        []struct {
			Contract   BranchContract
			Configured bool
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if got := NewBranchInstanceSnapshot("refs/heads/demo", "inst"); !reflect.DeepEqual(got, fixture.Instance) {
		t.Fatalf("initial snapshot %+v, want %+v", got, fixture.Instance)
	}
	coordinators := BranchCoordinators()
	if !slices.Equal(coordinators, fixture.Coordinators) {
		t.Fatalf("coordinators %v, want %v", coordinators, fixture.Coordinators)
	}
	coordinators[0] = "changed"
	if !slices.Equal(BranchCoordinators(), fixture.Coordinators) {
		t.Fatal("coordinator policy leaked mutable state")
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("missing frozen branch contract cases")
	}
	for _, sample := range fixture.Cases {
		if got := sample.Contract.Configured(); got != sample.Configured {
			t.Errorf("%+v configured = %v, want %v", sample.Contract, got, sample.Configured)
		}
	}
}

func TestConfiguredOptions(t *testing.T) {
	value := " "
	for _, contract := range []BranchContract{
		{Plan: &value}, {Gate: value}, {Protect: []string{"docs"}},
		{AgySessionDir: &value}, {FrozenModel: &value}, {MaxEffort: &value}, {DelegationID: &value},
	} {
		if !contract.Configured() {
			t.Errorf("configured option was ignored: %+v", contract)
		}
	}
}
