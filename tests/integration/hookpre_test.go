package integration

import (
	"testing"

	"bbx-go/assembly/ledger"
	"bbx-go/assembly/runtimehook"
)

func TestPreToolDenyReceipt(t *testing.T) {
	log := ledger.New(t.TempDir())
	decision, err := runtimehook.HandlePreToolUse(`{"toolCall":{"name":"read"},"rootConversationId":"parent"}`, runtimehook.Runtime{Ledger: log})
	if err != nil || decision["decision"] != "deny" || decision["reason"] != "HOOK_FAIL_CLOSED: Field 'rootConversationId' requires a nonblank 'conversationId'" {
		t.Fatalf("unexpected denial %v %v", decision, err)
	}
	s, err := log.SummarizeRecent("", 1)
	if err != nil || len(s.RecentAnomalies) != 1 || s.RecentAnomalies[0]["anomaly_type"] != "HOOK_FAIL_CLOSED" {
		t.Fatalf("denial not recorded %+v %v", s, err)
	}
}
