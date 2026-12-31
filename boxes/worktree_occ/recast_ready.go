package worktree_occ

import (
	"path/filepath"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func unresolvedAttempt(previous map[string]any) bool {
	states, _ := previous["attempt_states"].(map[string]any)
	if previous["state"] != "started" || len(states) == 0 || previous["ended_at"] != nil {
		return false
	}
	turn, found := previous["turn"].(map[string]any)
	return !found || ResultUnknown(turn)
}

func validateRecast(repo string, state *State, run map[string]any, sid string, item map[string]any, fence func(string) error) error {
	path := WorkerPath(state, run["run_id"].(string), sid)
	if item["slice_id"] != sid || item["wt_real"] != path || runtimeenv.ResolveCanonicalPath(path) != path {
		return vocab.NewError("recast", "WORKER_PATH_DENY", sid)
	}
	if _, err := CheckInstance(state, run["target_ref"].(string), run["instance_id"].(string)); err != nil {
		return err
	}
	spec, _ := item["spec"].(map[string]any)
	lease, _ := item["lease"].(map[string]any)
	reservations, _ := run["publication_leases"].([]any)
	if spec["instance_id"] != run["instance_id"] || len(reservations) > 0 || run["prepared_oid"] != nil || len(lease) > 0 && lease["state"] != "ABORTED" {
		return vocab.NewError("recast", "LEASE_MISMATCH", sid)
	}
	if unresolvedAttempt(Latest(item)) {
		return vocab.NewError("recast", "LEASE_REQUIRED", sid)
	}
	if fence != nil {
		return fence(filepath.Join(repo, ".git"))
	}
	return nil
}

// RecastReady permits only an untouched initialization to enter the ready state.
func RecastReady(repo string, state *State, run map[string]any, sid string, item map[string]any, fence func(string) error) error {
	if item["ready"] == true {
		return nil
	}
	if err := RequireOpen(run, item, false, false); err != nil {
		return err
	}
	if err := validateRecast(repo, state, run, sid, item, fence); err != nil {
		return err
	}
	rounds, _ := item["rounds"].([]any)
	_, submitted := run["request"]
	if item["ready"] != false || len(rounds) > 0 || item["attempts_used"] != 0 || item["session_id"] != nil || item["head_sha"] != run["base_sha"] || item["base_sha"] != run["base_sha"] || submitted && !UnstartedRecovery(item) {
		return vocab.NewError("recast", "SLICE_NOT_READY", sid)
	}
	item["ready"] = true
	return nil
}
