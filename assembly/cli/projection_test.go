package cli

import (
	"encoding/json"
	"math"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestCLIProjectionContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/cli_projection.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct{ Stats json.RawMessage }
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) != 2 {
		t.Fatal("missing original projections")
	}
	for i, rows := range [][]map[string]any{{}, {{"id": 9007199254740993, "optional": nil, "empty": []string{}}}} {
		stats := ledger.NewLedgerStatsSummary(3, 1)
		stats.RecentAnomalies = rows
		want, err := jsonstrict.Decode(fixture.Cases[i].Stats)
		if err != nil {
			t.Fatal(err)
		}
		got, err := AsDict(stats)
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("projected %v err=%v want %v", got, err, want)
		}
	}
}

func TestProjectionBoundary(t *testing.T) {
	row := struct {
		Absent []string `json:"absent"`
		Empty  []string `json:"empty"`
	}{Empty: []string{}}
	got, err := AsDict(row)
	if err != nil || len(got) != 2 || got["absent"] != nil || !reflect.DeepEqual(got["empty"], []any{}) {
		t.Fatalf("list semantics: %v %v", got, err)
	}
	for _, v := range []any{nil, []int{1}, map[string]any{"bad": math.Inf(1)}, json.RawMessage(`{"x":1,"x":2}`)} {
		if _, err := AsDict(v); err == nil {
			t.Errorf("accepted invalid object %v", v)
		}
	}
}
