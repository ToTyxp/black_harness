package runtimehook

import (
	"cmp"
	"errors"
	"fmt"
	"path/filepath"
	"reflect"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
)

// Runtime binds only the three capabilities used by the host hooks.
type Runtime struct {
	Ledger        ledger.FactLedgerPort
	Guard         guard.SecurityGuardPort
	BranchBinding guard.BranchBindingLookup
}

func optString(p map[string]any, key string) (string, error) {
	text, ok := p[key].(string)
	if !ok && p[key] != nil {
		return "", fmt.Errorf("Field '%s' must be a string when provided", key)
	}
	return text, nil
}

func workspace(p map[string]any, strict bool) (string, error) {
	for _, key := range []string{"workspacePaths", "workspaces"} {
		if p[key] == nil {
			continue
		}
		items, valid := p[key].([]any)
		for _, item := range items {
			if _, ok := item.(string); !ok {
				valid = false
				break
			}
		}
		if !valid {
			if strict {
				return "", fmt.Errorf("Field '%s' must be a list of strings", key)
			}
			continue
		}
		if len(items) > 0 {
			return items[0].(string), nil
		}
	}
	ws, err := optString(p, "workspace")
	if !strict {
		return ws, nil
	}
	return ws, err
}

func canonicalExisting(raw string) string {
	if raw != "" {
		if resolved, err := filepath.EvalSymlinks(raw); err == nil {
			if abs, err := filepath.Abs(resolved); err == nil {
				return abs
			}
		}
	}
	return raw
}

func subagent(p map[string]any, conversation string) (bool, error) {
	if p["rootConversationId"] == nil {
		return false, nil
	}
	root, _ := p["rootConversationId"].(string)
	if strip(root) == "" {
		return false, errors.New("Field 'rootConversationId' must be a nonblank string")
	}
	if strip(conversation) == "" {
		return false, errors.New("Field 'rootConversationId' requires a nonblank 'conversationId'")
	}
	return root != conversation, nil
}

func hostRequest(raw string) (guard.HostToolRequest, error) {
	var req guard.HostToolRequest
	if strip(raw) == "" {
		return req, errors.New("Empty PreToolUse stdin")
	}
	decoded, err := jsonstrict.Load([]byte(raw), "hook")
	if err != nil {
		return req, err
	}
	p, ok := decoded.(map[string]any)
	if !ok {
		return req, errors.New("PreToolUse stdin must be a JSON object")
	}
	call, ok := p["toolCall"].(map[string]any)
	if !ok {
		return req, errors.New("Missing toolCall object")
	}
	name, _ := call["name"].(string)
	req.ToolName = strip(name)
	if req.ToolName == "" {
		return req, errors.New("Missing or non-string toolCall.name")
	}
	req.Args = map[string]any{}
	if call["args"] != nil {
		req.Args, ok = call["args"].(map[string]any)
		if !ok {
			return req, errors.New("Malformed toolCall.args")
		}
	}
	if req.Workspace, err = workspace(p, true); err != nil {
		return req, err
	}
	if req.CWD, err = optString(p, "cwd"); err != nil {
		return req, err
	}
	req.CWD = cmp.Or(req.CWD, req.Workspace)
	cmd, args, err := mcp.NormalizeHostTool(req.ToolName, req.Args)
	if err != nil {
		return req, err
	}
	if cmd != "" {
		bound, err := mcp.BindWorkspace(cmd, args, cmp.Or(req.Workspace, req.CWD))
		if err != nil {
			return req, err
		}
		// BindWorkspace returns a fresh map only when the default was resolved.
		if reflect.ValueOf(bound).Pointer() != reflect.ValueOf(args).Pointer() {
			req.ToolName, req.Args = mcp.ToolName(cmd), bound
		}
	}
	if req.TranscriptPath, err = optString(p, "transcriptPath"); err != nil {
		return req, err
	}
	if req.LastUserInput, err = optString(p, "lastUserInput"); err != nil {
		return req, err
	}
	if req.ConversationID, err = optString(p, "conversationId"); err != nil {
		return req, err
	}
	req.Subagent, err = subagent(p, req.ConversationID)
	return req, err
}

func deny(reason string) map[string]any {
	return map[string]any{"decision": "deny", "reason": "HOOK_FAIL_CLOSED: " + reason}
}

func HandlePreToolUse(raw string, rt Runtime) (map[string]any, error) {
	req, err := hostRequest(raw)
	if err != nil {
		event := ledger.NewFactEventInput("runtime_hook", "pre_tool_deny", 1)
		event.IsAnomaly = true
		event.AnomalyType = "HOOK_FAIL_CLOSED"
		event.RawDiag = "PreToolUse fail-closed: " + err.Error()
		_, writeErr := container.SafeAppendEvent(rt.Ledger, event)
		return deny(err.Error()), writeErr
	}
	verdict, err := rt.Guard.EvaluateHostTool(req, rt.BranchBinding)
	if err != nil {
		return nil, err
	}
	switch verdict.Action {
	case "deny", "ask", "force_ask":
		fallback := ""
		if verdict.Action == "deny" {
			fallback = "Denied by BBX Slot-2 security guard."
		}
		req.Workspace = canonicalExisting(req.Workspace)
		reason, err := container.RecordHookVerdict(rt.Ledger, req, verdict, "agy", fallback)
		return map[string]any{"decision": string(verdict.Action), "reason": reason}, err
	}
	return map[string]any{"decision": "allow"}, nil
}
