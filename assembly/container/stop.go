package container

import (
	"strings"

	"bbx-go/contracts/ports/runner"
)

func unknownBinding() runner.StopConfirmation {
	return runner.StopConfirmation{Reason: "binding_unknown"}
}

func issuedHere(configDir string, raw any) bool {
	authority, _ := raw.(map[string]any)
	protocol, _ := authority["protocol"].(int)
	return protocol >= runner.RunnerAuthorityProtocol && authority["config_dir_sha256"] == runner.RunnerAuthorityFor(configDir)["config_dir_sha256"]
}

func knownPool(id *string) bool {
	return id != nil && strings.TrimSpace(*id) != ""
}

func (rt *RuntimeContainer) confirmAbsent(identity runner.AttemptIdentity, snapshot runner.PoolLiveSnapshot, binding map[string]any) (runner.StopConfirmation, error) {
	if !snapshot.Reachable {
		return unknownBinding(), nil
	}
	canFence := issuedHere(rt.ConfigDir, binding["runner_authority"])
	if !snapshot.Running {
		if canFence && binding["host_exited"] == true {
			return rt.Runner.FenceOfflineUnstarted(identity)
		}
		return unknownBinding(), nil
	}
	if !knownPool(snapshot.PoolInstanceID) {
		return unknownBinding(), nil
	}
	// A queued reservation may belong to an earlier pool. Only the complete
	// attempt identity is known, not the current pool's ownership.
	return rt.Runner.InterruptTurn(nil, identity.LeaseID, identity.Generation, nil, nil, &identity.RequestID, &identity.AttemptID, canFence)
}

func bindingString(raw any) (*string, bool) {
	if raw == nil {
		return nil, true
	}
	s, ok := raw.(string)
	return &s, ok
}

func matchingTurns(snapshot runner.PoolLiveSnapshot, identity runner.AttemptIdentity) []map[string]any {
	var matches []map[string]any
	for _, live := range snapshot.LiveTurns {
		if live["lease_id"] == identity.LeaseID && live["generation"] == identity.Generation {
			matches = append(matches, live)
		}
	}
	return matches
}

func conflictsWithLive(thread, turn *string, live map[string]any) bool {
	return thread != nil && live["session_id"] != *thread || turn != nil && live["turn_id"] != *turn
}

// ConfirmStopped returns recorded proof first. Only a unique live generation
// may supply missing pool identity. An unknown binding is never proof of stop.
func (rt *RuntimeContainer) ConfirmStopped(binding map[string]any) (runner.StopConfirmation, error) {
	request, _ := binding["request_id"].(string)
	attempt, _ := binding["attempt_id"].(string)
	lease, _ := binding["lease_id"].(string)
	generation, _ := binding["generation"].(int)
	identity, err := runner.NewAttemptIdentity(request, attempt, lease, generation)
	if err != nil {
		return unknownBinding(), nil
	}
	pool, validPool := bindingString(binding["pool_instance_id"])
	thread, validThread := bindingString(binding["thread_id"])
	turn, validTurn := bindingString(binding["turn_id"])
	if !validPool || !validThread || !validTurn {
		return unknownBinding(), nil
	}
	proof, err := rt.Runner.RecordedStop(identity, pool, thread, turn)
	if err != nil || proof.Confirmed {
		return proof, err
	}
	if pool == nil {
		snapshot, err := rt.Runner.ReadPoolLiveStatus()
		if err != nil {
			return runner.StopConfirmation{}, err
		}
		matches := matchingTurns(snapshot, identity)
		if len(matches) == 0 && thread == nil && turn == nil {
			return rt.confirmAbsent(identity, snapshot, binding)
		}
		if len(matches) != 1 {
			return unknownBinding(), nil
		}
		live := matches[0]
		if conflictsWithLive(thread, turn, live) {
			return runner.StopConfirmation{Reason: "binding_mismatch"}, nil
		}
		pool, validPool = bindingString(live["pool_instance_id"])
		turn, validTurn = bindingString(live["turn_id"])
		if turn != nil {
			thread, validThread = bindingString(live["session_id"])
		}
	}
	if !validPool || !validThread || !validTurn || !knownPool(pool) {
		return unknownBinding(), nil
	}
	return rt.Runner.InterruptTurn(pool, lease, generation, thread, turn, &request, &attempt, false)
}
