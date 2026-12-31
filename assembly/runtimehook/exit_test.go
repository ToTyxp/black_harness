package runtimehook_test

import (
	"os"
	"testing"

	"bbx-go/assembly/runtimehook"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestPublicExitContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/publicexit.json")
	if err != nil {
		t.Fatal(err)
	}
	fixture, err := jsonstrict.Decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range fixture.(map[string]any)["cases"].([]any) {
		c := entry.(map[string]any)
		got := runtimehook.PublicReceiptExitCode(c["receipt"].(map[string]any), c["process_exit"].(int))
		if got != c["result"] {
			t.Errorf("receipt %v, process %v: got %d, want %v", c["receipt"], c["process_exit"], got, c["result"])
		}
	}
}
