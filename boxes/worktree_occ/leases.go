package worktree_occ

import (
	"errors"
	"path/filepath"
	"reflect"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func requestRun(runs []map[string]any, id string) map[string]any {
	for _, run := range runs {
		if leaseObject(run["request"])["request_id"] == id {
			return run
		}
	}
	return nil
}

func checkFingerprint(request map[string]any, id, fingerprint string) error {
	if request["sha256"] != fingerprint {
		return vocab.NewError("lease", "REQUEST_CONFLICT", id)
	}
	return nil
}

// The run is the durable admission. A failed projection or cleanup must not
// strand a fresh ticket. A conflicting authoritative request still fails.
func publishSubmit(locks *Locks, run map[string]any, result worktree.SubmitResult, indexed bool) (*worktree.SubmitResult, error) {
	var warnings []string
	s := locks.state
	if result.Replayed {
		if warning := ProjectLeases(s, run); warning != "" {
			warnings = append(warnings, warning)
		}
	} else {
		warning, err := SaveRun(s, run)
		if err != nil {
			return nil, err
		}
		if warning != "" {
			warnings = append(warnings, warning)
		}
		if err := RetireReportedAbsorbed(locks, leaseText(run["target_ref"]), leaseText(run["instance_id"]), leaseText(run["run_id"])); err != nil {
			warnings = append(warnings, "RECEIPT_RETIRE_FAILED:"+indexWarning(err))
		}
	}
	if !indexed {
		if err := s.IndexRequest(leaseObject(run["request"])); err != nil {
			var domain *vocab.BbxError
			if errors.As(err, &domain) {
				return nil, err
			}
			warnings = append(warnings, "REQUEST_INDEX_WRITE_FAILED:"+indexWarning(err))
		}
	}
	result.LeaseIndexWarning = nil
	if len(warnings) > 0 {
		note := strings.Join(warnings, " ")
		result.LeaseIndexWarning = &note
	}
	return &result, nil
}

func indexedRun(s *State, index map[string]any, target, id, fingerprint string) (map[string]any, *worktree.SubmitResult, error) {
	if err := checkFingerprint(index, id, fingerprint); err != nil {
		return nil, nil, err
	}
	result, err := staticReceipt(index, id, target)
	if err != nil {
		return nil, nil, err
	}
	rid, err := vocab.ParseRunID(result.RunID, "")
	if err != nil {
		return nil, nil, err
	}
	dir, err := s.Subdir(vocab.RunLocksSubdir, false)
	if err != nil {
		return nil, nil, err
	}
	run, err := ReadJSON(filepath.Join(dir, string(rid)+".json"))
	if err != nil {
		return nil, nil, err
	}
	if run == nil {
		return nil, &result, nil
	}
	if !reflect.DeepEqual(run["request"], index) || run["run_id"] != result.RunID {
		return nil, nil, invalidReceipt(result.RunID)
	}
	return run, nil, nil
}

func replayRequest(locks *Locks, target, id, fingerprint string) (*worktree.SubmitResult, error) {
	s := locks.state
	path, err := s.RequestPath(id, false)
	if err != nil {
		return nil, err
	}
	index, err := ReadJSON(path)
	if err != nil {
		return nil, err
	}
	var run map[string]any
	if index != nil {
		var receipt *worktree.SubmitResult
		run, receipt, err = indexedRun(s, index, target, id, fingerprint)
		if err != nil || receipt != nil {
			return receipt, err
		}
	} else {
		hot, err := s.HotRuns()
		if err != nil {
			return nil, err
		}
		run = requestRun(hot, id)
	}
	archived := run == nil
	if archived {
		cold, err := s.IterArchivedRuns()
		if err != nil {
			return nil, err
		}
		run = requestRun(cold, id)
		if run == nil {
			return nil, nil
		}
	}
	if err := checkFingerprint(leaseObject(run["request"]), id, fingerprint); err != nil {
		return nil, err
	}
	if run["target_ref"] != target {
		return nil, invalidReceipt(leaseText(run["run_id"]))
	}
	receipt, err := replayReceipt(run, id)
	if err != nil {
		return nil, err
	}
	if archived {
		return &receipt, nil
	}
	current, err := Instance(s, target)
	if err != nil {
		return nil, err
	}
	if run["instance_id"] != current {
		return &receipt, nil
	}
	if _, err := RequireActiveBranch(s, target, run, nil); err != nil {
		return nil, err
	}
	return publishSubmit(locks, run, receipt, index != nil)
}
