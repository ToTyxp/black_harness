package worktree_occ

import (
	"os"
	"path/filepath"
	"strings"

	"bbx-go/vocab"
)

func recastRecord(repo string, run, item map[string]any, reason string) (map[string]any, error) {
	imported, err := RefOID(repo, ImportedRef(roundText(run["run_id"]), roundText(item["slice_id"])))
	if err != nil {
		return nil, err
	}
	source := "ledger"
	if imported == item["head_sha"] {
		source = "imported_ref"
	}
	return map[string]any{"archive": nil, "reason": reason, "previous_head_sha": item["head_sha"], "previous_head_source": source}, nil
}

func resetRecast(run, item, pending map[string]any, imported string) {
	if imported != "" {
		pending["abandoned_imported_oid"] = imported
	}
	previous := Latest(item)
	if previous["state"] == "started" {
		previous["state"], previous["ok"], previous["reason"] = "finished", false, "SLICE_RECAST"
	}
	item["pending_recast"], item["pending_rebase"], item["pending_f3_rebase"] = nil, nil, nil
	item["head_sha"], item["session_id"] = SliceBase(run, item), nil
	item["generation"] = roundInt(item["generation"]) + 1
	item["recast_after_round_id"] = previous["round_id"]
	item["recasts"] = append(roundList(item["recasts"]), pending)
}

func matchesRecastRecord(repo, rid, sid string, item, pending map[string]any, staged string) (bool, error) {
	if pending["previous_head_sha"] != item["head_sha"] || roundText(pending["old_staged_oid"]) != staged || pending["old_staged_round_id"] != item["staged_round_id"] {
		return false, nil
	}
	switch pending["previous_head_source"] {
	case "imported_ref":
		oid, err := RefOID(repo, ImportedRef(rid, sid))
		if err != nil || oid != pending["previous_head_sha"] {
			return false, err
		}
	case "ledger":
	default:
		return false, nil
	}
	if archive := roundText(pending["archive"]); archive != "" {
		info, err := os.Lstat(archive)
		if filepath.Dir(archive) != filepath.Dir(roundText(item["wt_real"])) || !strings.HasPrefix(filepath.Base(archive), ".recast-") ||
			err == nil && info.Mode()&os.ModeSymlink != 0 {
			return false, nil
		}
	}
	return true, nil
}

// Recast withdraws a settled draft under the caller's slice transaction.
// The journal must be saved before retiring a staged ref.
func Recast(repo string, state *State, run map[string]any, sid, reason string, fence func(string) error) (map[string]any, error) {
	item := roundObject(roundObject(run["slices"])[sid])
	if item == nil {
		return nil, vocab.NewError("state", "SLICE_NOT_FOUND", sid)
	}
	if err := RequireIdle(item); err != nil {
		return nil, err
	}
	if err := PrepareManual(run, item); err != nil {
		return nil, err
	}
	rebase, err := PendingRebase(item)
	if err != nil {
		return nil, err
	}
	if err := RequireOpen(run, item, rebase != nil, true); err != nil {
		return nil, err
	}
	validate := RecastReady
	if item["ready"] == true {
		validate = validateRecast
	}
	if err := validate(repo, state, run, sid, item, fence); err != nil {
		return nil, err
	}
	staged, imported, err := recastSource(repo, run, item, rebase)
	if err != nil {
		return nil, err
	}
	return withdrawDraft(repo, state, run, item, rebase, staged, imported, reason)
}

func withdrawDraft(repo string, state *State, run, item, rebase map[string]any, staged, imported, reason string) (map[string]any, error) {
	rid, sid := roundText(run["run_id"]), roundText(item["slice_id"])
	pending := roundObject(item["pending_recast"])
	if pending != nil {
		ok, err := matchesRecastRecord(repo, rid, sid, item, pending, staged)
		if err != nil {
			return nil, err
		}
		if !ok {
			return nil, vocab.NewError("recast", "RECAST_INTERRUPTED", sid)
		}
	} else {
		var err error
		pending, err = recastRecord(repo, run, item, reason)
		if err != nil {
			return nil, err
		}
		if staged != "" {
			pending["old_staged_oid"], pending["old_staged_round_id"] = staged, item["staged_round_id"]
			item["pending_recast"] = pending
			if _, err := SaveRun(state, run); err != nil {
				return nil, err
			}
		}
	}
	if staged != "" {
		if err := Retire(repo, run, item, staged); err != nil {
			return nil, err
		}
	}
	if rebase != nil {
		pending["abandoned_rebase"] = rebase
	}
	resetRecast(run, item, pending, imported)
	if _, err := SaveRun(state, run); err != nil {
		return nil, err
	}
	receipt := map[string]any{"run_id": rid, "slice_id": sid, "head_sha": item["head_sha"]}
	for key, value := range pending {
		receipt[key] = value
	}
	return receipt, nil
}
