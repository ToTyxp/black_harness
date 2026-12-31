package runtimehook

import (
	"bbx-go/assembly/container"
	"bbx-go/boxes/fact_ledger"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

var planSlash = regexp.MustCompile(`(^|[\s\x0b\x1c-\x1f\x{85}\p{Z}])/(grill-me|plan|bbx-plan-max)($|[^\p{L}\p{N}_])`)

func hookPayload(raw string) map[string]any {
	value, err := jsonstrict.Load([]byte(raw), "hook")
	if err != nil {
		return nil
	}
	payload, _ := value.(map[string]any)
	return payload
}

func artifactDir(payload map[string]any, conversation, transcript string) string {
	if explicit, ok := payload["artifactDirectoryPath"].(string); ok && strip(explicit) != "" {
		return strip(explicit)
	}
	logs := filepath.Dir(transcript)
	generated := filepath.Dir(logs)
	if filepath.Base(logs) == "logs" && filepath.Base(generated) == ".system_generated" && filepath.Dir(generated) != "." {
		return filepath.Dir(generated)
	}
	if container.IsAGYSessionID(conversation) {
		return container.FindAGYSession(conversation)
	}
	return ""
}

func hasPlanArtifact(dir string) bool {
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() {
		return false
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return false
	}
	for _, entry := range entries {
		name := strings.ToLower(entry.Name())
		if strings.HasSuffix(name, ".md") && name != "walkthrough.md" && name != "task.md" && entry.Type().IsRegular() {
			return true
		}
	}
	return false
}

func meterError(err error) string {
	switch {
	case os.IsNotExist(err):
		return "FileNotFoundError"
	case os.IsPermission(err):
		return "PermissionError"
	}
	return "OSError"
}

func recordUsage(log ledger.FactLedgerPort, session ledger.FactEventInput) {
	warn := func(detail string) {
		warning := session
		provider := "agy"
		warning.Provider = &provider
		warning.ExitCode = 1
		warning.IsAnomaly = true
		warning.AnomalyType = "TOOL_EXEC_ERROR"
		warning.RawDiag = "agy_meter " + detail
		container.SafeAppendEvent(log, warning)
	}
	corrupt := 0
	var events []ledger.FactEventInput
	for event, err := range fact_ledger.IterAGYEvents(session.TranscriptPath, session.ConversationID, session.Workspace, func(n int) { corrupt += n }) {
		if err != nil {
			warn("failed: " + meterError(err))
			return
		}
		events = append(events, event)
	}
	if len(events) > 0 && len(container.SafeAppendEvents(log, events)) == 0 {
		warn("batch append failed")
	}
	if corrupt > 0 {
		warn(fmt.Sprintf("corrupt_records=%d", corrupt))
	}
}

// HandleStop records usage first. A plan pointer needs both a workspace and
// evidence of a plan and has its own idempotency key.
func HandleStop(raw string, rt Runtime) error {
	p := hookPayload(raw)
	if p == nil {
		return nil
	}
	conversation, err := optString(p, "conversationId")
	conversation = strip(conversation)
	if err != nil || !container.IsAGYSessionID(conversation) {
		return err
	}
	transcript, err := optString(p, "transcriptPath")
	transcript = strip(transcript)
	if err != nil || transcript == "" {
		return err
	}
	ws, _ := workspace(p, false)
	if ws == "" {
		cwd, _ := p["cwd"].(string)
		ws = strip(cwd)
	}
	event := ledger.NewFactEventInput("runtime_hook", "stop_check", 0)
	event.Workspace = canonicalExisting(ws)
	event.Repo = event.Workspace
	event.ConversationID = conversation
	event.TranscriptPath = transcript
	switch filepath.Base(transcript) {
	case "transcript.jsonl", "transcript_full.jsonl":
		recordUsage(rt.Ledger, event)
	}
	if event.Workspace == "" {
		return nil
	}
	input, _ := p["lastUserInput"].(string)
	dir := artifactDir(p, conversation, transcript)
	if !planSlash.MatchString(input) && !hasPlanArtifact(dir) {
		return nil
	}
	key := "plan_sess_" + conversation
	event.IdempotencyKey = &key
	event.RawDiag = dir
	_, err = container.SafeAppendEvent(rt.Ledger, event)
	return err
}
