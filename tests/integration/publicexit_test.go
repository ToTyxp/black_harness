package integration

import (
	"bbx-go/assembly/runtimehook"
	"bbx-go/contracts/primitives/jsonstrict"
	"testing"
)

func TestPublicExitStrictReceipt(t *testing.T) {
	for _, sample := range []struct {
		frame string
		code  int
	}{
		{`{"ok":true,"exit_code":13}`, 13},
		{`{"ok":true,"exit_code":13.0}`, 0},
		{`{"ok":true,"evidence_incomplete":true}`, 1},
	} {
		decoded, err := jsonstrict.Load([]byte(sample.frame), "mcp")
		if err != nil {
			t.Fatal(err)
		}
		if code := runtimehook.PublicReceiptExitCode(decoded.(map[string]any), 0); code != sample.code {
			t.Errorf("input %s: got %d, want %d", sample.frame, code, sample.code)
		}
	}
}
