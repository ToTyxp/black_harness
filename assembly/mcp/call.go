package mcp

import (
	"context"
	"fmt"

	"bbx-go/assembly/egress"
	"bbx-go/assembly/runtimehook"
	"bbx-go/contracts/cli/grammar"
	api "bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/textbudget"
	"bbx-go/vocab"
)

func toolResult(text string, failed bool) object {
	return object{"content": []object{{"type": "text", "text": text}}, "isError": failed}
}

func toolError(payload object) object {
	text, err := egress.EncodeMCPError(payload)
	if err != nil {
		return toolResult(err.Error(), true)
	}
	return toolResult(text, true)
}

func outputResult(code int, stdout string, requestID any) object {
	raw, _ := jsonstrict.Decode([]byte(stdout))
	decoded, ok := raw.(object)
	if !ok {
		payload := object{"ok": false, "exit_code": code, "evidence_incomplete": true, "request_id": requestID}
		if code != 0 && stdout != "" {
			payload["output"] = textbudget.ClipUTF8(stdout, receipt.MCPPreviewBytes)
		}
		return toolError(payload)
	}
	if reported, ok := decoded["exit_code"].(int); code == 0 || ok && reported == code {
		return toolResult(stdout, runtimehook.PublicReceiptExitCode(decoded, code) != 0)
	}
	decoded["ok"], decoded["exit_code"] = false, code
	if requestID != nil {
		decoded["request_id"] = requestID
	}
	return toolError(decoded)
}

func (b *bridge) record(code string) string {
	if b.config.RecordRejection == nil {
		return ""
	}
	return b.config.RecordRejection(code)
}

func (b *bridge) rejected(code, message string) object {
	payload := object{"ok": false, "code": code, "error": message}
	if event := b.record(code); event != "" {
		payload["preflight_event_id"] = event
	}
	return toolError(payload)
}

func toolLabel(name any) string {
	switch n := name.(type) {
	case nil:
		return "None"
	case string:
		return vocab.QuoteDiagnostic(n)
	case bool:
		if n {
			return "True"
		}
		return "False"
	}
	return fmt.Sprint(name)
}

func (b *bridge) call(ctx context.Context, params object) object {
	name, _ := params["name"].(string)
	command, ok := api.Subcommand(name)
	if !ok {
		return b.rejected("INVALID_ARGUMENTS", "Unknown BBX tool: "+toolLabel(params["name"]))
	}
	raw, exists := params["arguments"]
	args, valid := raw.(object)
	if exists && !valid {
		return b.rejected("INVALID_ARGUMENTS", "BBX tool arguments must be an object")
	}
	args, err := api.BindWorkspace(command, args, b.config.Workspace)
	if err != nil {
		return b.rejected("INVALID_ARGUMENTS", err.Error())
	}
	argv, payload, err := api.ArgsToCLI(command, args, nil)
	if err != nil {
		return b.rejected("INVALID_ARGUMENTS", err.Error())
	}
	requestID := args["request_id"]
	target, err := b.runtimeBin()
	if err != nil {
		return executionError(err, requestID)
	}
	version, err := b.runtimeVersion(ctx, target)
	if err != nil {
		return executionError(err, requestID)
	}
	if version != grammar.ContractVersion {
		if version == "" {
			version = "unknown"
		}
		return b.rejected("MCP_CONTRACT_MISMATCH", fmt.Sprintf("BBX snapshot contract version changed (bridge %s, runtime %s). Reconnect MCP to refresh schemas.", grammar.ContractVersion, version))
	}
	code, stdout, err := b.capture(ctx, target, argv, payload)
	if err != nil {
		return executionError(err, requestID)
	}
	return outputResult(code, stdout, requestID)
}

func executionError(err error, requestID any) object {
	if _, ok := err.(outputLimitError); ok {
		return toolError(object{"ok": false, "code": err.Error(), "evidence_incomplete": true, "request_id": requestID})
	}
	return toolError(object{"ok": false, "error": err.Error(), "request_id": requestID})
}
