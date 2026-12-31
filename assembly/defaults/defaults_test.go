package defaults

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
)

func TestAssemblyDefaults(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/assemblydefaults.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Hook, Confirm, Guard, Shutdown int
			Terminate, Poll                float64
			Config, Log, Runs              string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) != 1 {
		t.Fatal("defaults fixture", err)
	}
	want := fixture.Cases[0]
	budget := MCPTimeouts()
	if HookTimeoutSec != want.Hook || ConfirmTimeoutSec != want.Confirm || CodexGuardTimeoutSec != want.Guard ||
		budget.ShutdownGraceSec != want.Shutdown || budget.ChildTermGraceSec != want.Terminate || budget.IOPollSec != want.Poll ||
		runtimeenv.DefaultConfigDir != want.Config || runtimeenv.DefaultLogDir != want.Log || runtimeenv.RunsHomeSubdir != want.Runs {
		t.Fatalf("unexpected runtime limits %+v or directory defaults, want %+v", budget, want)
	}
}
