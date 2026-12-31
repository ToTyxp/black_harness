package receipt_test

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func ipcObject(t *testing.T, raw []byte) map[string]any {
	t.Helper()
	item, err := jsonstrict.Decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	return item.(map[string]any)
}

func TestReceiptIPCContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/receipt_ipc.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Name, CLI, MCP, Error string
			Input, Compact        json.RawMessage
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing Python IPC samples")
	}
	for _, tc := range fixture.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			input := ipcObject(t, tc.Input)
			result, err := receipt.RestoreSubmitResult(input)
			if !reflect.DeepEqual(input, ipcObject(t, tc.Input)) {
				t.Fatal("restore mutated IPC input")
			}
			if tc.Error != "" {
				if err == nil || err.Error() != tc.Error || !reflect.DeepEqual(result, worktree.SubmitResult{}) {
					t.Fatalf("want zero result and %q, got %+v / %v", tc.Error, result, err)
				}
				if tc.Error == "INVALID_JOB_RECEIPT" {
					var issue *vocab.BbxError
					if !errors.As(err, &issue) || issue.Phase != "submit" || issue.Code != tc.Error {
						t.Fatalf("missing submit domain error: %v", err)
					}
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			compact, err := receipt.CompactSubmitResult(result)
			if err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(compact, ipcObject(t, tc.Compact)) {
				t.Fatalf("compact record differs from Python: %#v", compact)
			}
			for profile, want := range map[string]string{"cli": tc.CLI, "mcp": tc.MCP} {
				frame, err := receipt.EncodeCLIReceipt(result, profile, "submit")
				if err != nil || string(frame) != want {
					t.Fatalf("%s: got %s, want %s, error %v", profile, frame, want, err)
				}
			}
			again, err := receipt.RestoreSubmitResult(compact)
			if err != nil || !reflect.DeepEqual(again, result) {
				t.Fatalf("invalid paired receipt: %v", err)
			}
		})
	}
}

func TestRejectMalformedTicket(t *testing.T) {
	invalid := worktree.SubmitResult{}
	if result, err := receipt.CompactSubmitResult(invalid); result != nil || err == nil {
		t.Fatalf("accepted empty result: %v", result)
	}
	if _, err := receipt.RestoreSubmitResult(map[string]any{}); err == nil || err.Error() != "Invalid ticket defaults" {
		t.Fatalf("missing ticket_defaults: %v", err)
	}
	for _, ticket := range []map[string]any{
		{},
		{"binding": map[string]any{}, "extra": 1},
		{"binding": map[string]any{"extra": 1}},
		{"binding": map[string]any{"pool_instance_id": true}},
		{"binding": map[string]any{"turn_id": false}},
	} {
		_, err := receipt.RestoreSubmitResult(map[string]any{"ticket_defaults": map[string]any{}, "tickets": []any{ticket}})
		if err == nil || err.Error() != "INVALID_JOB_RECEIPT" {
			t.Errorf("malformed ticket: %v => %v", ticket, err)
		}
	}
}
