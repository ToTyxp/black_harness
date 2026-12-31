package integration

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
)

// A fixed worker response crosses the strict JSON and batch-edit boundaries.
// Unconfirmed stop must leave the checkout reserved even with valid edits.
func TestRunnerPortWorkerHandoff(t *testing.T) {
	data, err := os.ReadFile("../fixtures/runnerport.json")
	if err != nil {
		t.Fatal(err)
	}
	doc, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	for _, raw := range doc.(map[string]any)["cases"].([]any) {
		c := raw.(map[string]any)
		if c["name"] != "turn" {
			continue
		}
		input := c["input"].(map[string]any)
		edits, err := batchedits.ParseBatchEdits(input["edits"], false)
		if err != nil {
			t.Fatal(err)
		}
		reads, err := batchedits.ParseContextReads(input["reads"], false)
		if err != nil {
			t.Fatal(err)
		}
		result, err := runner.NewTurnResult(runner.TurnResult{
			OK: input["ok"].(bool), ExitCode: input["exit_code"].(int),
			StopUnconfirmed: input["stop_unconfirmed"].(bool), CanRetrySalvage: input["can_retry_salvage"].(bool),
			Edits: edits, Reads: reads,
		})
		if err != nil {
			t.Fatal(err)
		}
		wire, err := json.Marshal(result)
		if err != nil {
			t.Fatal(err)
		}
		output, err := jsonstrict.Decode(wire)
		if err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(output, c["output"]) || result.CanReleaseCheckout() {
			t.Fatalf("unconfirmed stop diverged from worker contract: %s", wire)
		}
		return
	}
	t.Fatal("missing frozen worker case")
}
