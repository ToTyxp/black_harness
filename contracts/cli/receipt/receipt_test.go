package receipt_test

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestReceiptContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/receipt.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Name, Command, Profile, Repeat, Frame, SHA256, Failure string
			Input                                                  json.RawMessage
			Count, Bytes                                           int
		}
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing frozen Python receipt samples")
	}
	for _, tc := range fixture.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			input := tc.Input
			if tc.Count != 0 {
				expanded, err := json.Marshal(strings.Repeat(tc.Repeat, tc.Count))
				if err != nil {
					t.Fatal(err)
				}
				input = bytes.ReplaceAll(input, []byte("#repeat#"), expanded[1:len(expanded)-1])
			}
			record, err := jsonstrict.Decode(input)
			if err != nil {
				t.Fatal(err)
			}
			got, err := receipt.EncodeCLIReceipt(record, tc.Profile, tc.Command)
			if tc.Failure != "" {
				if err == nil || err.Error() != tc.Failure || got != nil {
					t.Fatalf("want %q, got %v (%d bytes)", tc.Failure, err, len(got))
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.HasSuffix(got, []byte("\n")) || bytes.Count(got, []byte("\n")) != 1 {
				t.Fatal("frame must contain exactly one terminal LF")
			}
			if tc.Profile == "mcp" && len(got) > receipt.MCPOutputLimitBytes {
				t.Fatalf("oversize frame: %d", len(got))
			}
			if !json.Valid(got) {
				t.Fatal("invalid JSON frame")
			}
			if tc.SHA256 != "" {
				if digest := fmt.Sprintf("%x", sha256.Sum256(got)); len(got) != tc.Bytes || digest != tc.SHA256 {
					t.Fatalf("got %d bytes %s, want %d bytes %s: %.120s", len(got), digest, tc.Bytes, tc.SHA256, got)
				}
			} else if string(got) != tc.Frame {
				t.Fatalf("got %.1024s, want %s", got, tc.Frame)
			}
		})
	}
}

func TestReceiptFamilies(t *testing.T) {
	specs := receipt.ReceiptSpecs()
	cliOnly := map[string]bool{"gc": true, "recast": true, "lead": true}
	for family, commands := range map[string]string{
		"observe": "status gc", "control": "branch delegate submit abort update-spec recast",
		"delivery": "wait run reverify land-batch merge-branch merge-main", "turn": "review exec consult lead", "error": "error",
	} {
		for _, name := range strings.Fields(commands) {
			spec := specs[name]
			if spec.Family != family || spec.CLIOnly != cliOnly[name] {
				t.Errorf("incorrect receipt for %s: %+v", name, spec)
			}
			delete(specs, name)
		}
	}
	if len(specs) != 0 {
		t.Errorf("unrecognized receipt specs: %v", specs)
	}
}

func TestTypedReceipt(t *testing.T) {
	type state string
	type row struct {
		OK         bool    `json:"ok"`
		State      state   `json:"state"`
		ThreadID   *string `json:"thread_id"`
		Generation int     `json:"generation"`
		Detail     *string `json:"detail"`
		Extra      json.Number
		Ignored    string `json:"-"`
		private    string
	}
	thread := "t"
	payload := &row{OK: false, State: "UNKNOWN", ThreadID: &thread, Generation: 1, Extra: "11223344556677889900", Ignored: "internal", private: "secret"}
	for profile, want := range map[string]string{
		"cli": `{"ok":false,"state":"UNKNOWN","thread_id":"t","generation":1,"detail":null,"Extra":11223344556677889900}`,
		"mcp": `{"state":"UNKNOWN","generation":1,"ok":false,"thread_id":"t"}`,
	} {
		got, err := receipt.EncodeCLIReceipt(payload, profile, "wait")
		if err != nil || string(got) != want+"\n" {
			t.Fatalf("%s: %q, %v", profile, got, err)
		}
	}
}

func TestPreserveAndFilter(t *testing.T) {
	gate := []string{strings.Repeat("x", receipt.MCPOutputLimitBytes)}
	payload := map[string]any{"ok": false, "gate_result": map[string]any{"matched_repo_paths": gate, "reason": "FAILED"}, "violations": []string{}, "private": make(chan struct{})}
	got, err := receipt.EncodeCLIReceipt(payload, "mcp", "review")
	if err != nil || string(got) != `{"ok":false,"violations":[],"gate_result":{"reason":"FAILED"},"truncated":true,"omitted_fields":["gate_result.matched_repo_paths"]}`+"\n" {
		t.Fatalf("%.512s %v", got, err)
	}
	if !reflect.DeepEqual(payload["gate_result"], map[string]any{"matched_repo_paths": gate, "reason": "FAILED"}) {
		t.Fatal("caller record mutated")
	}
	order := jsonstrict.Object{{Key: "summary", Value: "same"}, {Key: "raw_text", Value: "same"}, {Key: "private", Value: map[int]bool{1: true}}}
	got, err = receipt.EncodeCLIReceipt(order, "mcp", "exec")
	if err != nil || string(got) != `{"raw_text":"same"}`+"\n" {
		t.Errorf("duplicate summary: %q %v", got, err)
	}
}

func TestInvalidReceipts(t *testing.T) {
	for _, profile := range []string{"cli", "mcp"} {
		frame, err := receipt.EncodeCLIReceipt(map[string]any{"ok": true, "raw_text": math.NaN()}, profile, "exec")
		var strict *jsonstrict.StrictJSONError
		if !errors.As(err, &strict) || frame != nil {
			t.Errorf("non-finite JSON accepted: %s %v", frame, err)
		}
	}
	bad := map[int]string{1: "invalid"}
	for _, tc := range []struct {
		profile, command string
		input            any
	}{
		{"cli", "status", bad},
		{"cli", "status", map[string]any{"x": bad}},
		{"mcp", "status", map[string]any{"run": map[string]any{"slices": bad}}},
		{"mcp", "status", map[string]any{"run": map[string]any{"slices": map[string]any{"a": bad}}}},
		{"mcp", "status", map[string]any{"branches": []any{bad}}},
		{"mcp", "consult", map[string]any{"raw_text": 1}},
	} {
		out, err := receipt.EncodeCLIReceipt(tc.input, tc.profile, tc.command)
		if err == nil || out != nil {
			t.Errorf("accepted %v: %s", tc, out)
		}
	}
}
