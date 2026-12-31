package integration

import (
	"os"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestCodexReceiptHandoff(t *testing.T) {
	data, err := os.ReadFile("../fixtures/codexcodec.json")
	if err != nil {
		t.Fatal(err)
	}
	ref, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	type dict = map[string]any
	var completed, read bool
	for _, row := range ref.(dict)["cases"].([]any) {
		expectation := row.(dict)["expect"].(dict)
		switch expectation["worker_state"] {
		case "completed":
			edits, err := batchedits.ParseBatchEdits(expectation["edits"], false)
			if err != nil {
				t.Fatal(err)
			}
			snap, err := batchedits.ApplyBatchEdits(map[string][]byte{}, edits)
			if err != nil || string(snap["a.txt"]) != "text" {
				t.Fatalf("write handoff %v: %v", snap, err)
			}
			completed = true
		case "need_context":
			reads, err := batchedits.ParseContextReads(expectation["reads"], false)
			if err != nil || len(reads) != 1 || reads[0].Path != "f" {
				t.Fatalf("read handoff %v: %v", reads, err)
			}
			read = true
		}
	}
	if !read || !completed || runner.WorkerReceiptSchema()["additionalProperties"] != false {
		t.Fatal("incomplete receipt boundary")
	}
}
