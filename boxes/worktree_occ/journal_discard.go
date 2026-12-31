package worktree_occ

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"bbx-go/vocab"
)

type PendingMerge struct {
	Path, PendingPath string
	Record            map[string]any
}

// Both receipt lookup and journal recovery need the instance identity and
// both ends of the ref transition before deciding what may be discarded.
func hasMergeCoordinates(record map[string]any) bool {
	for _, key := range []string{"target_ref", "instance_id", "verified_sha", "main_before", "main_after"} {
		if value, ok := record[key].(string); !ok || value == "" {
			return false
		}
	}
	return true
}

func historyPath(path string) string {
	return strings.TrimSuffix(path, filepath.Ext(path)) + ".history"
}

func DiscardPending(repo, pending string, record map[string]any) error {
	path := ReceiptPath(pending)
	receipt, err := ReadMerge(path)
	if err != nil {
		return err
	}
	if receipt == nil {
		if err := syscall.Unlink(historyPath(path)); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	return closeJournal(repo, path, pending, record)
}

func DiscardStale(repo, pending string, record map[string]any, tip string) (bool, error) {
	discard, err := staleMerge(repo, record, tip)
	if !discard || err != nil {
		return false, err
	}
	err = DiscardPending(repo, pending, record)
	return err == nil, err
}

func pendingMergePaths(state *State) ([]string, error) {
	dir, err := state.Subdir(vocab.MergesSubdir, false)
	if err != nil {
		return nil, err
	}
	return Scan(dir, ".*.pending", false)
}

// IncludedPendingMerges runs under the policy lock. A destination is read once
// per scan. Only an included publication or a proven losing CAS changes state.
func IncludedPendingMerges(repo string, state *State, targets, destinations []string) ([]PendingMerge, error) {
	paths, err := pendingMergePaths(state)
	if err != nil {
		return nil, err
	}
	slices.Sort(paths)
	tips := map[string]string{}
	var pending []PendingMerge
	for _, path := range paths {
		record, err := ReadMerge(path)
		if err != nil {
			return nil, err
		}
		if len(record) == 0 {
			continue
		}
		dest, ok := record["dest_ref"].(string)
		if !ok {
			dest = vocab.MainRef
		}
		target, _ := record["target_ref"].(string)
		if !slices.Contains(targets, target) && !(dest != vocab.MainRef && slices.Contains(destinations, dest)) {
			continue
		}
		if !hasMergeCoordinates(record) {
			return nil, mergeConflict(path)
		}
		tip, cached := tips[dest]
		if !cached {
			tip, err = RefOID(repo, dest)
			if err != nil {
				return nil, err
			}
			tips[dest] = tip
		}
		if tip == "" {
			continue
		}
		included, err := Ancestor(repo, record["main_after"].(string), tip)
		if err != nil {
			return nil, err
		}
		if included {
			pending = append(pending, PendingMerge{ReceiptPath(path), path, record})
		} else if _, err := DiscardStale(repo, path, record, tip); err != nil {
			return nil, err
		}
	}
	return pending, nil
}
