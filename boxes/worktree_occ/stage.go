package worktree_occ

import (
	"errors"
	"maps"

	"bbx-go/vocab"
)

// StageReceipt preserves the worker result and reports a failed automatic
// stage as a structured outcome. Storage failures propagate to the caller.
func StageReceipt(repo string, state *State, runID, sid string, result map[string]any, autoStage bool) (map[string]any, error) {
	out := map[string]any{"run_id": runID, "slice_id": sid}
	maps.Copy(out, result)
	if result["ok"] == true && autoStage {
		staged, err := Stage(repo, state, runID, sid)
		if err != nil {
			var domain *vocab.BbxError
			if !errors.As(err, &domain) {
				return nil, err
			}
			out["ok"], out["staged"], out["reason"], out["stage_error"] = false, false, domain.Code, domain.Payload()
		} else {
			maps.Copy(out, staged)
		}
	}
	return out, nil
}

func verifiedStage(run, item, attempt map[string]any, pending string) (string, error) {
	sid := item["slice_id"].(string)
	if pending == "" {
		if err := RequireOpen(run, item, false, false); err != nil {
			return "", err
		}
		if attempt["ok"] == true && attempt["pinned_oid"] == item["head_sha"] && attempt["spec_version"] != item["spec_version"] {
			return "", vocab.NewError("stage", "SPEC_VERSION_CONFLICT", sid)
		}
		pending, _ = attempt["pinned_oid"].(string)
	}
	if pending == "" || attempt["ok"] != true || pending != attempt["pinned_oid"] || pending != item["head_sha"] || attempt["spec_version"] != item["spec_version"] {
		return "", vocab.NewError("stage", "NO_VERIFIED_ROUND", sid)
	}
	return pending, nil
}

func publishStage(repo string, state *State, run, item map[string]any, ref string) (string, error) {
	if err := RequireRunOpen(run, "stage"); err != nil {
		return "", err
	}
	attempt := Latest(item)
	_, existing := stagedValues(item)
	pending, err := verifiedStage(run, item, attempt, existing)
	if err != nil {
		return "", err
	}
	if _, err := CheckedStage(repo, run, item, false); err != nil {
		return "", err
	}
	if _, err := AuditCandidate(repo, run, item, attempt); err != nil {
		return "", err
	}
	if existing == "" {
		item["pending_stage"] = pending
		if _, err := SaveRun(state, run); err != nil {
			return "", err
		}
	}
	if err := PublishRef(repo, ref, pending); err != nil {
		return "", err
	}
	item["staged_oid"], item["staged_round_id"], item["pending_stage"] = pending, attempt["round_id"], nil
	_, err = SaveRun(state, run)
	return pending, err
}

// Stage requires the caller's slice lock. A pending record must survive a
// crash between reference publication and the final snapshot.
func Stage(repo string, state *State, runID, sid string) (map[string]any, error) {
	run, err := state.Run(runID, true)
	if err != nil {
		return nil, err
	}
	item, err := ItemFor(run, sid)
	if err != nil {
		return nil, err
	}
	if item["pending_recast"] != nil {
		return nil, vocab.NewError("stage", "RECAST_INTERRUPTED", sid)
	}
	rebase, err := PendingRebase(item)
	if err != nil {
		return nil, err
	}
	if rebase != nil {
		return nil, vocab.NewError("stage", "REBASE_INTERRUPTED", sid)
	}
	staged, _ := stagedValues(item)
	ref := StagedRef(runID, sid)
	if staged == "" {
		staged, err = publishStage(repo, state, run, item, ref)
		if err != nil {
			return nil, err
		}
	}
	if run["landed"] == nil {
		actual, err := RefOID(repo, ref)
		if err != nil {
			return nil, err
		}
		if actual != staged {
			return nil, stageMismatch(ref)
		}
	}
	return map[string]any{"ok": true, "run_id": runID, "slice_id": sid, "staged": true, "staged_oid": staged, "staged_ref": ref, "round_id": item["staged_round_id"]}, nil
}
