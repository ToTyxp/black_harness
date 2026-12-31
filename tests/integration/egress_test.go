package integration

import (
	"bufio"
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/assembly/egress"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func TestEgressSavedOutput(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "reports", "answer.txt")
	const text = "答复\n完整结果"
	if err := egress.WriteOutputFile(path, text, "exec"); err != nil {
		t.Fatal(err)
	}
	input := map[string]any{"ok": true, "out": path, "raw_text": text, "summary": text}
	for _, profile := range []string{"mcp", "cli"} {
		var b bytes.Buffer
		sent, err := egress.EmitCLIReceipt(bufio.NewWriter(&b), input, profile, "exec", 0)
		if err != nil || !sent {
			t.Fatalf("failed to send %s: %v", profile, err)
		}
		value, err := jsonstrict.Decode(b.Bytes())
		if err != nil {
			t.Fatal(err)
		}
		row := value.(map[string]any)
		if row["out"] != path || row["ok"] != true {
			t.Fatal("lost saved-output identity")
		}
		if profile == "mcp" && len(row) != 2 {
			t.Fatal("MCP repeated saved body")
		}
		if profile == "cli" && (row["raw_text"] != text || row["summary"] != text) {
			t.Fatal("CLI omitted full body")
		}
	}
	link := filepath.Join(dir, "export")
	if err := os.Symlink(path, link); err != nil {
		t.Fatal(err)
	}
	err := egress.WriteOutputFile(link, "must not replace", "review")
	var issue *vocab.BbxError
	if !errors.As(err, &issue) || issue.Code != "OUTPUT_WRITE_FAILED" || issue.Phase != "review" {
		t.Fatalf("missing review failure: %v", err)
	}
	if actual, err := os.Readlink(link); err != nil || actual != path {
		t.Fatal("changed export link")
	}
	if got, err := os.ReadFile(path); err != nil || string(got) != text {
		t.Fatal("changed the target of an export link")
	}
}
