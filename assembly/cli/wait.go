package cli

import (
	"fmt"
	"maps"
	"strconv"
	"strings"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

const materializationSec = 30

func waitTimeout(raw *string) (float64, error) {
	timeout := float64(worktree.DefaultWaitTimeoutSec)
	if raw != nil {
		value := strings.TrimSpace(*raw)
		parsed, err := strconv.ParseFloat(value, 64)
		timeout = parsed
		if err != nil || strings.ContainsAny(value, "xX") {
			timeout = -1
		}
	}
	times := mcp.DefaultTimeouts()
	limit := times.CallSec - worktree.VerifyTimeoutSec - materializationSec - times.ShutdownGraceSec
	if !(timeout >= 0 && timeout < float64(limit)) {
		err := vocab.NewError("cli", "INVALID_ARGUMENTS", fmt.Sprintf("--timeout-sec must be in [0, %d)", limit))
		err.ExitCode = 2
		return 0, err
	}
	return timeout, nil
}

func HandleWait(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	repo := Text(args, "repo")
	if err := CheckHostPaths(rt, "wait", map[string]any{"repo": repo}); err != nil {
		return nil, 0, err
	}
	timeout, err := waitTimeout(OptionalText(args, "timeout_sec"))
	if err != nil {
		return nil, 0, err
	}
	ids, _ := args.Values["lease_ids"].([]string)
	started := time.Now()
	result, err := rt.OCC.WaitAny(repo, worktree.WaitAnyOptions{Branch: Text(args, "branch"), LeaseIDs: ids, TimeoutSec: &timeout})
	if err != nil {
		return nil, 0, err
	}
	return leaseReceipt(rt, args, result, started)
}

func leaseReceipt(rt *container.RuntimeContainer, args grammar.Namespace, result map[string]any, started time.Time) (map[string]any, int, error) {
	correlation := OptionalText(args, "request_id")
	if correlation == nil || *correlation == "" {
		correlation = OptionalText(args, "lease_id")
	}
	return worktreeReceipt(rt, Text(args, "repo"), args.Command, result, correlation, started)
}

// The operation owns the outcome. A diagnostic warning remains visible on a
// successful receipt and is counted by the ledger as a separate anomaly.
func worktreeReceipt(rt *container.RuntimeContainer, repo, action string, result map[string]any, correlation *string, started time.Time) (map[string]any, int, error) {
	payload := map[string]any{"ok": true}
	maps.Copy(payload, result)
	code := 0
	if payload["ok"] != true {
		code = 1
	}
	index, _ := result["lease_index_warning"].(string)
	diag, _ := result["job_host_diag_warning"].(string)
	event := ledger.NewFactEventInput("worktree_occ", action, code)
	event.Workspace, event.Repo = repo, repo
	event.DurationMS = int(time.Since(started).Milliseconds())
	event.CorrelationID = correlation
	for _, warning := range []string{index, diag} {
		if warning != "" {
			if event.RawDiag != "" {
				event.RawDiag += " "
			}
			event.RawDiag += warning
		}
	}
	switch {
	case code != 0 || diag != "":
		event.AnomalyType = "TOOL_EXEC_ERROR"
	case index != "":
		event.AnomalyType = "LEASE_INDEX_WARNING"
	default:
		event.AnomalyType = "NONE"
	}
	event.IsAnomaly = event.AnomalyType != "NONE"
	id, err := container.SafeAppendEvent(rt.Ledger, event)
	if id != "" {
		payload["preflight_event_id"] = id
	}
	return payload, code, err
}
