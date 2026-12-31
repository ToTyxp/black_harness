package integration

import (
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"testing"

	"bbx-go/vocab"
)

func TestVocabFrozenWire(t *testing.T) {
	data, err := os.ReadFile("../fixtures/vocab.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Op, Phase, Code, Message string
			Raw                      any
			AllowMain                bool
			ExitCode                 int
			Details                  map[string]any
			Value                    string
			Exit                     int
			Payload                  map[string]any
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing frozen vocabulary contract")
	}
	for i, c := range fixture.Cases {
		t.Run(fmt.Sprintf("%02d-%s", i, c.Op), func(t *testing.T) {
			var result any
			var err error
			switch c.Op {
			case "run":
				result, err = vocab.ParseRunID(c.Raw, c.Phase)
			case "slice":
				result, err = vocab.ParseSliceID(c.Raw, c.Phase)
			case "oid":
				result, err = vocab.ParseCommitOID(c.Raw, c.Phase)
			case "branch":
				result, err = vocab.ParseBranchRef(c.Raw, !c.AllowMain, c.Phase)
			case "ordinary":
				result, err = vocab.ParseOrdinaryBranchRef(c.Raw, c.Phase)
			case "error":
				domain := vocab.NewError(c.Phase, c.Code, c.Message)
				if c.ExitCode != 0 {
					domain.ExitCode = c.ExitCode
				}
				domain.Details = c.Details
				err = domain
			default:
				t.Fatalf("unknown operation %q", c.Op)
			}
			if c.Payload == nil {
				if err != nil || fmt.Sprint(result) != c.Value {
					t.Fatalf("got %v, %v; want %q", result, err, c.Value)
				}
				return
			}
			domain, ok := err.(*vocab.BbxError)
			if !ok || domain.ExitCode != c.Exit || !reflect.DeepEqual(domain.Payload(), c.Payload) {
				t.Fatalf("got %#v, want exit %d payload %#v", err, c.Exit, c.Payload)
			}
		})
	}
}
