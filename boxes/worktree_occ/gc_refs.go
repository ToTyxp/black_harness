package worktree_occ

import (
	"slices"
	"strings"
)

type gcRefOwner struct {
	instance string
	expected []string
	disposed bool
}

// Resolve an ownership snapshot before deleting anything. Deletion compares
// the observed object ID and never follows a symbolic reference.
func (out gcReport) collectRefs(repo string, owners map[string]gcRefOwner, selected, deputies map[string]bool, apply bool) error {
	rows, err := Line(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(objectname)", "refs/bbx/")
	if err != nil {
		return err
	}
	var reachable map[string]bool
	for row := range strings.Lines(rows) {
		ref, rest, _ := strings.Cut(strings.TrimSuffix(row, "\n"), "\x00")
		symbolic, oid, _ := strings.Cut(rest, "\x00")
		owner, owned := owners[ref]
		if len(selected) > 0 && (!owned || !selected[owner.instance]) {
			continue
		}
		if !owned && reachable == nil {
			reachable, err = reachableCommits(repo)
			if err != nil {
				return err
			}
		}
		bucket := gcBucket(ref, oid, symbolic, owner, owned, deputies, reachable)
		out["orphan_ref_buckets"].(map[string]int)[bucket]++
		out.add("refs", map[string]any{"ref": ref, "oid": oid, "bucket": bucket, "reclaimable": bucket != "active"})
		if apply && bucket != "active" {
			if err := out.removeRef(repo, ref, oid); err != nil {
				return err
			}
		}
	}
	return nil
}

func reachableCommits(repo string) (map[string]bool, error) {
	lines, err := Line(repo, "rev-list", "--branches", "--tags")
	if err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	for _, oid := range strings.Fields(lines) {
		seen[oid] = true
	}
	return seen, nil
}

func gcBucket(ref, oid, symbolic string, owner gcRefOwner, owned bool, deputies, reachable map[string]bool) string {
	if symbolic != "" || strings.HasPrefix(ref, "refs/bbx/drafts/") && deputies[oid] {
		return "active"
	}
	if owned {
		if owner.disposed && slices.Contains(owner.expected, oid) {
			return "disposed"
		}
		return "active"
	}
	if reachable[oid] {
		return "orphan_reachable"
	}
	return "orphan_unreachable"
}

func (out gcReport) removeRef(repo, ref, oid string) error {
	if _, err := Git(repo, "update-ref", "--no-deref", "-d", ref, oid); err != nil {
		return err
	}
	out.removed("refs", ref)
	return nil
}
