package worktree_occ

import (
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"unicode/utf8"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

func candidateAuthorsMatch(header string) bool {
	expected := WorkerGitName + " <" + WorkerGitEmail + ">"
	authors := 0
	for _, line := range strings.Split(header, "\n") {
		kind, value, _ := strings.Cut(line, " ")
		if kind != "author" && kind != "committer" {
			continue
		}
		if !strings.HasPrefix(value, expected+" ") || strings.Count(value[len(expected):], " ") != 2 {
			return false
		}
		authors++
	}
	return authors == 2
}

func verifyCandidateMessage(repo, tip string, identity [3]string, legacy bool) error {
	raw, err := Output(repo, "cat-file", "commit", tip)
	if err != nil {
		return err
	}
	header, body, _ := strings.Cut(string(raw), "\n\n")
	if !utf8.ValidString(body) {
		return errors.New("Invalid candidate message encoding")
	}
	if _, err := hooks.BodyLines(body, identity, false, legacy); err != nil {
		return err
	}
	if !candidateAuthorsMatch(header) {
		return errors.New("Unexpected candidate identity")
	}
	return nil
}

func CheckOrigin(repo string, run, item, attempt map[string]any, legacy bool) error {
	tip, base := attempt["pinned_oid"].(string), attempt["base_sha"].(string)
	line, err := Line(repo, "rev-list", "-1", "--parents", tip)
	if err != nil {
		return err
	}
	if !slices.Equal(strings.Fields(line), []string{tip, base}) {
		return vocab.NewError("audit", "NON_LINEAR_HISTORY", tip)
	}
	if err := CheckTree(repo, tip); err != nil {
		return candidateFence("audit", err)
	}
	identity := [3]string{run["run_id"].(string), item["slice_id"].(string), attempt["candidate_round_id"].(string)}
	if err := verifyCandidateMessage(repo, tip, identity, legacy); err != nil {
		return candidateFence("audit", err)
	}
	return nil
}

func auditCandidateDelta(repo string, attempt, original map[string]any) ([]string, error) {
	base, tip := attempt["base_sha"].(string), attempt["pinned_oid"].(string)
	scope := attempt["spec"].(map[string]any)["scope"].(map[string]any)
	delta, err := candidateDelta(repo, base, tip, original["turn"].(map[string]any)["deliverables"], scope)
	if err != nil {
		return nil, candidateFence("audit", err)
	}
	if !reflect.DeepEqual(delta, original["candidate_delta"]) {
		return nil, vocab.NewError("audit", "GIT_FENCE_DENY", "Candidate differs from the frozen delta")
	}
	paths := slices.Sorted(maps.Keys(delta))
	entries := make([]hooks.Change, 0, len(paths))
	for _, path := range paths {
		row := delta[path].(map[string]any)
		entries = append(entries, hooks.Change{Path: path, Mode: row["new_mode"].(string), OID: row["oid"].(string)})
	}
	if err := hooks.CheckChanges(entries, scope, candidateGitAccess(repo), tip); err != nil {
		return nil, candidateFence("audit", err)
	}
	return paths, nil
}

// CheckInlineExport recomputes a direct export from its original frozen edits.
// A replay has a merged tree and retains its prior manifest instead.
func CheckInlineExport(repo string, original map[string]any) error {
	spec := original["spec"].(map[string]any)
	raw, present := spec["edits"]
	if _, replayed := original["prior_deliverables"]; !present || replayed {
		return nil
	}
	edits, err := batchedits.ParseBatchEdits(candidateList(raw), false)
	if err != nil {
		return candidateFence("audit", err)
	}
	expected := candidateList(original["turn"].(map[string]any)["deliverables"])
	if !reflect.DeepEqual(candidateList(Manifest(edits)), expected) {
		return vocab.NewError("audit", "GIT_FENCE_DENY", "Inline edits differ from the frozen manifest")
	}
	_, updated, err := Apply(repo, original["base_sha"].(string), edits, spec["scope"].(map[string]any))
	if err != nil {
		return candidateFence("audit", err)
	}
	return verifyExportedBlobs(repo, updated, original["candidate_delta"].(map[string]any))
}

func verifyExportedBlobs(repo string, updated map[string]FileUpdate, delta map[string]any) error {
	for _, path := range slices.Sorted(maps.Keys(updated)) {
		oid, err := candidateLine(repo, GitOptions{Input: updated[path].Data}, "hash-object", "--stdin")
		if err != nil {
			return err
		}
		row, _ := delta[path].(map[string]any)
		if row["oid"] != oid {
			return vocab.NewError("audit", "GIT_FENCE_DENY", fmt.Sprintf("Inline edits differ from the exported blob: %s", path))
		}
	}
	return nil
}

// AuditCandidate validates the persisted commit independently from the draft
// and binds it to the exporting worker even when called by a reverify round.
func AuditCandidate(repo string, run, item, attempt map[string]any) (map[string]any, error) {
	if err := CheckOrigin(repo, run, item, attempt, false); err != nil {
		return nil, err
	}
	original, err := Owner(item, attempt, run)
	if err != nil {
		return nil, err
	}
	paths, err := auditCandidateDelta(repo, attempt, original)
	if err != nil {
		return nil, err
	}
	tip := attempt["pinned_oid"].(string)
	delta := []any{}
	if tip != attempt["expected_head_sha"] {
		delta = append(delta, tip)
	}
	return map[string]any{"head_sha": tip, "full_commits": []any{tip}, "delta_commits": delta, "touched_paths": candidateList(paths), "fence_ok": true, "clean": true}, nil
}
