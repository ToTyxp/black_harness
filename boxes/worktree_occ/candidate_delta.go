package worktree_occ

import (
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

func candidateFence(phase string, err error) error {
	var domain *vocab.BbxError
	if errors.As(err, &domain) {
		return err
	}
	return vocab.NewError(phase, "GIT_FENCE_DENY", err.Error())
}

func candidateOperations(raw any, scope map[string]any, phase string, legacy bool) (map[string]string, error) {
	rows := candidateList(raw)
	items, err := runner.ParseDeliverables(rows, false)
	if err != nil {
		return nil, vocab.NewError("audit", "DELIVERABLES_INVALID", err.Error())
	}
	out := map[string]string{}
	for i, item := range items {
		type endpoint struct{ path, op string }
		endpoints := []endpoint{{item.Path, item.Op}}
		var source any
		if item.Op == "rename" {
			source = *item.FromPath
			endpoints = []endpoint{{*item.FromPath, "delete"}, {item.Path, "add"}}
		}
		if !legacy && !reflect.DeepEqual(rows[i], map[string]any{"path": item.Path, "op": item.Op, "from_path": source}) {
			return nil, vocab.NewError("audit", "DELIVERABLES_INVALID", "Noncanonical deliverables")
		}
		for _, point := range endpoints {
			if _, found := out[point.path]; found {
				return nil, vocab.NewError("audit", "DELIVERABLES_INVALID", "Repeated endpoint: "+point.path)
			}
			if err := hooks.CheckPath(point.path, scope); err != nil {
				if strings.HasPrefix(err.Error(), "Protected path:") {
					return nil, vocab.NewError(phase, "PROTECTED_PATH", err.Error())
				}
				return nil, candidateFence(phase, err)
			}
			out[point.path] = point.op
		}
	}
	return out, nil
}

func candidateDiff(repo, base, tree string) ([]byte, error) {
	return Output(repo, "diff-tree", "-r", "--raw", "--no-commit-id", "--no-abbrev", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", base, tree)
}

func regularChange(old, new, op string) bool {
	return op != "" && (old == "000000" || IsRegular(old)) && (new == "000000" || IsRegular(new)) && (op != "modify" || old == new)
}

func rawCandidateDelta(repo, base, tree string) (map[string]any, error) {
	raw, err := candidateDiff(repo, base, tree)
	if err != nil {
		return nil, err
	}
	delta := map[string]any{}
	ops := map[string]string{"A": "add", "M": "modify", "D": "delete"}
	// Git's --no-renames format contains one path per NUL-delimited header.
	rest := string(raw)
	for rest != "" {
		header, tail, _ := strings.Cut(rest, "\x00")
		path, next, _ := strings.Cut(tail, "\x00")
		fields := strings.Fields(strings.TrimPrefix(header, ":"))
		old, new, source, oid, op := fields[0], fields[1], fields[2], fields[3], ops[fields[4]]
		if !regularChange(old, new, op) {
			return nil, fmt.Errorf("Unexpected operation or mode: %s", path)
		}
		delta[path] = map[string]any{"old_mode": old, "new_mode": new, "op": op, "source_oid": source, "oid": oid}
		rest = next
	}
	return delta, nil
}

func operationAt(delta map[string]any, path string) string {
	row, _ := delta[path].(map[string]any)
	return candidateString(row["op"])
}

// ReplayManifest keeps explicit rename pairs only when both endpoints survive
// the target-relative replay. Unresolved paths belong to conflict resolution.
func ReplayManifest(repo, target, tree string, manifest []map[string]any, conflicts []string, scope map[string]any) ([]map[string]any, error) {
	delta, err := rawCandidateDelta(repo, target, tree)
	if err != nil {
		return nil, candidateFence("rebase", err)
	}
	for _, path := range conflicts {
		delete(delta, path)
	}
	result := []map[string]any{}
	for _, entry := range manifest {
		if entry["op"] != "rename" {
			continue
		}
		from, to := candidateString(entry["from_path"]), candidateString(entry["path"])
		if operationAt(delta, from) == "delete" && operationAt(delta, to) == "add" {
			result = append(result, entry)
			delete(delta, from)
			delete(delta, to)
		}
	}
	for _, path := range slices.Sorted(maps.Keys(delta)) {
		result = append(result, map[string]any{"path": path, "op": operationAt(delta, path), "from_path": nil})
	}
	if len(result) > 0 {
		if _, err := candidateOperations(result, scope, "rebase", false); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func declaredChangesMatch(delta map[string]any, operations map[string]string) bool {
	if len(delta) == 0 || len(delta) != len(operations) {
		return false
	}
	for path, op := range operations {
		if operationAt(delta, path) != op {
			return false
		}
	}
	return true
}

func candidateDelta(repo, base, tree string, manifest any, scope map[string]any) (map[string]any, error) {
	declared, err := candidateOperations(manifest, scope, "audit", false)
	if err != nil {
		return nil, err
	}
	delta, err := rawCandidateDelta(repo, base, tree)
	if err != nil {
		return nil, err
	}
	if !declaredChangesMatch(delta, declared) {
		return nil, errors.New("Empty delta or candidate paths differ from manifest")
	}
	for _, value := range candidateList(manifest) {
		item := value.(map[string]any)
		dest := delta[item["path"].(string)].(map[string]any)
		switch item["op"] {
		case "rename":
			src := delta[item["from_path"].(string)].(map[string]any)
			if src["source_oid"] != dest["oid"] || src["old_mode"] != dest["new_mode"] {
				return nil, errors.New("Rename must preserve the source blob and mode")
			}
			dest["op"], dest["source_oid"], dest["from_path"] = "rename", src["source_oid"], item["from_path"]
		case "add":
			if dest["new_mode"] != "100644" {
				return nil, errors.New("Unexpected create mode")
			}
		}
	}
	return delta, nil
}
