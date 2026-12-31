package integration

import (
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
	"slices"
	"testing"
)

func TestLedgerProjectionInputs(t *testing.T) {
	data, err := jsonstrict.Decode([]byte(`{"component":"codex_runner","action":"turn_failed","anomaly_type":"TURN_TIMEOUT","effort":"xhigh","last_tool_kind":"commandExecution","tier":"fast"}`))
	if err != nil {
		t.Fatal(err)
	}
	input := data.(map[string]any)
	p := modelpolicy.Default()
	if !ledger.IsValidComponent(input["component"].(string)) || !ledger.IsValidAction(input["action"].(string)) ||
		!ledger.IsValidAnomalyType(input["anomaly_type"].(string)) || !slices.Contains(p.ReasoningEfforts, input["effort"].(string)) ||
		!slices.Contains(runner.ValidToolKinds(), input["last_tool_kind"].(string)) || !slices.Contains(p.ServiceTiers, input["tier"].(string)) {
		t.Fatalf("ledger input no longer recognized: %v", input)
	}
	if ledger.IsValidComponent("/tmp/source") || ledger.IsValidAction("unregistered") || ledger.IsValidAnomalyType("private") {
		t.Fatal("unregistered input escaped the public vocabulary")
	}
}
