package integration

import (
	"bytes"
	"testing"

	"bbx-go/assembly/egress"
	"bbx-go/assembly/runtimehook"
)

func TestHostProgressReceipt(t *testing.T) {
	var body bytes.Buffer
	body.WriteString("Command exited with code 0.\r\nCommand output:\r\nprogress\n")
	if err := egress.EmitHookJSON(&body, map[string]any{"ok": true, "detail": "通过"}, true); err != nil {
		t.Fatal(err)
	}
	obj, code := runtimehook.DecodeBBXResultJSON(body.String())
	if code == nil || *code != 0 || obj["detail"] != "通过" || runtimehook.PublicReceiptExitCode(obj, *code) != 0 {
		t.Fatalf("receipt %v code %v", obj, code)
	}
	body.WriteString("interrupted")
	obj, _ = runtimehook.DecodeBBXResultJSON(body.String())
	if obj != nil {
		t.Fatal("reused earlier result after bad final line")
	}
}
