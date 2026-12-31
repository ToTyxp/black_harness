package worktree_occ

import (
	"slices"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// A missing binding by itself cannot rule out an authorized in-flight call.
func neverDispatched(run, item, row map[string]any) bool {
	for _, field := range []string{"pool_instance_id", "thread_id", "turn_id"} {
		if row[field] != nil {
			return false
		}
	}
	attempt := Latest(item)
	if attempt != nil && (!leaseFieldEqual(attempt["lease_id"], row["lease_id"]) || !leaseFieldEqual(attempt["generation"], row["generation"]) ||
		leaseObject(attempt["attempt_states"]) == nil || len(leaseObject(attempt["attempt_states"])) != 0 || len(leaseObject(attempt["context_attempt_states"])) != 0) {
		return false
	}
	if !leaseHas(run, "request") || leaseHas(item, "recovery") {
		if attempt["dispatch_kind"] != "worker" || !leaseFieldEqual(leaseObject(attempt["budget"])["attempt_id"], row["attempt_id"]) {
			return false
		}
		return !leaseHas(attempt, "owner_pid") || leaseFieldEqual(attempt["owner_pid"], row["job_pid"]) && HostExited(row["job_pid"])
	}
	if !leaseFieldEqual(leaseObject(item["reservation"])["attempt_id"], row["attempt_id"]) {
		return false
	}
	rounds := leaseList(item["rounds"])
	if !leaseHas(item, "claimed") || leaseHas(run, "camp_pid") && run["camp_started"] != true {
		return len(rounds) == 0
	}
	return item["claimed"] == true && len(rounds) <= 1 && (item["host_released"] == true || HostExited(row["job_pid"]))
}

func unstartedIdentity(attempt, row map[string]any) (*runner.AttemptIdentity, error) {
	if attempt == nil || len(leaseObject(attempt["attempt_states"])) == 0 {
		return nil, nil
	}
	keys, err := Authorizations(attempt)
	if err != nil {
		return nil, err
	}
	return pendingIdentity(attempt, row, keys), nil
}

func pendingIdentity(attempt, row map[string]any, keys []string) *runner.AttemptIdentity {
	generation, ok := attempt["generation"].(int)
	if !ok || attempt["dispatch_kind"] != "worker" || row["turn_id"] != nil || !leaseFieldEqual(attempt["lease_id"], row["lease_id"]) ||
		row["generation"] != generation || !leaseFieldEqual(leaseObject(attempt["budget"])["attempt_id"], row["attempt_id"]) ||
		len(keys) == 0 {
		return nil
	}
	states := AllAttemptStates(attempt)
	prior, key := keys[:len(keys)-1], keys[len(keys)-1]
	settledChild := slices.Contains(prior, leaseText(row["attempt_id"])) && hasContextRounds(attempt) && states[key] == "unused"
	for _, id := range prior {
		if states[id] != "started" {
			return nil
		}
	}
	if !settledChild && states[key] != "authorized" && states[key] != "unknown" {
		return nil
	}
	return &runner.AttemptIdentity{RequestID: leaseText(row["request_id"]), AttemptID: key, LeaseID: leaseText(row["lease_id"]), Generation: generation}
}

func settleUnstarted(item, row map[string]any, proof runner.StopConfirmation) (bool, error) {
	attempt := Latest(item)
	identity, err := unstartedIdentity(attempt, row)
	if err != nil || identity == nil || !proof.ProvesUnstarted(*identity) {
		return false, err
	}
	if AllAttemptStates(attempt)[identity.AttemptID] != "unused" {
		SetAttemptState(attempt, identity.AttemptID, "unused")
		UpdateUsage(item, attempt)
	}
	return true, nil
}

type priorAuthorization struct {
	id   string
	turn any
}

func stopBinding(row, attempt map[string]any) (map[string]any, []priorAuthorization, error) {
	binding := LeaseBinding(row)
	var prior []priorAuthorization
	var keys []string
	states := AllAttemptStates(attempt)
	if attempt != nil && leaseFieldEqual(attempt["lease_id"], row["lease_id"]) && len(states) > 0 {
		var err error
		keys, err = Authorizations(attempt)
		if err != nil {
			return nil, nil, err
		}
		if hasContextRounds(attempt) || len(leaseObject(attempt["context_attempt_states"])) != 0 {
			for _, id := range keys {
				if !leaseHas(states, id) || len(keys) != len(states) {
					return nil, nil, vocab.NewError("lease", "LEASE_MISMATCH", leaseText(row["slice_id"]))
				}
			}
		}
		binding["attempt_id"] = keys[len(keys)-1]
		for _, key := range keys[:len(keys)-1] {
			prior = append(prior, priorAuthorization{key, leaseObject(attempt["prior_turn_ids"])[key]})
		}
		if len(prior) > 0 && row["turn_id"] == nil {
			binding["thread_id"] = nil
		}
	}
	if pendingIdentity(attempt, row, keys) != nil {
		if len(prior) > 0 {
			binding["pool_instance_id"] = nil
		}
		binding["runner_authority"] = attempt["runner_authority"]
		binding["host_exited"] = HostExited(row["job_pid"]) && (!leaseHas(attempt, "owner_pid") || HostExited(attempt["owner_pid"]))
	}
	return binding, prior, nil
}

func validStop(proof runner.StopConfirmation, row, binding map[string]any, prior []priorAuthorization) bool {
	if !proof.Confirmed {
		return false
	}
	pool := leaseText(row["pool_instance_id"])
	if proof.Reason == "not_started" {
		pool = leaseText(binding["pool_instance_id"])
	}
	if pool != "" && pool != leaseString(proof.PoolInstanceID) {
		return false
	}
	if proof.Reason == "not_started" {
		return true
	}
	if thread := leaseText(row["thread_id"]); thread != "" && thread != leaseString(proof.ThreadID) {
		return false
	}
	turn := leaseString(proof.TurnID)
	if current := leaseText(row["turn_id"]); current != "" && turn != current {
		return false
	}
	for _, entry := range prior {
		if turn == "" || turn == entry.turn {
			return false
		}
	}
	return true
}

func validPriorStop(proof runner.StopConfirmation, row map[string]any, turn any) bool {
	thread, stopped := leaseString(proof.ThreadID), leaseString(proof.TurnID)
	return proof.Confirmed && (proof.Reason == "stopped" || proof.Reason == "pool_exited") && proof.Unstarted == nil &&
		leaseString(proof.PoolInstanceID) == leaseText(row["pool_instance_id"]) && stopped != "" && (turn == nil || turn == stopped) &&
		thread != "" && thread == row["thread_id"]
}

// An unavailable confirmation is no proof. Keep the write reservation unknown.
func stopProof(confirm worktree.StopConfirmCallable, row, binding map[string]any, prior []priorAuthorization) *runner.StopConfirmation {
	if confirm == nil {
		return nil
	}
	proof, err := confirm(binding)
	if err != nil || !validStop(proof, row, binding, prior) {
		return nil
	}
	for _, entry := range prior {
		previous := LeaseBinding(row)
		previous["attempt_id"], previous["turn_id"] = entry.id, entry.turn
		stopped, err := confirm(previous)
		if err != nil || !validPriorStop(stopped, row, entry.turn) {
			return nil
		}
	}
	return &proof
}
