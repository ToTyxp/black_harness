package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/ports/runner"
)

func TestRunnerDrainContract(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/codex_runner/defaults", "TestRunnerDefaults")
	data, err := os.ReadFile("../fixtures/runnerdefaults.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Durations []float64 }
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) != 1 || len(f.Cases[0].Durations) < 2 {
		t.Fatalf("missing frozen drain bound: %v", err)
	}
	if expected := f.Cases[0].Durations[1]; runner.DefaultDrainTimeoutSec != expected {
		t.Fatalf("port and runner disagree on drain timeout: %v, %v", runner.DefaultDrainTimeoutSec, expected)
	}
}
