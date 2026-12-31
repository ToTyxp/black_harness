package worktree_occ

import (
	"cmp"
	"fmt"
	"maps"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

type landingVerify func(repo, tree string, commands []string, parallel *int) (map[string]worktree.VerifyResult, error)
type landingCheck struct{ tree, command string }
type landingChecks struct {
	verify landingVerify
	memo   map[landingCheck]map[string]any
}

func (c landingChecks) failure(repo, tree string, items map[string]any, owners map[string]bool) (map[string]any, error) {
	set := map[string]bool{}
	for sid := range owners {
		row, err := landingAttempt(items[sid].(map[string]any))
		if err != nil {
			return nil, err
		}
		set[row["spec"].(map[string]any)["verify_cmd"].(string)] = true
	}
	commands := slices.Sorted(maps.Keys(set))
	var pending []string
	for _, cmd := range commands {
		if previous, ok := c.memo[landingCheck{tree, cmd}]; !ok {
			pending = append(pending, cmd)
		} else if previous != nil {
			break
		}
	}
	if len(pending) > 0 {
		results, err := c.verify(repo, tree, pending, nil)
		if err != nil {
			return nil, err
		}
		for _, cmd := range pending {
			key := landingCheck{tree, cmd}
			c.memo[key] = nil
			if result := results[cmd]; !result.OK {
				c.memo[key] = map[string]any{"code": "SHARED_MERGE_VERIFY_FAILED", "verify": VerifyDict(result)}
			}
		}
	}
	for _, cmd := range commands {
		if failure := c.memo[landingCheck{tree, cmd}]; failure != nil {
			return failure, nil
		}
	}
	return nil, nil
}

func stagedMembership(run map[string]any, heads map[string]any, handoff bool) ([]string, error) {
	pending := []string{}
	items := run["slices"].(map[string]any)
	for _, sid := range publicationIDs(run["planned_slices"]) {
		if _, ok := heads[sid]; ok {
			continue
		}
		ready, err := Publishable(items[sid].(map[string]any))
		if err != nil {
			return nil, err
		}
		if !ready {
			pending = append(pending, sid)
		}
	}
	if len(pending) > 0 && !handoff {
		return nil, vocab.NewError("land", "SLICES_NOT_STAGED", strings.Join(pending, ", "))
	}
	return pending, nil
}

// preparePass keeps tentative paths private until all obligations succeed.
func (c landingChecks) preparePass(repo string, run map[string]any, current string, handoff bool, known map[string]bool) (map[string]any, map[string]any, map[string]bool, error) {
	base := run["base_sha"].(string)
	prior, _ := run["partial_landed"].(map[string]any)
	previous, _ := prior["landed_oid"].(string)
	if err := RequireLandingAncestor(repo, cmp.Or(previous, base), current); err != nil {
		return nil, nil, nil, err
	}
	heads := map[string]any{}
	priorHeads, _ := prior["slice_heads"].(map[string]any)
	maps.Copy(heads, priorHeads)
	commits := append([]map[string]any{}, commitRows(prior["commit_map"])...)
	pending, err := stagedMembership(run, heads, handoff)
	if err != nil {
		return nil, nil, nil, err
	}
	used, owners := map[string]landedPath{}, pathOwners{}
	if err := priorPaths(repo, base, current, commits, used, owners); err != nil {
		return nil, nil, nil, err
	}
	shared := map[string]bool{}
	for _, file := range publicationIDs(prior["shared_paths_merged"]) {
		shared[file] = true
	}
	items := run["slices"].(map[string]any)
	_, submitted := run["request"]
	checks := []any{}
	conflicts, diagnostics := []string{}, map[string]any{}
	tip := current
	for _, sid := range publicationIDs(run["planned_slices"]) {
		if _, ok := heads[sid]; ok || slices.Contains(pending, sid) {
			continue
		}
		candidate, err := replaySlice(repo, tip, run, items[sid].(map[string]any), used)
		if err != nil {
			failure := handoffConflict(err, handoff)
			if failure == nil {
				return nil, nil, nil, err
			}
			conflicts = append(conflicts, sid)
			diagnostics[sid] = failure
			continue
		}
		overlap, verify, discovered := owners.incrementalOwners(candidate.paths, known, heads, sid, submitted)
		if len(discovered) > 0 {
			return nil, nil, discovered, nil
		}
		if known != nil {
			failed, err := c.failure(repo, candidate.oid, items, verify)
			if err != nil {
				return nil, nil, nil, err
			}
			if failed != nil {
				conflicts = append(conflicts, sid)
				diagnostics[sid] = failed
				continue
			}
		}
		tip, used = candidate.oid, candidate.used
		heads[sid] = tip
		commits = append(commits, map[string]any{"slice_id": sid, "source_oid": candidate.pinned, "landed_oid": tip})
		checks = append(checks, []any{candidate.ref, candidate.pinned})
		maps.Copy(shared, overlap)
		for _, file := range candidate.paths {
			owners.add(file, sid)
		}
	}
	var failure map[string]any
	var landed any
	if current != tip {
		landed = tip
		if known == nil {
			verify := owners.forPaths(shared)
			if submitted {
				for sid := range heads {
					verify[sid] = true
				}
			}
			failure, err = c.failure(repo, tip, items, verify)
			if err != nil {
				return nil, nil, nil, err
			}
		}
	}
	mode := "full"
	if handoff {
		mode = "handoff"
	}
	result := map[string]any{"target_ref": run["target_ref"], "current_tip": current, "landed_oid": landed, "mode": mode, "commit_map": commits, "slice_heads": heads,
		"shared_paths_merged": append([]string{}, slices.Sorted(maps.Keys(shared))...), "partial": len(pending)+len(conflicts) > 0, "advanced": current != tip,
		"pending_slices": pending, "conflicted_slices": conflicts, "staged_checks": checks}
	if len(diagnostics) > 0 {
		result["conflict_diagnostics"] = diagnostics
	}
	return result, failure, nil, nil
}

func (c landingChecks) prepare(repo string, run map[string]any, current string, handoff bool) (map[string]any, error) {
	prepared, failure, _, err := c.preparePass(repo, run, current, handoff, nil)
	if err != nil || failure == nil {
		return prepared, err
	}
	if !handoff {
		result := failure["verify"].(map[string]any)
		if _, submitted := run["request"]; submitted {
			return nil, vocab.NewError("land", result["reason"].(string), result["output_tail"].(string))
		}
		detail := fmt.Sprintf("%s: %s\n%s", result["command"], result["reason"], result["output_tail"])
		return nil, vocab.NewError("land", failure["code"].(string), detail)
	}
	known := map[string]bool{}
	for _, file := range publicationIDs(prepared["shared_paths_merged"]) {
		known[pathrules.Fold(file)] = true
	}
	return c.prepareHandoff(repo, run, current, known)
}

// A conflict in an earlier pass can conceal another overlapping path.
func (c landingChecks) prepareHandoff(repo string, run map[string]any, current string, known map[string]bool) (map[string]any, error) {
	for {
		next, _, discovered, err := c.preparePass(repo, run, current, true, known)
		if err != nil || len(discovered) == 0 {
			return next, err
		}
		maps.Copy(known, discovered)
	}
}
