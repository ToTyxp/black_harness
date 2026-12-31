package protocol

import (
	"bytes"
	"encoding/json"
	"errors"
	"maps"
	"math"
	"os"
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func isDirectory(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}

func validContinuation(req runner.TurnRequest) bool {
	return req.ExpectedPoolInstanceID == nil || (strings.TrimSpace(*req.ExpectedPoolInstanceID) != "" && req.SessionID != nil && req.LeaseID != nil && req.Role == "worker")
}

func validTimeout(v *float64) bool { return v == nil || (*v > 0 && *v <= math.MaxFloat64) }

// Request projects only fields in the pool contract. Local callbacks remain
// with the client and are never serialized, even for a lease continuation.
func Request(req runner.TurnRequest) (Message, error) {
	if _, ok := guardpolicy.GetGuardPolicy().RPCRoles[req.Role][req.Sandbox]; !ok {
		return nil, errors.New("Unsupported Codex role and sandbox combination")
	}
	if req.SessionID != nil && *req.SessionID == "" {
		return nil, errors.New("Invalid Codex session ID")
	}
	if (req.LeaseID != nil || req.Generation != nil) && !ValidLease(optional(req.LeaseID), optional(req.Generation)) {
		return nil, errors.New("Invalid lease ID or generation")
	}
	if !validContinuation(req) {
		return nil, errors.New("Expected a leased worker session for pool-bound continuation")
	}
	model := req.Model
	var budget any
	if b := req.Budget; b != nil {
		if model == nil {
			model = b.FrozenModel
		}
		budget = Message{
			"frozen_model": optional(b.FrozenModel), "max_effort": b.MaxEffort,
			"max_attempts": jsonstrict.WireInteger(b.MaxAttempts), "max_parallel": b.MaxParallel,
			"deadline_ts": optional(b.DeadlineTS), "attempt_id": b.AttemptID,
		}
	}
	policy, err := modelpolicy.ResolveRoleTurnPolicy(req.Role, modelpolicy.Overrides{Model: model, Effort: req.Effort, ServiceTier: req.ServiceTier})
	if err != nil {
		return nil, err
	}
	if !validTimeout(req.TimeoutSec) {
		return nil, errors.New("Codex turn timeout must be finite and greater than zero")
	}
	cwd, repo := runtimeenv.ResolveCanonicalPath(req.CWD), runtimeenv.ResolveCanonicalPath(req.Repo)
	if !isDirectory(cwd) || !isDirectory(repo) {
		return nil, errors.New("Codex requires working and repository directories")
	}
	var tier, schema any
	if req.ServiceTier != nil {
		tier = policy.ServiceTierPreference[0]
	}
	if req.OutputSchema != nil {
		schema = maps.Clone(req.OutputSchema)
	}
	return Message{
		"cwd": cwd, "repo": repo, "prompt": req.Prompt, "sandbox": req.Sandbox, "role": req.Role,
		"expected_pool_instance_id": optional(req.ExpectedPoolInstanceID), "model": optional(policy.Model),
		"lease_id": optional(req.LeaseID), "generation": optional(req.Generation),
		"effort": optional(policy.Effort), "budget": budget, "service_tier": tier,
		"instructions": optional(req.Instructions), "session_id": optional(req.SessionID),
		"multi_agent": req.MultiAgent, "timeout_sec": optional(req.TimeoutSec), "output_schema": schema,
	}, nil
}

func textField(v any) *string {
	s, ok := v.(string)
	if !ok {
		return nil
	}
	return &s
}

func stringList(v any) ([]string, bool) {
	if values, ok := v.([]string); ok {
		return slices.Clone(values), true
	}
	values, ok := v.([]any)
	if !ok {
		return nil, false
	}
	list := make([]string, len(values))
	for i, raw := range values {
		s, ok := raw.(string)
		if !ok {
			return nil, false
		}
		list[i] = s
	}
	return list, true
}

func canRetrySalvage(code int, unconfirmed bool, response Message) bool {
	value, exists := response["can_retry_salvage"]
	return (code == vocab.TempFailureExitCode || code == vocab.TurnTimeoutExitCode) && !unconfirmed && (value == true || !exists && code == vocab.TempFailureExitCode)
}

// Result preserves stop uncertainty and budget evidence on invalid receipts.
func Result(req runner.TurnRequest, response Message) (runner.TurnResult, error) {
	code, ok := response["status"].(int)
	if !ok {
		return runner.TurnResult{}, errors.New("Invalid pool turn status")
	}
	out := runner.TurnResult{
		ExitCode: code, Phase: "turn", SessionID: textField(response["session_id"]),
		PoolInstanceID: textField(response["pool_instance_id"]), TurnID: textField(response["turn_id"]),
		PoolExited: response["pool_exited"] == true, StopUnconfirmed: response["stop_unconfirmed"] == true,
	}
	if out.SessionID == nil || *out.SessionID == "" {
		out.SessionID = req.SessionID
	}
	out.StartUnknown = out.PoolExited || req.Budget != nil && response["start_unknown"] != false
	out.StartedAttemptIDs, _ = stringList(response["started_attempt_ids"])
	out.RawText, _ = response["final"].(string)
	metrics, _ := response["metrics"].(Message)
	out.Metrics = maps.Clone(metrics)
	if code != 0 || req.OutputSchema == nil {
		out.Reason, _ = response["reason"].(string)
		out.Detail, _ = response["detail"].(string)
		out.CanRetrySalvage = canRetrySalvage(code, out.StopUnconfirmed, response)
	} else if !readReceipt(&out, req.OutputSchema) {
		out.ExitCode = 70
		out.Phase = "receipt"
		out.Reason = "receipt_invalid"
		if out.RawText == "" {
			out.Reason = "receipt_missing"
		}
	}
	out.OK = out.ExitCode == 0
	if out.OK {
		delete(out.Metrics, "partial_output_bytes")
		delete(out.Metrics, "idle_for_sec")
	}
	return runner.NewTurnResult(out)
}

func readReceipt(out *runner.TurnResult, schema Message) bool {
	raw, err := jsonstrict.Decode([]byte(out.RawText))
	if err != nil {
		return false
	}
	row, _ := raw.(Message)
	assumptions, stringsOnly := stringList(row["assumptions"])
	worker := runner.WorkerReceiptSchema()
	if sameSchema(schema, worker) {
		properties := worker["properties"].(Message)
		if !validWorkerHeader(row, properties, stringsOnly) {
			return false
		}
		edits, err := batchedits.ParseBatchEdits(row["edits"], true)
		if err != nil {
			return false
		}
		reads, err := batchedits.ParseContextReads(row["reads"], true)
		if err != nil {
			return false
		}
		fields := properties["edits"].(Message)["items"].(Message)["properties"].(Message)
		for _, item := range row["edits"].([]any) {
			if !exactFields(item.(Message), fields) {
				return false
			}
		}
		if !stateMatchesPayload(row["state"], len(edits), len(reads)) {
			return false
		}
		out.Edits, out.Reads = edits, reads
	}
	out.WorkerState = textField(row["state"])
	out.Summary, _ = row["summary"].(string)
	out.Assumptions = assumptions
	return true
}

func validWorkerHeader(row, properties Message, stringsOnly bool) bool {
	_, summary := row["summary"].(string)
	state, _ := row["state"].(string)
	states := properties["state"].(Message)["enum"].([]string)
	return exactFields(row, properties) && summary && stringsOnly && slices.Contains(states, state)
}

func exactFields(row, fields Message) bool {
	if len(row) != len(fields) {
		return false
	}
	for key := range fields {
		if _, ok := row[key]; !ok {
			return false
		}
	}
	return true
}

func stateMatchesPayload(state any, edits, reads int) bool {
	return (edits > 0) == (state == "completed") && (reads > 0) == (state == "need_context")
}

// A decoded JSON array ([]any) and its typed counterpart ([]string) carry
// the same schema. Keep worker validation active after a wire round trip.
func sameSchema(left, right Message) bool {
	a, errA := json.Marshal(left)
	b, errB := json.Marshal(right)
	return errA == nil && errB == nil && bytes.Equal(a, b)
}
