package worktree_occ

import (
	"encoding/json"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strconv"
	"strings"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type RoundRequest struct {
	Repo                                  string
	State                                 *State
	RunID, SID                            string
	Model, Effort                         *string
	AutoStage, Continuation, Reverify     bool
	ExpectRound                           *json.Number
	Note                                  string
	Findings                              *string
	MaxAttempts                           vocab.Integer
	FreshSession, RebaseTarget, WorkRetry bool
	LeaseID                               *string
}

func roundObject(raw any) map[string]any { obj, _ := raw.(map[string]any); return obj }

func roundText(raw any) string { value, _ := raw.(string); return value }

func roundOption(raw any) *string {
	value, ok := raw.(string)
	if !ok {
		return nil
	}
	return &value
}

func workerPolicy(request RoundRequest, run, item map[string]any) (modelpolicy.RoleTurnPolicy, error) {
	model := request.Model
	if model == nil {
		model = roundOption(roundObject(run["branch_contract"])["frozen_model"])
	}
	opts := modelpolicy.Overrides{Model: model, Effort: request.Effort, SpecEffort: roundOption(roundObject(item["spec"])["effort"])}
	p, err := modelpolicy.ResolveRoleTurnPolicy("worker", opts)
	if err != nil {
		return p, vocab.NewError("run", "INVALID_EFFORT", err.Error())
	}
	return p, nil
}

func stopAttempt(attempt map[string]any) {
	delete(attempt, "owner_pid")
	if _, done := attempt["ended_at"]; !done {
		attempt["ended_at"] = UTCNow()
	}
}

func validateRoundPreflight(run, item map[string]any, expected *json.Number, continuation bool) (int, error) {
	number := len(item["rounds"].([]any))
	if expected != nil && (number == 0 || expected.String() != strconv.Itoa(number)) {
		found := "None"
		if number != 0 {
			found = fmt.Sprint(number)
		}
		return 0, vocab.NewError("round", "ROUND_CONFLICT", fmt.Sprintf("Expected %s, found %s", *expected, found))
	}
	if continuation && number == 0 {
		return 0, vocab.NewError("round", "NO_ROUND_TO_CONTINUE", roundText(item["slice_id"]))
	}
	if missing := MissingSpec(run, item); len(missing) > 0 {
		return 0, vocab.NewError("spec", "SPEC_INCOMPLETE", "Use bbx update-spec to supply "+strings.Join(missing, ", "))
	}
	return number, nil
}

// ResumableTurnSessionID uses the runner's final session when one exists.
func ResumableTurnSessionID(attempt map[string]any) *string {
	if id := roundText(roundObject(attempt["turn"])["session_id"]); id != "" {
		return &id
	}
	return roundOption(attempt["session_id"])
}

func canContinueWork(previous map[string]any) bool {
	session := ResumableTurnSessionID(previous)
	if session == nil || *session == "" {
		return false
	}
	return previous["fence_ok"] == true || (previous["failure"] == nil && previous["recovery_error"] == nil &&
		roundObject(previous["turn"])["phase"] != "git_fence" && previous["reason"] != "GIT_FENCE_DENY")
}

func resumeRound(item, previous map[string]any, workRetry, resume bool) (bool, *string, error) {
	if !workRetry || previous == nil || previous["round_id"] == item["recast_after_round_id"] ||
		budgetValue(ResumableTurnSessionID(previous)) != item["session_id"] {
		return resume, nil, nil
	}
	if recovery := roundObject(previous["recovery_error"]); recovery != nil {
		e := vocab.NewError(roundText(recovery["phase"]), roundText(recovery["code"]), roundText(recovery["error"]))
		e.Details = map[string]any{"round_id": previous["round_id"], "fence_ok": false, "recovery_error": recovery}
		return false, nil, e
	}
	if !canContinueWork(previous) {
		return resume, nil, nil
	}
	findings := jsonstrict.Object{}
	for _, name := range []string{"round_id", "worker_state", "summary", "reason", "failure", "verify", "head_sha"} {
		if value, ok := previous[name]; ok {
			findings = append(findings, jsonstrict.Field{Key: name, Value: value})
		}
	}
	wire, err := jsonstrict.Marshal(findings)
	if err != nil {
		return false, nil, err
	}
	note := string(wire)
	return true, &note, nil
}

func roundPoolLost(turn map[string]any) bool {
	return turn["pool_exited"] == true && roundText(turn["pool_instance_id"]) != "" && turn["stop_unconfirmed"] != true
}

func roundTurnData(turn runner.TurnResult) map[string]any {
	metrics := make(map[string]any)
	maps.Copy(metrics, turn.Metrics)
	deliverables := []any{}
	for _, entry := range Manifest(turn.Edits) {
		deliverables = append(deliverables, entry)
	}
	return map[string]any{
		"ok": turn.OK, "exit_code": turn.ExitCode, "session_id": budgetValue(turn.SessionID),
		"worker_state": budgetValue(turn.WorkerState), "summary": turn.Summary,
		"assumptions": append([]string{}, turn.Assumptions...), "phase": turn.Phase, "deliverables": deliverables,
		"pool_instance_id": budgetValue(turn.PoolInstanceID), "turn_id": budgetValue(turn.TurnID),
		"started_attempt_ids": append([]string{}, turn.StartedAttemptIDs...), "stop_unconfirmed": turn.StopUnconfirmed,
		"pool_exited": turn.PoolExited, "start_unknown": turn.StartUnknown,
		"reason": turn.Reason, "detail": turn.Detail, "preflight_event_id": budgetValue(turn.PreflightEventID), "metrics": metrics,
	}
}

func lastWorkerRound(item map[string]any) map[string]any {
	for _, raw := range slices.Backward(item["rounds"].([]any)) {
		if row := roundObject(raw); row["dispatch_kind"] != "reverify" {
			return row
		}
	}
	return nil
}

func matchesRoundBase(round map[string]any, base string) bool {
	value := roundText(round["base_sha"])
	return value == "" || value == base
}

func blockedReverifyDenial(item map[string]any, base string, worker map[string]any) string {
	if item["head_sha"] == base {
		return "HEAD is at the slice base."
	}
	if worker == nil {
		return "No worker round has run."
	}
	turn := roundObject(worker["turn"])
	if turn["worker_state"] != "blocked" || turn["ok"] != true {
		return "The latest worker round has no successful blocked receipt."
	}
	if !matchesRoundBase(worker, base) || worker["pinned_oid"] != item["head_sha"] || worker["fence_ok"] != true {
		return "The latest blocked round has no audited commit at this base and HEAD."
	}
	current, frozen := roundObject(item["spec"]), roundObject(worker["spec"])
	if !reflect.DeepEqual(current["intent"], frozen["intent"]) || !reflect.DeepEqual(current["scope"], frozen["scope"]) {
		return "The intent or scope differs from the latest blocked round."
	}
	if current["verify_cmd"] == frozen["verify_cmd"] {
		return "verify_cmd is unchanged from the latest blocked round."
	}
	return ""
}

// Reverification may reuse an audited completed candidate. A blocked worker
// requires an isolated verifier correction and the same frozen intent and scope.
func canReverify(item map[string]any, base string) bool {
	worker := lastWorkerRound(item)
	if roundObject(worker["turn"])["worker_state"] == "blocked" {
		return blockedReverifyDenial(item, base, worker) == ""
	}
	if item["head_sha"] == base {
		return false
	}
	for _, raw := range item["rounds"].([]any) {
		row := roundObject(raw)
		turn := roundObject(row["turn"])
		if row["dispatch_kind"] != "reverify" && matchesRoundBase(row, base) && row["pinned_oid"] == item["head_sha"] &&
			row["fence_ok"] == true && turn["worker_state"] == "completed" && turn["ok"] == true {
			return true
		}
	}
	return false
}

func reverifyDenial(item map[string]any, base string) string {
	worker := lastWorkerRound(item)
	id, state := "none", "none"
	if worker != nil {
		id = roundText(worker["round_id"])
	}
	if status := roundText(roundObject(worker["turn"])["worker_state"]); status != "" {
		state = status
	}
	return fmt.Sprintf("Slice %s at head_sha %s (latest worker round %s, worker_state=%s). %s "+
		"Use bbx update-spec to fix verify_cmd for an audited blocked commit, "+
		"or use bbx run to dispatch a worker for the current specification.",
		item["slice_id"], item["head_sha"], id, state, blockedReverifyDenial(item, base, worker))
}
