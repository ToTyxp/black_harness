package worktree_occ

import (
	"bytes"
	"slices"
	"strconv"
	"strings"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/vocab"
)

// A textual resolution must use the exact merge stages at the same path in
// the parent, target and candidate. Mode changes and renamed sides cannot
// supply a reliable target anchor.
type conflictStage struct{ mode, oid string }
type conflictFile struct {
	path   string
	stages [3]conflictStage
}

func nonTextConflict(path string) error {
	return vocab.NewError("rebase", "REBASE_NON_TEXT_CONFLICT", path)
}

func mergeStages(raw []byte, commit string) ([]conflictFile, error) {
	positions := map[string]int{}
	var files []conflictFile
	_, stages, _ := bytes.Cut(raw, []byte{0})
	for record := range bytes.SplitSeq(stages, []byte{0}) {
		if len(record) == 0 {
			break
		}
		metadata, name, ok := strings.Cut(string(record), "\t")
		fields := strings.Fields(metadata)
		if !ok || len(fields) != 3 {
			return nil, nonTextConflict(commit)
		}
		index, err := strconv.Atoi(fields[2])
		if err != nil || index < 1 || index > 3 {
			return nil, nonTextConflict(name)
		}
		pos, exists := positions[name]
		if !exists {
			pos = len(files)
			positions[name] = pos
			files = append(files, conflictFile{path: name})
		}
		files[pos].stages[index-1] = conflictStage{fields[0], fields[1]}
	}
	if len(files) == 0 {
		return nil, nonTextConflict(commit)
	}
	return files, nil
}

func conflictDocument(repo string, f conflictFile, trees [3]map[string]Entry) (map[string]any, error) {
	document := map[string]any{"path": f.path}
	for i, side := range []string{"base", "target", "candidate"} {
		entry, exists := trees[i][f.path]
		if f.stages[i] != (conflictStage{entry.Mode, entry.OID}) || i > 0 && !exists || exists && entry.Mode != f.stages[1].mode {
			return nil, nonTextConflict(f.path)
		}
		if !exists {
			document[side] = ""
			continue
		}
		text, err := ContextTextBlob(repo, entry)
		if err != nil {
			return nil, err
		}
		if text == nil || i == 1 && *text == "" {
			return nil, nonTextConflict(f.path)
		}
		document[side] = *text
	}
	return document, nil
}

func textConflicts(repo string, raw []byte, parent, tip, commit string, manifest []map[string]any) ([]any, error) {
	files, err := mergeStages(raw, commit)
	if err != nil {
		return nil, err
	}
	paths := make([]string, len(files))
	for i, f := range files {
		paths[i] = f.path
	}
	slices.Sort(paths)
	var trees [3]map[string]Entry
	for i, rev := range []string{parent, tip, commit} {
		trees[i], err = Entries(repo, rev, paths)
		if err != nil {
			return nil, err
		}
	}
	edits := map[string]bool{}
	for _, row := range manifest {
		if row["op"] == "add" || row["op"] == "modify" {
			edits[roundText(row["path"])] = true
		}
	}
	conflicts := make([]any, 0, len(files))
	for _, f := range files {
		if !edits[f.path] {
			return nil, nonTextConflict(f.path)
		}
		document, err := conflictDocument(repo, f, trees)
		if err != nil {
			return nil, err
		}
		conflicts = append(conflicts, document)
	}
	_, err = EncodeContext(conflicts, modelpolicy.GetWorkerContextPolicy().MaxInitialBytes)
	return conflicts, err
}

func conflictPaths(conflicts []any) []string {
	paths := make([]string, 0, len(conflicts))
	for _, row := range conflicts {
		paths = append(paths, roundText(roundObject(row)["path"]))
	}
	return paths
}

// Rebase replay returns a tree, retaining the unresolved file records for the
// worker. Normal landing creates a commit through its own publication path.
func rebaseMerge(repo, tip, parent, commit string, scope map[string]any, manifest []map[string]any) (string, []any, error) {
	merged, err := MergeTree(repo, true, "-z", "--merge-base="+parent, tip, commit)
	if err != nil {
		return "", nil, err
	}
	return checkedRebaseTree(repo, tip, parent, commit, scope, manifest, merged)
}

func checkedRebaseTree(repo, tip, parent, commit string, scope map[string]any, manifest []map[string]any, merged GitResult) (string, []any, error) {
	if merged.ReturnCode != 0 && merged.ReturnCode != 1 {
		detail := strings.TrimSpace(string(merged.Stderr))
		if detail == "" {
			detail = "merge-tree"
		}
		failure := vocab.NewError("git", "GIT_FAILED", detail)
		failure.ExitCode = merged.ReturnCode
		return "", nil, failure
	}
	first, _, _ := strings.Cut(string(merged.Stdout), "\x00")
	tree := strings.TrimSpace(first)
	if merged.ReturnCode == 0 {
		return tree, []any{}, CheckReplayTree(repo, tip, commit, tree, scope, true)
	}
	conflicts, err := textConflicts(repo, merged.Stdout, parent, tip, commit, manifest)
	if err != nil {
		return "", nil, err
	}
	delta, err := Changes(repo, tip, tree)
	if err != nil {
		return "", nil, err
	}
	return tree, conflicts, CheckMergedPython(repo, commit, delta, true, conflictPaths(conflicts))
}
