package integration

import (
	"bbx-go/assembly/ledger"
	"bbx-go/assembly/runtimehook"
	"bytes"
	"strings"
	"testing"
)

func TestHookDispatchEgress(t *testing.T) {
	rt := runtimehook.Runtime{Ledger: ledger.New(t.TempDir())}
	build := func() (runtimehook.Runtime, error) { return rt, nil }
	var out bytes.Buffer
	for _, event := range []string{"Stop", "PostToolUse", "PreToolUse"} {
		if err := runtimehook.Run([]string{"--event", event}, strings.NewReader(""), &out, build); err != nil {
			t.Fatal(err)
		}
	}
	if out.String() != `{"decision": "deny", "reason": "HOOK_FAIL_CLOSED: Empty PreToolUse stdin"}`+"\n" {
		t.Fatalf("unexpected hook frame %q", out.String())
	}
	stats, err := rt.Ledger.SummarizeRecent("", 1)
	if err != nil || stats.TotalEvents != 1 || stats.AnomalyCount != 1 {
		t.Fatalf("unexpected ledger %+v %v", stats, err)
	}
}
