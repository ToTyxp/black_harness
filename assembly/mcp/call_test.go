package mcp

import (
	"context"
	"io"
	"strings"
	"testing"
)

func assertTool(t *testing.T, result object, failed bool, contains string) string {
	t.Helper()
	text := result["content"].([]object)[0]["text"].(string)
	if result["isError"] != failed || !strings.Contains(text, contains) {
		t.Fatalf("got %.300s fail=%v, want %q fail=%t", text, result["isError"], contains, failed)
	}
	return text
}

func TestToolErrors(t *testing.T) {
	b := newBridge(Config{Env: map[string]string{"BBX_RUNTIME_BIN": t.TempDir() + "/missing"}, RecordRejection: func(code string) string { return "record-" + code }}, io.Discard, io.Discard)
	for _, tt := range []struct {
		params object
		want   string
	}{
		{nil, "None"}, {object{"name": true}, "True"}, {object{"name": false}, "False"}, {object{"name": 123}, "123"},
		{object{"name": "bbx_gc"}, "'bbx_gc'"},
		{object{"name": "bbx_wait", "arguments": true}, "must be an object"},
		{object{"name": "bbx_consult", "arguments": object{"prompt_text": "text"}}, "workspace"},
		{object{"name": "bbx_exec"}, "requires repo"},
	} {
		text := assertTool(t, b.call(context.Background(), tt.params), true, tt.want)
		if !strings.Contains(text, "record-INVALID_ARGUMENTS") {
			t.Fatal(text)
		}
	}
	assertTool(t, b.call(context.Background(), object{"name": "bbx_status"}), true, "missing")
	if got := assertTool(t, toolError(object{"ok": false, "error": make(chan int)}), true, ""); got == "" {
		t.Fatal("lost encoding failure")
	}
}

func TestReceiptFidelity(t *testing.T) {
	for _, tt := range []struct {
		code   int
		frame  string
		failed bool
	}{
		{0, "{\"ok\":true}\n", false},
		{0, `{"ok":true,"evidence_incomplete":true}`, true},
		{0, `{"ok":true,"exit_code":17}`, true},
		{0, "{}", true},
		{3, `{"ok":false,"exit_code":3,"detail":"diagnostic"}`, true},
	} {
		if text := assertTool(t, outputResult(tt.code, tt.frame, nil), tt.failed, tt.frame); text != tt.frame {
			t.Fatalf("modified receipt %q", text)
		}
	}
	for _, raw := range []string{"[]", "", `{"ok":true,"ok":true}`, `{"ok":true,"details":NaN}`} {
		assertTool(t, outputResult(0, raw, nil), true, "evidence_incomplete")
	}
	assertTool(t, outputResult(7, "plain error", nil), true, "plain error")
	changed := assertTool(t, outputResult(7, `{"ok":true,"request_id":"wrong"}`, "right"), true, "right")
	if strings.Contains(changed, "wrong") {
		t.Fatal(changed)
	}
	assertTool(t, outputResult(7, `{"ok":true}`, nil), true, "exit_code")
}
