package main

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"bbx-go/internal/check/catalog"
)

const suiteManifest = "tests/suites.json"

var mergeOID = regexp.MustCompile("^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

// Committed trees use immutable parent IDs. During a merge, Git keeps the
// additional heads outside the index until it creates the commit.
func (w workspace) catalogParents(rev, first string) ([]string, error) {
	if rev != "" {
		ids, err := w.git("show", "-s", "--no-show-signature", "--format=%P", "--end-of-options", rev, "--")
		return strings.Fields(string(ids)), err
	}
	extra, err := os.ReadFile(filepath.Join(w.root, ".git", "MERGE_HEAD"))
	if err != nil && !os.IsNotExist(err) {
		return nil, err
	}
	parents := strings.Fields(first)
	for _, oid := range strings.Fields(string(extra)) {
		if !mergeOID.MatchString(oid) {
			return nil, fmt.Errorf("无效 MERGE_HEAD %q", oid)
		}
		parents = append(parents, oid)
	}
	return parents, nil
}

func (w workspace) parentCatalog(id string) ([]byte, error) {
	prior, err := w.git("cat-file", "blob", id+":"+suiteManifest)
	if err != nil {
		// Trees before the first registration had no manifest.
		path, lookup := w.git("ls-tree", "--name-only", id, "--", suiteManifest)
		if lookup == nil && len(path) == 0 {
			return nil, nil
		}
		return nil, err
	}
	if len(prior) == 0 {
		return nil, fmt.Errorf("%s 为空", suiteManifest)
	}
	return prior, nil
}

func (w workspace) transitions(dir, rev, first string) error {
	parents, err := w.catalogParents(rev, first)
	if err != nil {
		return err
	}
	current, err := os.ReadFile(filepath.Join(dir, suiteManifest))
	if err != nil {
		return err
	}
	for _, id := range parents {
		prior, err := w.parentCatalog(id)
		if err == nil {
			err = catalog.CheckTransition(prior, current)
		}
		if err != nil {
			return fmt.Errorf("父提交 %s 的 %s: %w", id, suiteManifest, err)
		}
	}
	return nil
}
