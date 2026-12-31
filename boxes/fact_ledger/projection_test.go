package fact_ledger

import (
	"bbx-go/contracts/primitives/jsonstrict"
	"math"
	"os"
	"reflect"
	"testing"
)

func readLedgerFixture(t *testing.T, name string) []any {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	cases := raw.(map[string]any)["cases"].([]any)
	if len(cases) == 0 {
		t.Fatal("missing cases")
	}
	return cases
}

func TestLedgerProjectionContract(t *testing.T) {
	for i, raw := range readLedgerFixture(t, "ledgerprojection") {
		c := raw.(map[string]any)
		got := ToOutboundAllowlistRecord(c["event"].(map[string]any))
		if !reflect.DeepEqual(got, c["want"]) {
			t.Errorf("case %d got %#v, want %#v", i, got, c["want"])
		}
	}
}

func TestRejectedMeasurements(t *testing.T) {
	for _, bad := range []any{math.NaN(), math.Inf(1), math.Inf(-1), float64(1 << 63), -1, true, []string{"invalid"}} {
		m := map[string]any{"elapsed_sec": bad, "input_tokens": bad}
		got := ToOutboundAllowlistRecord(map[string]any{"metrics": m})
		if len(got["metrics"].(map[string]any)) != 0 {
			t.Errorf("leaked invalid measurement: %v", got)
		}
	}
}
