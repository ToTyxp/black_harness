package receipt

import (
	"errors"
	"maps"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func sharedTicketFields(tickets []worktree.LeaseTicket) map[string]any {
	first := tickets[0]
	common := map[string]any{"branch": first.Branch, "instance_id": first.InstanceID}
	for _, t := range tickets[1:] {
		if t.Branch != first.Branch {
			delete(common, "branch")
		}
		if t.InstanceID != first.InstanceID {
			delete(common, "instance_id")
		}
	}
	return common
}

// CompactSubmitResult removes only identities recoverable from the validated
// public ticket set. It is a lossless IPC format, separate from MCP output.
func CompactSubmitResult(result worktree.SubmitResult) (map[string]any, error) {
	if err := result.Validate(); err != nil {
		return nil, err
	}
	defaults := sharedTicketFields(result.Tickets)
	tickets := make([]any, len(result.Tickets))
	for i, t := range result.Tickets {
		row := map[string]any{
			"lease_id": t.LeaseID, "branch": t.Branch, "instance_id": t.InstanceID, "slice_id": t.SliceID,
			"generation": t.Generation, "state": string(t.State), "attempt_id": t.AttemptID,
			"binding": map[string]any{"pool_instance_id": unwrap(t.Binding.PoolInstanceID),
				"thread_id": unwrap(t.Binding.ThreadID), "turn_id": unwrap(t.Binding.TurnID)},
		}
		for key := range defaults {
			delete(row, key)
		}
		tickets[i] = row
	}
	return map[string]any{"request_id": result.RequestID, "run_id": result.RunID, "tickets": tickets,
		"replayed": result.Replayed, "lease_index_warning": unwrap(result.LeaseIndexWarning), "ok": result.OK,
		"ticket_defaults": defaults}, nil
}

func invalidJobReceipt() error { return vocab.NewError("submit", "INVALID_JOB_RECEIPT", "") }

func optionalText(value any) (*string, error) {
	if value == nil {
		return nil, nil
	}
	text, ok := value.(string)
	if !ok {
		return nil, invalidJobReceipt()
	}
	return &text, nil
}

func ticketDefaults(data map[string]any) (map[string]any, error) {
	defaults, ok := data["ticket_defaults"].(map[string]any)
	if !ok || defaults == nil {
		return nil, errors.New("Invalid ticket defaults")
	}
	for key := range defaults {
		if key != "branch" && key != "instance_id" {
			return nil, errors.New("Invalid ticket defaults")
		}
	}
	shared := maps.Clone(defaults)
	shared["request_id"] = data["request_id"]
	shared["run_id"] = data["run_id"]
	return shared, nil
}

func restoreTicket(raw any, shared map[string]any) (worktree.LeaseTicket, error) {
	var t worktree.LeaseTicket
	row, _ := raw.(map[string]any)
	binding, ok := row["binding"].(map[string]any)
	if !ok || binding == nil {
		return t, invalidJobReceipt()
	}
	for key := range row {
		if _, dup := shared[key]; dup {
			return t, errors.New("Duplicate compact ticket identity")
		}
		switch key {
		case "lease_id", "branch", "instance_id", "slice_id", "generation", "state", "attempt_id", "binding":
		default:
			return t, invalidJobReceipt()
		}
	}
	for key := range binding {
		switch key {
		case "request_id", "lease_id", "generation", "instance_id", "run_id", "slice_id", "attempt_id":
			return t, errors.New("Duplicate compact ticket identity")
		case "pool_instance_id", "thread_id", "turn_id":
		default:
			return t, invalidJobReceipt()
		}
	}
	values := maps.Clone(row)
	maps.Copy(values, shared)
	// Invalid or missing required identities become zero values and are rejected
	// by SubmitResult.Validate, which owns the lease and binding invariants.
	t.RequestID, _ = values["request_id"].(string)
	t.RunID, _ = values["run_id"].(string)
	t.InstanceID, _ = values["instance_id"].(string)
	t.Branch, _ = values["branch"].(string)
	t.LeaseID, _ = values["lease_id"].(string)
	t.SliceID, _ = values["slice_id"].(string)
	t.Generation, _ = values["generation"].(int)
	state, _ := values["state"].(string)
	t.State = worktree.LeaseState(state)
	t.AttemptID, _ = values["attempt_id"].(string)
	t.Binding = worktree.TicketBinding{RequestID: t.RequestID, LeaseID: t.LeaseID, Generation: t.Generation,
		InstanceID: t.InstanceID, RunID: t.RunID, SliceID: t.SliceID, AttemptID: t.AttemptID}
	var err error
	if t.Binding.PoolInstanceID, err = optionalText(binding["pool_instance_id"]); err != nil {
		return t, err
	}
	if t.Binding.ThreadID, err = optionalText(binding["thread_id"]); err != nil {
		return t, err
	}
	if t.Binding.TurnID, err = optionalText(binding["turn_id"]); err != nil {
		return t, err
	}
	return t, nil
}

// RestoreSubmitResult accepts decoded strict JSON or CompactSubmitResult's
// output. It reconstructs bindings before the port validates the whole set.
func RestoreSubmitResult(data map[string]any) (worktree.SubmitResult, error) {
	var result worktree.SubmitResult
	shared, err := ticketDefaults(data)
	if err != nil {
		return result, err
	}
	rows, _ := data["tickets"].([]any)
	tickets := make([]worktree.LeaseTicket, len(rows))
	for i, row := range rows {
		tickets[i], err = restoreTicket(row, shared)
		if err != nil {
			return result, err
		}
	}
	warning, err := optionalText(data["lease_index_warning"])
	if err != nil {
		return result, err
	}
	replayed, valid := data["replayed"].(bool)
	if !valid {
		return result, invalidJobReceipt()
	}
	ok, explicit := data["ok"]
	result.OK = !explicit || ok == true
	result.RequestID, _ = data["request_id"].(string)
	result.RunID, _ = data["run_id"].(string)
	result.LeaseIndexWarning = warning
	result.Replayed = replayed
	result.Tickets = tickets
	if err := result.Validate(); err != nil {
		return worktree.SubmitResult{}, err
	}
	return result, nil
}
