package worktree_occ

import (
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type mergeFiles struct {
	path, pendingPath string
	previous, pending map[string]any
}

func (m mergeFiles) record() map[string]any {
	if m.previous != nil {
		return m.previous
	}
	return m.pending
}

func readMergePair(records, key string) (mergeFiles, error) {
	m := mergeFiles{path: filepath.Join(records, key+".json"), pendingPath: filepath.Join(records, "."+key+".pending")}
	var err error
	m.previous, err = ReadMerge(m.path)
	if err == nil {
		m.pending, err = ReadMerge(m.pendingPath)
	}
	for _, row := range []map[string]any{m.previous, m.pending} {
		if row == nil {
			continue
		}
		for _, field := range []string{"target_ref", "instance_id", "verified_sha"} {
			if _, ok := row[field].(string); !ok {
				return m, mergeConflict(key)
			}
		}
	}
	return m, err
}

func latestReceipt(history []worktree.MergeReceipt) (worktree.MergeReceipt, error) {
	var latest worktree.MergeReceipt
	var best int64
	for _, r := range history {
		info, err := os.Stat(r.MergeRecord)
		if err != nil {
			return latest, err
		}
		stamp := info.ModTime().UnixNano()
		if latest.MergeRecord == "" || stamp > best || stamp == best && r.MergeRecord > latest.MergeRecord {
			best, latest = stamp, r
		}
	}
	return latest, nil
}

func retryIdentity(records string, expected mergeIdentity, legacy mergeFiles) (mergeIdentity, mergeFiles, error) {
	history, err := MergeReceipts(records, expected.target, expected.verified)
	if err != nil {
		return expected, legacy, err
	}
	if len(history) != 0 {
		latest, err := latestReceipt(history)
		if err == nil {
			expected.instance = latest.InstanceID
			legacy, err = readMergePair(records, strings.TrimSuffix(filepath.Base(latest.MergeRecord), ".json"))
		}
		return expected, legacy, err
	}
	if legacy.pending["target_ref"] == expected.target {
		expected = mergeOwner(legacy.pending)
	}
	return expected, legacy, nil
}

func mergeRecords(records, target, identity, verified, tip string) (mergeFiles, error) {
	expected := mergeIdentity{target, identity, verified}
	legacy, err := readMergePair(records, verified)
	if err != nil {
		return legacy, err
	}
	if identity == "" && tip == "" {
		expected, legacy, err = retryIdentity(records, expected, legacy)
		if err != nil {
			return legacy, err
		}
	}
	foreign := false
	for _, row := range []map[string]any{legacy.previous, legacy.pending} {
		if row != nil && mergeOwner(row) != expected {
			if identity == "" && tip != "" && row["target_ref"] != target {
				return legacy, mergeConflict(verified)
			}
			foreign = true
		}
	}
	selected := legacy
	if identity != "" || tip != "" && foreign {
		pair, err := readMergePair(records, QualifiedMergeKey(expected.target, expected.instance, expected.verified))
		if err != nil {
			return pair, err
		}
		if pair.record() != nil || foreign {
			selected = pair
		}
	}
	for _, row := range []map[string]any{selected.previous, selected.pending} {
		if row == nil {
			continue
		}
		owner := mergeOwner(row)
		if owner.target != target || owner.verified != verified {
			return selected, mergeConflict(verified)
		}
		if owner.instance != expected.instance {
			return selected, vocab.NewError("merge", "BRANCH_INSTANCE_MISMATCH", target)
		}
	}
	return selected, nil
}

// Count only publication receipts contained by the verified commit. A run
// for a previous instance cannot contribute evidence to this merge.
func mergeDispositions(repo string, state *State, runs map[string]map[string]any, identity, verified string) (map[string]map[string]string, error) {
	result := map[string]map[string]string{}
	for _, id := range slices.Sorted(maps.Keys(runs)) {
		run := runs[id]
		if run["instance_id"] != identity {
			continue
		}
		pending, err := PendingLanding(run)
		if err != nil {
			return nil, err
		}
		if pending != nil {
			included, err := Ancestor(repo, pending["landed_oid"].(string), verified)
			if err != nil {
				return nil, err
			}
			if included {
				if err := finishLanding(repo, state, run, pending); err != nil {
					return nil, err
				}
			}
		}
		last, _ := run["landed"].(map[string]any)
		if last == nil {
			last, _ = run["partial_landed"].(map[string]any)
		}
		oid, _ := last["landed_oid"].(string)
		if oid == "" {
			continue
		}
		included, err := Ancestor(repo, oid, verified)
		if err != nil {
			return nil, err
		}
		if !included {
			continue
		}
		heads, _ := last["slice_heads"].(map[string]any)
		rows := map[string]string{}
		for _, sid := range publicationIDs(run["planned_slices"]) {
			rows[sid] = "coordinator_resolved"
			if _, ok := heads[sid]; ok {
				rows[sid] = "engine_landed"
			}
		}
		result[id] = rows
	}
	return result, nil
}
