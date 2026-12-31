package worktree_occ

import (
	"maps"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func auditedRebaseRound(row map[string]any, oid string, generation int, recovery bool) bool {
	n, _ := row["generation"].(int)
	commits, _ := row["full_commits"].([]any)
	return row["fence_ok"] == true && row["state"] == "finished" && n > 0 && n <= generation && (recovery || n == generation) && row["head_sha"] == oid && len(commits) == 1 && commits[0] == oid
}

func findRebaseSource(item map[string]any, base, source string, generation int) (map[string]any, map[string]any, error) {
	_, recovery := item["recovery"]
	for _, raw := range slices.Backward(item["rounds"].([]any)) {
		row := roundObject(raw)
		if row["pinned_oid"] != source || row["fence_ok"] != true || row["base_sha"] != base {
			continue
		}
		original, err := Exporter(item, row)
		if err != nil {
			return nil, nil, err
		}
		if IsExport(original) && SpecFollows(original, row) && SpecFollows(row, item) &&
			auditedRebaseRound(original, source, generation, recovery) && auditedRebaseRound(row, source, generation, recovery) {
			return row, original, nil
		}
		break
	}
	return nil, nil, vocab.NewError("rebase", "CANDIDATE_MISMATCH", roundText(item["slice_id"]))
}

func replayRebase(repo string, run, item map[string]any, target, base, source string, protect []string) (map[string]any, error) {
	result := map[string]any{}
	if source == base {
		return result, nil
	}
	generation := item["generation"].(int)
	pending, err := PendingRebase(item)
	if err != nil {
		return nil, err
	}
	if pending != nil {
		generation = pending["generation"].(int) - 1
	}
	attempt, original, err := findRebaseSource(item, base, source, generation)
	if err != nil {
		return nil, err
	}
	if _, err := AuditCandidate(repo, run, item, attempt); err != nil {
		return nil, err
	}
	if err := CheckInlineExport(repo, original); err != nil {
		return nil, err
	}
	rows := roundObject(original["turn"])["deliverables"].([]any)
	manifest := make([]map[string]any, len(rows))
	for i, row := range rows {
		manifest[i] = roundObject(row)
	}
	scope := roundObject(roundObject(item["spec"])["scope"])
	tree, conflicts, err := rebaseMerge(repo, target, base, source, scope, manifest)
	if err != nil {
		return nil, err
	}
	return replayHandoff(repo, target, tree, manifest, conflicts, item, attempt, protect)
}

// The merged clean paths keep the original edit provenance. Conflict paths
// will be pinned against the target when the worker receives the new context.
func replayHandoff(repo, target, tree string, manifest []map[string]any, conflicts []any, item, attempt map[string]any, protect []string) (map[string]any, error) {
	result := map[string]any{}
	scope := roundObject(roundObject(item["spec"])["scope"])
	resolved := conflictPaths(conflicts)
	deliverables, err := ReplayManifest(repo, target, tree, manifest, resolved, scope)
	if err != nil {
		return nil, err
	}
	if err := CheckProtection(repo, roundText(item["slice_id"]), target, tree, protect); err != nil {
		return nil, err
	}
	result["dynamic_read_pins"] = []any{}
	if err := InheritPins(result, attempt, resolved); err != nil {
		return nil, err
	}
	prior := make([]any, len(deliverables))
	for i, row := range deliverables {
		prior[i] = maps.Clone(row)
	}
	result["prior_deliverables"] = prior
	if len(conflicts) > 0 {
		result["rebase_conflicts"], result["conflict_tree"] = conflicts, tree
	} else {
		result["replay_tree"] = tree
	}
	return result, nil
}

func auditDisplacedHead(repo string, run, item map[string]any) error {
	base, head := SliceBase(run, item), roundText(item["head_sha"])
	if head == base {
		return nil
	}
	_, original, err := findRebaseSource(item, base, head, item["generation"].(int))
	if err != nil {
		return err
	}
	return AuditExportRetirement(repo, run, item, original)
}

// SettleImport records ownership durably before restoring the imported ref.
func SettleImport(repo string, state *State, run, item, recovering map[string]any) error {
	if pending, err := PendingRebase(item); err != nil || pending != nil {
		return err
	}
	imported, err := InterruptedImport(repo, run, item)
	if err != nil || imported == "" || imported == recovering["pinned_oid"] {
		return err
	}
	return restoreDisplaced(repo, state, run, item, imported)
}

func restoreDisplaced(repo string, state *State, run, item map[string]any, imported string) error {
	if err := auditDisplacedHead(repo, run, item); err != nil {
		return err
	}
	retired, _ := item["retired_imports"].([]any)
	if !slices.Contains(retired, any(imported)) {
		item["retired_imports"] = append(retired, imported)
		if _, err := SaveRun(state, run); err != nil {
			return err
		}
	}
	if head := roundText(item["head_sha"]); head != SliceBase(run, item) {
		ref := ImportedRef(roundText(run["run_id"]), roundText(item["slice_id"]))
		_, err := Git(repo, "update-ref", "--no-deref", ref, head, imported)
		return err
	}
	return nil
}

func recastSource(repo string, run, item, pending map[string]any) (string, string, error) {
	if pending != nil {
		if _, err := validatePendingReplay(repo, run, item, pending, true); err != nil {
			return "", "", err
		}
	}
	staged, imported, err := StageRecastSource(repo, run, item, pending)
	if err == nil && pending == nil && imported != "" {
		err = auditDisplacedHead(repo, run, item)
	}
	return staged, imported, err
}

func resumeRebase(repo string, run, item, pending map[string]any, protect []string) (map[string]any, error) {
	target, err := validatePendingReplay(repo, run, item, pending, false)
	if err != nil {
		return nil, err
	}
	prev, err := ResumeExport(repo, run, item)
	if err != nil {
		return nil, err
	}
	if prev == nil {
		return replayRebase(repo, run, item, target, SliceBase(run, item), roundText(item["head_sha"]), protect)
	}
	return resumeRebaseTree(repo, target, item, prev, protect)
}

func resumeRebaseTree(repo, target string, item, prev map[string]any, protect []string) (map[string]any, error) {
	oid := roundText(prev["pinned_oid"])
	if err := CheckProtection(repo, roundText(item["slice_id"]), target, oid, protect); err != nil {
		return nil, err
	}
	tree, err := Line(repo, "rev-parse", oid+"^{tree}")
	if err != nil {
		return nil, err
	}
	return map[string]any{
		"replay_tree":        tree,
		"prior_deliverables": cloneReplayRows(roundObject(prev["turn"])["deliverables"]),
		"dynamic_read_pins":  cloneReplayRows(prev["dynamic_read_pins"]),
	}, nil
}

// Pins and manifest rows contain scalar wire values. Each resumed round
// owns its row maps and cannot edit the previous round's evidence.
func cloneReplayRows(raw any) []any {
	rows := roundList(raw)
	cloned := make([]any, len(rows))
	for i, entry := range rows {
		cloned[i] = maps.Clone(roundObject(entry))
	}
	return cloned
}

// RebasePrepare leaves the old base and staged ref intact until the
// replacement has passed audit and RebaseFinish can retire the old evidence.
func RebasePrepare(repo string, run, item map[string]any, snapshot worktree.BranchInstanceSnapshot) (map[string]any, error) {
	protect, err := PublicationProtection(run, snapshot)
	if err != nil {
		return nil, err
	}
	pending, err := PendingRebase(item)
	if err != nil {
		return nil, err
	}
	if pending != nil {
		return resumeRebase(repo, run, item, pending, protect)
	}
	base, source := SliceBase(run, item), roundText(item["head_sha"])
	ref := roundText(run["target_ref"])
	target, err := RefOID(repo, ref)
	if err != nil {
		return nil, err
	}
	if target != "" {
		forward, err := Ancestor(repo, base, target)
		if err != nil {
			return nil, err
		}
		if !forward {
			target = ""
		}
	}
	if target == "" {
		return nil, vocab.NewError("rebase", "INVALID_REBASE_TARGET", ref)
	}
	if target == base {
		return nil, vocab.NewError("rebase", "REBASE_TARGET_UNCHANGED", target)
	}
	staged, err := RebaseSource(repo, run, item)
	if err != nil {
		return nil, err
	}
	replay, err := replayRebase(repo, run, item, target, base, source, protect)
	if err != nil {
		return nil, err
	}
	digest, err := Digest(item["spec"])
	if err != nil {
		return nil, err
	}
	generation := item["generation"].(int) + 1
	item["generation"] = generation
	item["pending_f3_rebase"] = map[string]any{
		"old_base_sha": base, "old_head_sha": source, "target_tip": target, "old_staged_oid": budgetValue(roundOptionOrNil(staged)),
		"generation": generation, "spec_version": item["spec_version"], "spec_sha256": digest,
	}
	return replay, nil
}

func roundOptionOrNil(value string) *string {
	if value == "" {
		return nil
	}
	return &value
}

func RebaseFinish(repo string, run, item, attempt map[string]any) error {
	pending, err := PendingRebase(item)
	if err != nil {
		return err
	}
	if attempt["fence_ok"] != true || roundText(attempt["pinned_oid"]) == "" {
		return nil
	}
	if pending["target_tip"] != attempt["base_sha"] || attempt["pinned_oid"] != attempt["head_sha"] {
		return vocab.NewError("rebase", "CANDIDATE_MISMATCH", roundText(item["slice_id"]))
	}
	if err := Retire(repo, run, item, roundText(pending["old_staged_oid"])); err != nil {
		return err
	}
	history, _ := item["rebases"].([]any)
	item["rebases"] = append(history, pending)
	item["base_sha"], item["head_sha"], item["pending_f3_rebase"] = attempt["base_sha"], attempt["head_sha"], nil
	return nil
}
