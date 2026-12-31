package worktree_occ

import (
	"fmt"
	"maps"
	"slices"
	"strings"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/primitives/pysource"
	"bbx-go/vocab"
)

func candidateGitAccess(repo string) hooks.Git {
	return func(input []byte, args ...string) ([]byte, error) {
		result, err := RunGit(repo, GitOptions{Input: input}, args...)
		return result.Stdout, err
	}
}

func Changes(repo, parent, commit string) ([]hooks.Change, error) {
	raw, err := candidateDiff(repo, parent, commit)
	if err != nil {
		return nil, err
	}
	return hooks.RawChanges(raw)
}

func CheckChangedLinks(repo, parent, tip string, scope map[string]any) error {
	changes, err := Changes(repo, parent, tip)
	if err != nil {
		return err
	}
	links := slices.DeleteFunc(changes, func(c hooks.Change) bool { return c.Mode != "120000" })
	return hooks.CheckChanges(links, scope, candidateGitAccess(repo), tip)
}

func checkCandidatePython(files map[string][]byte, phase, code string) error {
	if err := pysource.CheckPythonSyntaxBatch(files); err != nil {
		return vocab.NewError(phase, code, err.Error())
	}
	return nil
}

func oversizedCandidate(path string) error {
	return fmt.Errorf("Git blob exceeds %s: %s", hooks.BlobLimit(), path)
}

func mergedPythonBlob(change hooks.Change, unresolved []string) bool {
	return strings.HasSuffix(change.Path, ".py") && !slices.Contains(unresolved, change.Path) && IsRegular(change.Mode)
}

// CheckMergedPython excludes unchanged source blobs and unresolved conflict
// markers. Mixed replay also needs a size check before reading any new blob.
func CheckMergedPython(repo, source string, delta []hooks.Change, rebase bool, unresolved []string) error {
	merged := map[string]string{}
	for _, change := range delta {
		if mergedPythonBlob(change, unresolved) {
			merged[change.Path] = change.OID
		}
	}
	if len(merged) == 0 {
		return nil
	}
	original, err := Entries(repo, source, slices.Sorted(maps.Keys(merged)))
	if err != nil {
		return err
	}
	for path, oid := range merged {
		if entry, ok := original[path]; ok && entry.OID == oid {
			delete(merged, path)
		}
	}
	if len(merged) == 0 {
		return nil
	}
	if len(unresolved) > 0 {
		blobs := map[string]string{}
		for _, change := range delta {
			if oid, ok := merged[change.Path]; ok {
				blobs[oid] = change.Path
			}
		}
		sizes, err := hooks.ReadBlobSizes(blobs, candidateGitAccess(repo))
		if err != nil {
			return candidateFence("rebase", err)
		}
		for _, change := range delta {
			if sizes[change.OID] > hooks.MaxBlobBytes() {
				return candidateFence("rebase", oversizedCandidate(blobs[change.OID]))
			}
		}
	}
	files := map[string][]byte{}
	for path, oid := range merged {
		files[path], err = Output(repo, "cat-file", "blob", oid)
		if err != nil {
			return err
		}
	}
	if rebase {
		return checkCandidatePython(files, "rebase", "INVALID_EDITS")
	}
	return checkCandidatePython(files, "land", "BATCH_CONFLICT")
}
