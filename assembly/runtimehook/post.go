package runtimehook

import (
	"cmp"
	"crypto/sha256"
	"fmt"
	"strings"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
)

type target struct{ command, repo, branch, sha string }

func stringField(m map[string]any, key string) string { s, _ := m[key].(string); return s }

// Host tools accept several command aliases. The first string in wire order
// wins. Reuse the ordered decoder for this one order-sensitive operation.
func hostCommand(raw string) string {
	value, _ := jsonstrict.DecodeOrdered([]byte(raw))
	for _, key := range []string{"toolCall", "args"} {
		obj, _ := value.(jsonstrict.Object)
		value = nil
		for _, f := range obj {
			if f.Key == key {
				value = f.Value
				break
			}
		}
	}
	args, _ := value.(jsonstrict.Object)
	for _, f := range args {
		switch strings.ToLower(f.Key) {
		case "command", "commandline", "command_line":
			if text, ok := f.Value.(string); ok {
				return text
			}
		}
	}
	return ""
}

func postTarget(raw string, p map[string]any, ws string, g guard.SecurityGuardPort) (target, error) {
	call, _ := p["toolCall"].(map[string]any)
	name := stringField(call, "name")
	if name == "" {
		return target{}, nil
	}
	if name == "run_command" {
		command := hostCommand(raw)
		if command == "" {
			return target{}, nil
		}
		match, err := g.ClassifyBBXCommand(command, cmp.Or(stringField(p, "cwd"), ws, "."))
		if err != nil || match == nil {
			return target{}, err
		}
		t := target{command: match.Subcommand, repo: match.RepoPath}
		if t.command == "merge-main" && len(match.Positionals) >= 3 {
			t.branch, t.sha = match.Positionals[1], match.Positionals[2]
		}
		return t, nil
	}
	args, _ := call["args"].(map[string]any)
	command, args, err := mcp.NormalizeHostTool(name, args)
	if err != nil || command == "" {
		return target{}, nil
	}
	if ws == "" {
		ws, err = optString(p, "cwd")
		if err != nil {
			return target{}, nil
		}
	}
	args, err = mcp.BindWorkspace(command, args, ws)
	if err != nil {
		return target{}, nil
	}
	return target{command, stringField(args, "repo"), stringField(args, "branch"), stringField(args, "verified_sha")}, nil
}

func truthy(value any) bool {
	switch v := value.(type) {
	case []any:
		return len(v) > 0
	case map[string]any:
		return len(v) > 0
	}
	return value != nil && value != false && value != "" && value != 0 && value != 0.0
}

func toolOutput(p map[string]any) (any, bool, bool) {
	var raw any
	for _, key := range []string{"toolResult", "output", "result"} {
		if p[key] != nil && p[key] != "" {
			raw = p[key]
			break
		}
	}
	hasOutput := raw != nil
	failed := truthy(p["error"])
	if envelope, ok := raw.(map[string]any); ok {
		failed = failed || truthy(envelope["isError"]) || truthy(envelope["error"])
		raw = envelope["output"]
		if !truthy(raw) {
			raw = envelope["content"]
		}
	}
	if parts, ok := raw.([]any); ok {
		var text []string
		for _, part := range parts {
			item, _ := part.(map[string]any)
			if s, ok := item["text"].(string); ok && item["type"] == "text" {
				text = append(text, s)
			}
		}
		raw = strings.Join(text, "\n")
	}
	return raw, hasOutput, failed
}

func postResult(p map[string]any, dir, session string) (map[string]any, int, bool) {
	raw, present, failed := toolOutput(p)
	result, wrapper := DecodeBBXResultJSON(raw)
	code := 0
	if wrapper != nil {
		code = *wrapper
	}
	if text, ok := raw.(string); result == nil && ok {
		var fileExit *int
		result, fileExit = overflowReceipt(text, dir, session)
		if code == 0 && fileExit != nil {
			code = *fileExit
		}
	}
	if result != nil {
		code = PublicReceiptExitCode(result, code)
	} else if present && code == 0 {
		code = 1
	}
	if failed && code == 0 {
		code = 1
	}
	return result, code, present
}

type evidence struct {
	ok, reuse bool
	exit      int
	ref       string
}

func postEvidence(log ledger.FactLedgerPort, p map[string]any, t target, dir, session string) (evidence, error) {
	data, exit, present := postResult(p, dir, session)
	result := evidence{ok: present && exit == 0, exit: exit}
	if !present && exit == 0 && t.command == "merge-main" && t.repo != "" {
		if key := container.MergeReceiptKey(t.repo, t.branch, t.sha); key != "" {
			found, err := log.HasPreflightEvent(key)
			if err != nil {
				return result, err
			}
			if found {
				return evidence{ok: true, reuse: true, ref: key}, nil
			}
		}
	}
	ref := stringField(data, "preflight_event_id")
	if ref != "" {
		if !result.ok && (truthy(data["truncated"]) || truthy(data["evidence_incomplete"]) || data["ok"] != false) {
			ref = "post_error_" + ref
		}
		result.ref = ref
		reused, err := log.HasPreflightEvent(ref)
		result.reuse = reused
		return result, err
	}
	return result, nil
}

func pointer(log ledger.FactLedgerPort, e ledger.FactEventInput) error {
	sum := sha256.Sum256([]byte(e.Repo))
	key := fmt.Sprintf("sess_ptr_%s_%x", e.ConversationID, sum[:6])
	e.IdempotencyKey = &key
	e.PreflightEventID = nil
	e.MergeTelemetry = nil
	_, err := container.SafeAppendEvent(log, e)
	return err
}

func HandlePostToolUse(raw string, rt Runtime) error {
	p := hookPayload(raw)
	ws, _ := workspace(p, false)
	t, err := postTarget(raw, p, ws, rt.Guard)
	if err != nil || t.command == "" || t.command == "status" || t.command == "help" {
		return err
	}
	t.repo = canonicalExisting(t.repo)
	session := strip(stringField(p, "conversationId"))
	transcript := strip(stringField(p, "transcriptPath"))
	dir := artifactDir(p, session, transcript)
	result, err := postEvidence(rt.Ledger, p, t, dir, session)
	if err != nil {
		return err
	}
	e := ledger.NewFactEventInput("runtime_hook", "post_tool_bbx", 0)
	e.Workspace = canonicalExisting(ws)
	e.Repo = cmp.Or(t.repo, e.Workspace)
	e.ConversationID = session
	e.TranscriptPath = transcript
	e.RawDiag = dir
	if !result.ok {
		e.ExitCode = cmp.Or(result.exit, 1)
		e.IsAnomaly = true
		e.AnomalyType = "TOOL_EXEC_ERROR"
		e.RawDiag = "bbx " + t.command + " failed"
	} else if t.command == "merge-main" {
		e.MergeTelemetry = map[string]any{"subcommand": t.command, "verified_sha": t.sha}
	}
	if strings.HasPrefix(result.ref, "post_error_") {
		e.IdempotencyKey = &result.ref
	} else if result.ref != "" {
		e.PreflightEventID = &result.ref
	}
	valid := container.IsAGYSessionID(session)
	if t.command == "merge-main" && result.ok && t.sha != "" && valid {
		// The merge marker is best effort, like the post-tool observation.
		container.RecordMergeSession(rt.Ledger, e, t.sha)
	}
	if result.reuse {
		if result.ok && e.Repo != "" && transcript != "" && valid {
			return pointer(rt.Ledger, e)
		}
		return nil
	}
	_, err = container.SafeAppendEvent(rt.Ledger, e)
	return err
}
