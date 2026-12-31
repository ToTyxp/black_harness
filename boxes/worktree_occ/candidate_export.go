package worktree_occ

import (
	"bytes"
	"fmt"
	"maps"
	"slices"
	"strings"
	"unicode"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

const candidateTitleRunes = 90

func candidateLine(repo string, opts GitOptions, args ...string) (string, error) {
	result, err := RunGit(repo, opts, args...)
	return strings.TrimSpace(string(result.Stdout)), err
}

func buildCandidateIndex(repo, base string, env map[string]string, removed []string, updated map[string]FileUpdate) (string, error) {
	var index bytes.Buffer
	for _, path := range removed {
		fmt.Fprintf(&index, "0 %s\t%s\x00", strings.Repeat("0", len(base)), path)
	}
	for _, path := range slices.Sorted(maps.Keys(updated)) {
		update := updated[path]
		oid, err := candidateLine(repo, GitOptions{Input: update.Data}, "hash-object", "-w", "--stdin")
		if err != nil {
			return "", err
		}
		fmt.Fprintf(&index, "%s %s\t%s\x00", update.Mode, oid, path)
	}
	if _, err := RunGit(repo, GitOptions{Input: index.Bytes(), Env: env}, "update-index", "-z", "--index-info"); err != nil {
		return "", err
	}
	return candidateLine(repo, GitOptions{Env: env}, "write-tree")
}

// Apply the frozen edits to base but seed the temporary index with any
// already-resolved conflict tree. Validate every blob before writing objects.
func buildCandidateTree(repo, base, seed string, edits []batchedits.BatchEdit, scope map[string]any) (string, error) {
	removed, updated, err := Apply(repo, base, edits, scope)
	if err != nil {
		return "", err
	}
	for _, path := range slices.Sorted(maps.Keys(updated)) {
		if len(updated[path].Data) > hooks.MaxBlobBytes() {
			return "", oversizedCandidate(path)
		}
	}
	files := map[string][]byte{}
	for _, edit := range edits {
		switch edit.Op {
		case "create", "replace", "edit":
			files[edit.Path] = updated[edit.Path].Data
		}
	}
	if err := checkCandidatePython(files, "audit", "INVALID_EDITS"); err != nil {
		return "", err
	}
	var tree string
	err = TemporaryIndex(repo, seed, "", func(env map[string]string) error {
		var writeErr error
		tree, writeErr = buildCandidateIndex(repo, base, env, removed, updated)
		return writeErr
	})
	return tree, err
}

func candidateWhitespace(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }

func candidateMessage(spec, run map[string]any, identity [3]string, n int, base string) ([]byte, error) {
	sid := identity[1]
	var intent string
	for _, value := range []any{spec["intent"], spec["goal"], run["goal"], sid} {
		intent = strings.Join(strings.FieldsFunc(candidateString(value), candidateWhitespace), " ")
		if intent != "" {
			break
		}
	}
	title := []rune(intent)
	message := fmt.Sprintf("feat(%s): %s\n\nIntent: %s\nApproach: Export %d declared changes against %s\nVerify: Run the frozen slice check on this candidate\n%s", sid, string(title[:min(len(title), candidateTitleRunes)]), intent, n, base, hooks.F3Format)
	lines, err := hooks.BodyLines(message, identity, true, false)
	return []byte(strings.Join(lines, "\n") + "\n"), err
}

// Export creates exactly one commit without moving the worktree, HEAD, or
// any published ref. An explicit tree is the result of replay.
func Export(repo string, run, item, attempt map[string]any, edits []batchedits.BatchEdit, tree string) (string, error) {
	manifest := candidateList(attempt["turn"].(map[string]any)["deliverables"])
	if len(manifest) == 0 {
		return "", vocab.NewError("audit", "DELIVERABLES_MISSING", "Completed work requires a nonempty manifest")
	}
	base := attempt["base_sha"].(string)
	spec := attempt["spec"].(map[string]any)
	scope := spec["scope"].(map[string]any)
	if tree == "" {
		seed, ok := attempt["conflict_tree"].(string)
		if !ok {
			seed = base
		}
		var err error
		tree, err = buildCandidateTree(repo, base, seed, edits, scope)
		if err != nil {
			return "", candidateFence("audit", err)
		}
	}
	delta, err := candidateDelta(repo, base, tree, manifest, scope)
	if err != nil {
		return "", candidateFence("audit", err)
	}
	attempt["candidate_delta"] = delta
	identity := [3]string{run["run_id"].(string), item["slice_id"].(string), attempt["round_id"].(string)}
	body, err := candidateMessage(spec, run, identity, len(manifest), base)
	if err != nil {
		return "", candidateFence("audit", err)
	}
	oid, err := candidateLine(repo, GitOptions{Input: body}, "-c", "user.name="+WorkerGitName, "-c", "user.email="+WorkerGitEmail, "commit-tree", "--no-gpg-sign", tree, "-p", base)
	if err != nil {
		return "", candidateFence("audit", err)
	}
	return oid, nil
}
