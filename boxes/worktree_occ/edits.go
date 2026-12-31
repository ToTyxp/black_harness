package worktree_occ

import (
	"bytes"
	"slices"
	"strconv"
	"strings"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

// Entry describes a file from ls-tree, never from the live working directory.
type Entry struct {
	Mode, OID string
	Size      int
}

const regularMode = "100644"

func IsRegular(mode string) bool { return mode == regularMode || mode == "100755" }

// Entries lists the complete frozen tree for nil paths. A non-nil empty list
// explicitly requests no paths. Literal filenames can contain tabs and newlines.
func Entries(repo, base string, paths []string) (map[string]Entry, error) {
	args := []string{"ls-tree", "-rlz", base}
	if paths != nil {
		if len(paths) == 0 {
			return map[string]Entry{}, nil
		}
		args = append([]string{"--literal-pathspecs", "ls-tree", "-lz", base, "--"}, paths...)
	}
	data, err := Output(repo, args...)
	if err != nil {
		return nil, err
	}
	return parseTreeEntries(data)
}

func parseTreeEntries(data []byte) (map[string]Entry, error) {
	result := make(map[string]Entry)
	for record := range bytes.SplitSeq(data, []byte{0}) {
		if len(record) == 0 {
			continue
		}
		meta, name, found := bytes.Cut(record, []byte{'\t'})
		fields := strings.Fields(string(meta))
		if !found || len(fields) != 4 {
			return nil, vocab.NewError("git", "GIT_FAILED", "Invalid ls-tree record")
		}
		if fields[1] == "tree" {
			continue
		}
		entry := Entry{Mode: fields[0], OID: fields[2]}
		if fields[3] != "-" {
			size, err := strconv.Atoi(fields[3])
			if err != nil {
				return nil, vocab.NewError("git", "GIT_FAILED", err.Error())
			}
			entry.Size = size
		}
		result[string(name)] = entry
	}
	return result, nil
}

// Manifest projects one deliverable per path, preserving request order.
func Manifest(edits []batchedits.BatchEdit) []map[string]any {
	ops := map[string]string{"create": "add", "replace": "modify", "edit": "modify", "delete": "delete", "rename": "rename"}
	seen := make(map[string]bool)
	items := make([]map[string]any, 0, len(edits))
	for _, edit := range edits {
		if seen[edit.Path] {
			continue
		}
		seen[edit.Path] = true
		item := runner.DeliverableItem{Path: edit.Path, Op: ops[edit.Op], FromPath: edit.FromPath}
		var from any
		if item.FromPath != nil {
			from = *item.FromPath
		}
		items = append(items, map[string]any{"path": item.Path, "op": item.Op, "from_path": from})
	}
	return items
}

type FileUpdate struct {
	Mode string
	Data []byte
}

// Apply checks both endpoints against the same frozen scope before returning
// a delta. Writing objects and publishing refs are the caller's responsibility.
func Apply(repo, base string, edits []batchedits.BatchEdit, scope map[string]any) ([]string, map[string]FileUpdate, error) {
	paths := make([]string, 0, len(edits))
	for _, edit := range edits {
		paths = append(paths, edit.Path)
		if edit.FromPath != nil {
			paths = append(paths, *edit.FromPath)
		}
	}
	slices.Sort(paths)
	files, err := Entries(repo, base, slices.Compact(paths))
	if err != nil {
		return nil, nil, err
	}
	return applyFrozenEntries(repo, files, edits, scope)
}

func applyFrozenEntries(repo string, files map[string]Entry, edits []batchedits.BatchEdit, scope map[string]any) ([]string, map[string]FileUpdate, error) {
	sources := make(map[string][]byte)
	modes := make(map[string]string)
	for _, e := range edits {
		paths := []string{e.Path}
		if e.FromPath != nil {
			paths = []string{*e.FromPath, e.Path}
		}
		for _, path := range paths {
			if err := hooks.CheckPath(path, scope); err != nil {
				code := "GIT_FENCE_DENY"
				if strings.HasPrefix(err.Error(), "Protected path:") {
					code = "PROTECTED_PATH"
				}
				return nil, nil, vocab.NewError("audit", code, err.Error())
			}
			entry, exists := files[path]
			if _, loaded := sources[path]; !exists || loaded {
				continue
			}
			if !IsRegular(entry.Mode) {
				return nil, nil, vocab.NewError("audit", "GIT_FENCE_DENY", path)
			}
			data, err := Output(repo, "cat-file", "blob", entry.OID)
			if err != nil {
				return nil, nil, err
			}
			sources[path] = data
		}
		modes[e.Path] = regularMode
		if src, ok := files[paths[0]]; ok {
			modes[e.Path] = src.Mode
		}
	}
	updated, err := batchedits.ApplyBatchEdits(sources, edits)
	if err != nil {
		return nil, nil, vocab.NewError("audit", "INVALID_EDITS", err.Error())
	}
	removed := []string{}
	for p := range sources {
		if _, ok := updated[p]; !ok {
			removed = append(removed, p)
		}
	}
	slices.Sort(removed)
	writes := make(map[string]FileUpdate, len(updated))
	for p, data := range updated {
		writes[p] = FileUpdate{Mode: modes[p], Data: data}
	}
	return removed, writes, nil
}
