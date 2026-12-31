package integration

import (
	"bytes"
	"strings"
	"testing"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestReceiptStrictFrames(t *testing.T) {
	body := "首" + strings.Repeat("三\x00", receipt.MCPOutputLimitBytes/4) + "尾"
	payload := map[string]any{"ok": true, "raw_text": body, "session_id": "resume", "metrics": 42}
	for _, profile := range []string{"mcp", "cli"} {
		frame, err := receipt.EncodeCLIReceipt(payload, profile, "exec")
		if err != nil {
			t.Fatal(err)
		}
		if bytes.Count(frame, []byte("\n")) != 1 || frame[len(frame)-1] != '\n' {
			t.Fatalf("%s: missing single frame delimiter", profile)
		}
		value, err := jsonstrict.Decode(frame)
		if err != nil {
			t.Fatal(err)
		}
		record := value.(map[string]any)
		if record["session_id"] != "resume" {
			t.Fatalf("%s: session identity lost", profile)
		}
		if profile == "cli" {
			if record["raw_text"] != body || record["metrics"] != 42 || record["ok"] != true {
				t.Fatal("CLI failed to retain full result")
			}
			continue
		}
		if len(frame) > receipt.MCPOutputLimitBytes || record["ok"] != false || record["truncated"] != true || record["evidence_incomplete"] != true || record["metrics"] != nil {
			t.Fatal("oversized unsaved exec was treated as complete or exposed internal fields")
		}
		preview, _ := record["raw_preview"].(string)
		if len(preview) > receipt.MCPPreviewBytes || !strings.HasPrefix(preview, "首") || !strings.HasSuffix(preview, "尾") || !strings.Contains(preview, "elided") {
			t.Fatal("head/tail evidence missing from MCP preview")
		}
	}
}
