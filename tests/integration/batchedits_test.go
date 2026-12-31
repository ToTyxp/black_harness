package integration

import (
	"testing"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/pathrules"
)

func TestBatchEditsPathRules(t *testing.T) {
	source, err := pathrules.RepoPath("doc/é.txt")
	if err != nil {
		t.Fatal(err)
	}
	dest := "doc/E\u0301.TXT"
	if pathrules.Fold(source) != pathrules.Fold(dest) {
		t.Fatalf("expected the same ownership key for %s and %s", source, dest)
	}
	_, err = batchedits.ParseBatchEdits([]any{map[string]any{"op": "rename", "path": dest, "from_path": source}}, false)
	if err == nil || err.Error() != "rename requires a distinct from_path" {
		t.Fatalf("expected folded rename rejection, got %v", err)
	}
	if !pathrules.IsMetadataPath(".Git/HEAD") {
		t.Fatal("expected metadata classification")
	}
	if _, err = batchedits.ParseContextRef(".Git/HEAD"); err == nil || err.Error() != "Invalid file path: '.Git/HEAD'" {
		t.Fatalf("expected metadata rejection, got %v", err)
	}
	ref, err := batchedits.ParseContextRef(source + ":2-2")
	if err != nil {
		t.Fatal(err)
	}
	replacement := "edited"
	result, err := batchedits.ApplyBatchEdits(map[string][]byte{source: []byte("first\r\nsecond\r\n")},
		[]batchedits.BatchEdit{{Path: ref.Path, Op: "edit", StartLine: ref.StartLine, EndLine: ref.EndLine, New: &replacement}})
	if err != nil || string(result[source]) != "first\r\nedited\r\n" {
		t.Fatalf("expected literal line edit with CRLF, got %q, %v", result, err)
	}
}
