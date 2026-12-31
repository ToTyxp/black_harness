package container

import (
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
	"crypto/sha256"
	"fmt"
	"strings"
)

// RecordHookVerdict returns the same reason written to local evidence, without
// recording tool arguments.
func RecordHookVerdict(log ledger.FactLedgerPort, req guard.HostToolRequest, verdict guard.GuardVerdict, provider, fallback string) (string, error) {
	reason := verdict.Reason
	if reason == "" {
		reason = fallback
	}
	if verdict.Rule != "" {
		reason = "[" + verdict.Rule + "] " + reason
	}
	e := ledger.NewFactEventInput("runtime_hook", "pre_tool_"+string(verdict.Action), 0)
	e.Provider = &provider
	if verdict.Action == "deny" {
		e.ExitCode = 1
		e.IsAnomaly = true
		e.AnomalyType = "SUBAGENT_GUARD_DENY"
	}
	e.Workspace = req.Workspace
	e.Repo = req.Workspace
	e.ConversationID = req.ConversationID
	e.TranscriptPath = req.TranscriptPath
	e.RawDiag = "[" + req.ToolName + "] " + reason
	_, err := SafeAppendEvent(log, e)
	return reason, err
}

// MergeReceiptKey identifies a landing by canonical repo, feature ref and commit.
func MergeReceiptKey(repo, branch, verifiedSHA string) string {
	ref, err := vocab.ParseBranchRef(branch, true, "vocab")
	if err != nil {
		return ""
	}
	if !strings.Contains(branch, "/") {
		ref, err = vocab.ParseBranchRef("feat/"+branch, true, "vocab")
	}
	if err != nil || !strings.HasPrefix(string(ref), vocab.HeadsPrefix+"feat/") {
		return ""
	}
	oid, err := vocab.ParseCommitOID(verifiedSHA, "vocab")
	if err != nil {
		return ""
	}
	hash := sha256.Sum256([]byte(repo + "\x00" + string(ref) + "\x00" + string(oid)))
	return fmt.Sprintf("merge_cli_%x", hash)
}

func RecordMergeSession(log ledger.FactLedgerPort, event ledger.FactEventInput, verifiedSHA string) error {
	runes := []rune(verifiedSHA)
	key := "merge_sess_" + event.ConversationID + "_" + strings.ToLower(string(runes[:min(12, len(runes))]))
	event.Action = "merge_main"
	event.IdempotencyKey = &key
	event.PreflightEventID = nil
	_, err := SafeAppendEvent(log, event)
	return err
}
