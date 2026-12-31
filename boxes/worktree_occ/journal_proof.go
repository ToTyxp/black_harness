package worktree_occ

import (
	"bytes"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

// ReceiptPath resolves a .<merge-key>.pending marker to its permanent receipt.
func ReceiptPath(pending string) string {
	name := strings.TrimSuffix(strings.TrimPrefix(filepath.Base(pending), "."), ".pending")
	return filepath.Join(filepath.Dir(pending), name+".json")
}

func PendingMergeRef(receipt string) string {
	return RefRoot + "/pending-merges/" + strings.TrimSuffix(filepath.Base(receipt), filepath.Ext(receipt))
}

type mergeIdentity struct{ target, instance, verified string }

func mergeOwner(record map[string]any) mergeIdentity {
	return mergeIdentity{record["target_ref"].(string), record["instance_id"].(string), record["verified_sha"].(string)}
}

func mergeConflict(verified string) error {
	return vocab.NewError("merge", "MERGE_RECORD_CONFLICT", verified)
}

// A recorded composite must prove both the ordered parents and the actual merge tree.
func checkComposite(repo, current, verified, after string) error {
	if after == "" {
		return mergeConflict(verified)
	}
	parents, err := Line(repo, "show", "-s", "--format=%P", after)
	if err != nil {
		return err
	}
	if !slices.Equal(strings.Fields(parents), []string{current, verified}) {
		return mergeConflict(verified)
	}
	return checkCompositeTree(repo, current, verified, after)
}

func checkCompositeTree(repo, current, verified, after string) error {
	merged, err := MergeTree(repo, false, current, verified)
	if err != nil {
		return err
	}
	if merged.ReturnCode != 0 {
		return mergeConflict(verified)
	}
	tree, err := Output(repo, "rev-parse", after+"^{tree}")
	if err == nil && !bytes.Equal(tree, merged.Stdout) {
		return mergeConflict(verified)
	}
	return err
}

// Losing the CAS does not prove that a pending merge can be discarded. Its
// destination must have advanced beyond the base without including the result.
func staleMerge(repo string, record map[string]any, tip string) (bool, error) {
	before := record["main_before"].(string)
	if tip == "" || tip == before {
		return false, nil
	}
	advanced, err := Ancestor(repo, before, tip)
	if err != nil || !advanced {
		return false, err
	}
	return excludesMerge(repo, record, tip)
}

func excludesMerge(repo string, record map[string]any, tip string) (bool, error) {
	res, err := RunGit(repo, GitOptions{Unchecked: true}, "merge-base", "--is-ancestor", record["main_after"].(string), tip)
	if err == nil && res.ReturnCode != 0 && res.ReturnCode != 1 {
		return false, mergeConflict(record["verified_sha"].(string))
	}
	return res.ReturnCode == 1, err
}

func closeJournal(repo, path, pending string, record map[string]any) error {
	ref := PendingMergeRef(path)
	after := record["main_after"].(string)
	if after != record["verified_sha"] {
		oid, err := RefOID(repo, ref)
		if err != nil {
			return err
		}
		if oid == after {
			if _, err := Git(repo, "update-ref", "--no-deref", "-d", ref, after); err != nil {
				return err
			}
		}
	}
	return removeJournalMarker(pending)
}

func removeJournalMarker(path string) error {
	if err := syscall.Unlink(path); err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	return atomicio.SyncDirectory(filepath.Dir(path))
}
